#!/usr/bin/env bash
# Start the realtime message receiver against the running WeChat process.
#
#   bash start_receiver.sh
#   PROFILE=receive bash start_receiver.sh          # hook only the receive path
#   SOCKET=/tmp/wx.sock WS_PORT=8765 bash start_receiver.sh
#
# Env overrides: SOCKET, WS_PORT, JSONL, LOGDIR, PROCESS, PROFILE, WXRT_PYTHON,
# FOREGROUND (set to 1 under systemd)
#
# Defaults are privacy-first: all local artifacts land under a 0700 directory
# (~/.local/share/wechat-rt), the JSONL file and the Unix socket are 0600, and
# no global kernel parameter is touched.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
LOGDIR="${LOGDIR:-$DATA_HOME/wechat-rt}"
SOCKET="${SOCKET:-$LOGDIR/sock}"
WS_PORT="${WS_PORT:-8765}"
JSONL="${JSONL:-$LOGDIR/events.jsonl}"
PROCESS="${PROCESS:-wechat}"
PROFILE="${PROFILE:-both}"      # both | receive

mkdir -p "$LOGDIR"
chmod 700 "$LOGDIR" 2>/dev/null || true

# Hold an inherited advisory lock for the receiver's whole lifetime. Starting a
# second Frida session on the same function and later unloading either session
# can crash WeChat, so never stop-and-replace an attached receiver in place.
LOCKFILE="$LOGDIR/receiver.lock"
exec 9>"$LOCKFILE"
chmod 600 "$LOCKFILE" 2>/dev/null || true
if ! flock -n 9; then
  echo "ERROR: a receiver is already running (lock: $LOCKFILE). Stop it and wait for it to exit before restarting." >&2
  exit 1
fi
rm -f "$SOCKET"

# --- interpreter with CAP_SYS_PTRACE --------------------------------------
# Attaching to a process we did not start needs CAP_SYS_PTRACE. Granting it to a
# private copy of the interpreter avoids the machine-wide
# `kernel.yama.ptrace_scope=0` downgrade and needs no root at runtime.
PY="python3"
WRAP="${WXRT_PYTHON:-$DATA_HOME/wechat-rt-hook/wxrt-python}"
if [ -x "$WRAP" ] && getcap "$WRAP" 2>/dev/null | grep -q cap_sys_ptrace; then
  PY="$WRAP"
  echo "interpreter  : $PY (cap_sys_ptrace=ep)"
else
  SCOPE="$(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null || echo 1)"
  if [ "$SCOPE" != "0" ]; then
    cat <<EOF
ERROR: cannot attach without privileges, and no capability interpreter is installed.

Set it up once with:
  bash tools/install_capability.sh

(or, discouraged, downgrade the whole machine with:
  echo 0 | sudo tee /proc/sys/kernel/yama/ptrace_scope)
EOF
    exit 1
  fi
  echo "interpreter  : python3 (falling back to global ptrace_scope=0)"
fi

if ! "$PY" -c "import frida" 2>/dev/null; then
  echo "ERROR: frida is not importable by $PY. Install it: pip install 'frida>=17,<18'"
  exit 1
fi
PID="$(pgrep -f '/opt/wechat/wechat' | head -1 || true)"
if [ -z "${PID:-}" ]; then
  echo "ERROR: WeChat (/opt/wechat/wechat) is not running."
  exit 1
fi
echo "wechat pid   : $PID"
echo "ptrace_scope : $(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null || echo '?')"

# --- instrumentation profile ---------------------------------------------
# `receive` detaches the outgoing and sync-path hooks, leaving a single
# instrumentation point (micromsg.AddMsg::MergePartialFromCodedStream).
CFG="config/versions.json"
case "$PROFILE" in
  receive)
    CFG="$LOGDIR/versions.receive-only.json"
    "$PY" - "$HERE/config/versions.json" "$CFG" <<'PY'
import json, sys
src, dst = sys.argv[1], sys.argv[2]
cfg = json.load(open(src, encoding="utf-8"))
v = cfg["versions"][cfg["defaultVersion"]]
v["outgoing"]["enabled"] = False
v["syncSink"]["enabled"] = False
with open(dst, "w", encoding="utf-8") as fh:
    json.dump(cfg, fh, ensure_ascii=False, indent=2)
PY
    chmod 600 "$CFG"
    echo "profile      : receive-only (1 hook, outgoing disabled)"
    ;;
  both)
    echo "profile      : both directions (3 hooks)"
    ;;
  *)
    echo "ERROR: PROFILE must be 'both' or 'receive' (got '$PROFILE')"
    exit 1
    ;;
esac

# --- run ------------------------------------------------------------------
if [ "${FOREGROUND:-0}" = "1" ]; then
  echo "mode          : foreground"
  exec "$PY" -m receiver --process "$PROCESS" --config "$CFG" \
    --socket "$SOCKET" --ws-port "$WS_PORT" --jsonl "$JSONL"
fi

setsid nohup "$PY" -m receiver --process "$PROCESS" --config "$CFG" \
  --socket "$SOCKET" --ws-port "$WS_PORT" --jsonl "$JSONL" \
  > "$LOGDIR/receiver.log" 2>&1 &
RECEIVER_PID=$!
printf '%s\n' "$RECEIVER_PID" > "$LOGDIR/receiver.pid"
chmod 600 "$LOGDIR/receiver.pid" 2>/dev/null || true

sleep 6
chmod 600 "$LOGDIR/receiver.log" 2>/dev/null || true
echo "--- $LOGDIR/receiver.log ---"
tail -8 "$LOGDIR/receiver.log"
echo
echo "receiver pid : $RECEIVER_PID"
echo "unix socket  : $SOCKET"
echo "websocket    : ws://127.0.0.1:$WS_PORT"
echo "jsonl        : $JSONL"
echo
echo "observe with : python3 tools/tail_events.py --jsonl $JSONL"
echo "stop with    : kill \$(cat '$LOGDIR/receiver.pid')"
