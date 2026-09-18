from __future__ import annotations

import sys
from pathlib import Path

from ruamel.yaml import YAML


path = Path(sys.argv[1])
yaml = YAML()
with path.open("r", encoding="utf-8") as handle:
    config = yaml.load(handle)

plugins = config.setdefault("plugins", {})
plugins["group-stats-collector"] = {
    "enabled": True,
    "priority": 3000,
    "database_path": "/config/group_stats/group_stats.db",
    "target_rooms": [
        "45374759787@chatroom",  # 0群（内幕群）
        "48268933807@chatroom",  # 1群（萌友天津大聚首）
        "49288330907@chatroom",  # 2群
        "43761658135@chatroom",  # 3群（双打；仅定时公告/活跃采集，不计积分）
        "48872334474@chatroom",  # 4群
        "45702448107@chatroom",  # 6群（京津冀分群）
    ],
    "member_refresh_seconds": 300,
    "backfill_limit": None,
    "recall_match_window_seconds": 300,
    "recall_reconcile_seconds": 15,
    "recall_reconcile_limit": 200,
    "scoring_reconcile_seconds": 60,
    "scoring_reconcile_limit": 2000,
    "scoring_reconcile_window_seconds": 86400,
    "sender_reconcile_seconds": 60,
    "sender_reconcile_limit": 5000,
}

with path.open("w", encoding="utf-8") as handle:
    yaml.dump(config, handle)
