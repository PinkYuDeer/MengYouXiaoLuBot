#!/usr/bin/env bash
# Self-check. Most checks run without a WeChat account; the live ones need the
# WeChat process running (attach only - this script never starts or restarts WeChat).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

pass=0; fail=0
verdict() { if [ "$1" -eq 0 ]; then echo "PASS: $2"; pass=$((pass+1)); else echo "FAIL: $2 (exit $1)"; fail=$((fail+1)); fi; }

# CentOS 8 may expose Python 3.6 as `python3`, while the receiver requires a
# modern interpreter.  Select the same capability-aware interpreter for every
# Python check, not only for the live attach step.
WRAP="${WXRT_PYTHON:-$HOME/.local/share/wechat-rt-hook/wxrt-python}"
if [ -x "$WRAP" ] && getcap "$WRAP" 2>/dev/null | grep -q cap_sys_ptrace; then
  PY="$WRAP"
else
  PY=python3
fi

echo "=== 1. config integrity ==="
"$PY" - <<'EOF'
import json, sys
c = json.load(open('config/versions.json', encoding='utf-8'))
v = c['versions'][c['defaultVersion']]
need = ['module', 'addmsg', 'outgoing']
missing = [k for k in need if k not in v]
print('  version', c['defaultVersion'], '| module', v['module'], '| blocks', [k for k in v if not k.startswith('_')])
sys.exit(1 if missing else 0)
EOF
verdict $? "config/versions.json"

echo
echo "=== 2. receiver imports + offline pipeline (no WeChat needed) ==="
"$PY" tools/mock_agent.py --verify 2>&1 | tail -3
verdict ${PIPESTATUS[0]} "offline pipeline"

echo
echo "=== 3. agent loads and gates on the live process ==="
PID="$(pgrep -f '/opt/wechat/wechat' | head -1 || true)"
if [ -x "$WRAP" ] && getcap "$WRAP" 2>/dev/null | grep -q cap_sys_ptrace; then
  echo "  using capability interpreter: $PY"
else
  PY=python3
  echo "  NOTE: no capability interpreter; install it with: bash tools/install_capability.sh"
  echo "        (ptrace_scope=$(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null))"
fi
if [ -z "${PID:-}" ]; then
  echo "SKIP: WeChat is not running (start it, then re-run for the live checks)"
else
  "$PY" tools/verify_agent.py --process wechat --timeout 5 --expect-identity --rpc-status 2>&1 | tail -3
  verdict ${PIPESTATUS[0]} "live agent gate"

  echo
  echo "=== 4. outgoing hook (synthetic, drives the real field offsets) ==="
  "$PY" tools/e2e_synthetic_out.py 2>&1 | tail -2
  verdict ${PIPESTATUS[0]} "outgoing synthetic e2e"
fi

echo
echo "================ SUMMARY: $pass passed, $fail failed ================"
[ "$fail" -eq 0 ]
