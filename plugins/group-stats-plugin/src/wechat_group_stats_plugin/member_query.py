from __future__ import annotations


TRADITIONAL_COMMAND_TRANSLATION = str.maketrans({
    "詢": "询",
    "員": "员",
})


def normalize_member_query(value: str) -> str:
    value = value.replace("\u200b", "").replace("\ufeff", "")
    return " ".join(value.split()).strip().translate(TRADITIONAL_COMMAND_TRANSLATION)


def is_member_query(
    *,
    room_username: str,
    local_type: int,
    content: str,
    query_room_username: str,
    query_command: str,
    enabled: bool,
) -> bool:
    return bool(
        enabled
        and room_username == query_room_username
        and local_type in (1, 2)
        and normalize_member_query(content) == normalize_member_query(query_command)
    )
