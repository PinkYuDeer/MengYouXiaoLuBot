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
    "target_rooms": ["49288330907@chatroom"],
    "member_refresh_seconds": 300,
    "backfill_limit": 500,
    "recall_match_window_seconds": 300,
}

with path.open("w", encoding="utf-8") as handle:
    yaml.dump(config, handle)

