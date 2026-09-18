#!/usr/bin/env bash
set -euo pipefail
umask 077
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
cd "$project_root"
export PYTHONPATH="$project_root/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUTF8=1
export PATH="$project_root/.runtime/linux/bin:$PATH"
if [[ ! -x .venv/bin/python ]]; then
    echo 'Run bash scripts/linux/setup.sh first.' >&2
    exit 1
fi
case "${1:-}" in
    publish|export)
        exec .venv/bin/python -m wechat_group_stats.linux_pipeline "$@"
        ;;
    *)
        exec .venv/bin/python -m wechat_group_stats.linux_service "$@"
        ;;
esac
