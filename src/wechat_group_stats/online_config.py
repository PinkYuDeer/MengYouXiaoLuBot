"""Small, dependency-free readers for the shared online-workbook config."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ONLINE_CONFIG = ROOT / "config/在线积分表.json"
CHATROOM_USERNAME_RE = re.compile(r"[A-Za-z0-9_-]{3,64}@chatroom")


def normalize_scheduled_extra_rooms(value: Any) -> list[dict[str, str]]:
    """Validate and de-duplicate announcement-only chatroom targets.

    These are deliberately separate from ``群组简称表.csv``: their messages
    may be collected for announcements and an optional fixed bot reply, but
    they are never implicitly promoted into the scoring room list.
    """
    if not isinstance(value, list):
        raise ValueError("realtime_messages.scheduled_extra_rooms 必须是数组")
    normalized: list[dict[str, str]] = []
    known_rows: dict[str, dict[str, str]] = {}
    for index, row in enumerate(value):
        if (
            not isinstance(row, Mapping)
            or not {"room_username", "display_name"} <= set(row)
            or not set(row) <= {"room_username", "display_name", "bot_reply"}
        ):
            raise ValueError(
                "realtime_messages.scheduled_extra_rooms["
                f"{index}] 只能包含 room_username、display_name、bot_reply"
            )
        room_username = row["room_username"]
        display_name = row["display_name"]
        bot_reply = row.get("bot_reply", "")
        if not isinstance(room_username, str) or not CHATROOM_USERNAME_RE.fullmatch(room_username):
            raise ValueError(
                "realtime_messages.scheduled_extra_rooms["
                f"{index}].room_username 必须是固定的 @chatroom 群 ID"
            )
        if (
            not isinstance(display_name, str)
            or not display_name.strip()
            or display_name != display_name.strip()
            or len(display_name) > 256
            or any(ord(character) < 32 for character in display_name)
        ):
            raise ValueError(
                "realtime_messages.scheduled_extra_rooms["
                f"{index}].display_name 无效"
            )
        if (
            not isinstance(bot_reply, str)
            or bot_reply != bot_reply.strip()
            or len(bot_reply) > 500
            or any(character in bot_reply for character in ("\r", "\n", "\x00"))
        ):
            raise ValueError(
                "realtime_messages.scheduled_extra_rooms["
                f"{index}].bot_reply 无效"
            )
        normalized_row = {
            "room_username": room_username,
            "display_name": display_name,
        }
        if bot_reply:
            normalized_row["bot_reply"] = bot_reply
        previous = known_rows.get(room_username)
        if previous is not None:
            if previous != normalized_row:
                raise ValueError(
                    "realtime_messages.scheduled_extra_rooms 中同一群 ID 的配置不一致"
                )
            continue
        known_rows[room_username] = normalized_row
        normalized.append(normalized_row)
    return normalized


def load_scheduled_extra_rooms(path: Path = DEFAULT_ONLINE_CONFIG) -> list[dict[str, str]]:
    """Return validated announcement-only rooms, defaulting to an empty list."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ValueError(f"无法读取在线积分表配置：{path}") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"在线积分表配置不是有效 JSON：{path}") from error
    if not isinstance(payload, Mapping):
        raise ValueError("在线积分表配置根节点必须是对象")
    config = payload.get("realtime_messages")
    if not isinstance(config, Mapping):
        raise ValueError("在线积分表.json 缺少 realtime_messages 配置")
    if "scheduled_extra_rooms" not in config:
        return []
    return normalize_scheduled_extra_rooms(config["scheduled_extra_rooms"])
