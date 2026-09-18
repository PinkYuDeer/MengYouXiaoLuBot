#!/usr/bin/env bash
# Replace the global `kernel.yama.ptrace_scope=0` downgrade with a single-process
# capability.
#
# Background
# ----------
# Yama ptrace_scope=1 (the Ubuntu default) denies ptrace of a non-descendant
# process unless the tracer has CAP_SYS_PTRACE. Granting that one capability to a
# private copy of the Python interpreter lets the receiver attach to WeChat while:
#   * the global sysctl keeps its default value (no machine-wide downgrade),
#   * the receiver keeps running as the normal user (no root),
#   * only that interpreter (and the processes it starts) can ptrace anything.
#
# Measured on this machine (WSL2 Ubuntu-24.04, kernel 6.18, ptrace_scope=1):
#   plain python3                    -> PermissionDeniedError
#   python3 + cap_sys_ptrace=ep      -> attach OK, euid still the normal user
#
# Usage:
#   bash tools/install_capability.sh              # install / refresh
#   bash tools/install_capability.sh --check      # report status only
#   bash tools/install_capability.sh --uninstall  # remove
set -u

DEST_DIR="${WXRT_CAP_DIR:-$HOME/.local/share/wechat-rt-hook}"
DEST="$DEST_DIR/wxrt-python"

show_state() {
  echo "ptrace_scope : $(cat /proc/sys/kernel/yama/ptrace_scope)"
  if [ -x "$DEST" ]; then
    echo "wrapper      : $DEST"
    getcap "$DEST" 2>/dev/null || echo "  (no capabilities set)"
  else
    echo "wrapper      : $DEST (not installed)"
  fi
}

case "${1:-}" in
  --check)
    show_state
    exit 0
    ;;
  --uninstall)
    sudo setcap -r "$DEST" 2>/dev/null || true
    rm -f "$DEST"
    echo "removed $DEST"
    show_state
    exit 0
    ;;
esac

REAL="$(readlink -f "$(command -v python3)")"
echo "real interpreter: $REAL"
mkdir -p "$DEST_DIR"
chmod 700 "$DEST_DIR" 2>/dev/null || true

# A copy (not a symlink): file capabilities live on the inode, so a symlink would
# carry none, and `setcap` on a #! script is a no-op (the kernel applies the
# script's caps to the interpreter, not the script).
#
# Mode 0700 is deliberate: file capabilities are granted to *whoever executes the
# file*, so a world-executable copy would hand CAP_SYS_PTRACE to every local user.
# Never put this capability on a shared interpreter such as /usr/bin/python3.
install -m 0700 "$REAL" "$DEST"
sudo setcap cap_sys_ptrace+ep "$DEST" || {
  echo "ERROR: setcap failed (is libcap2-bin installed?)" >&2
  exit 1
}

MODE="$(stat -c '%a' "$DEST")"
if [ "$MODE" != "700" ]; then
  echo "WARNING: $DEST is mode $MODE; expected 700. Narrowing it." >&2
  chmod 700 "$DEST"
fi

echo
show_state
echo
echo "verifying the wrapper can see frida and attach:"
"$DEST" - <<'PY'
import sys
try:
    import frida
    print("  frida        :", frida.__version__)
except Exception as exc:  # pragma: no cover - diagnostic
    print("  frida        : NOT IMPORTABLE (%s)" % exc)
    raise SystemExit(1)
print("  sys.executable:", sys.executable)
print("  sys.prefix   :", sys.prefix)
PY

echo
echo "done. Start the receiver with:"
echo "  WXRT_PYTHON=$DEST bash start_receiver.sh"
echo "(start_receiver.sh picks it up automatically when it exists)"
