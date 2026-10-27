#!/usr/bin/env bash
set -euo pipefail
umask 077
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
cd "$project_root"
export PYTHONPATH="$project_root/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUTF8=1
if [[ ! -x .venv/bin/python ]]; then
    echo 'Run bash tools/linux/setup.sh first.' >&2
    exit 1
fi
echo 'WARNING: the tavern website is a deprecated demo; do not deploy it to production.' >&2
exec .venv/bin/python -m wechat_group_stats.tavern_web "$@"
