"""Short names for the collected chat rooms.

The commands take a room shorthand such as "2" or "4" instead of the opaque
`49288330907@chatroom`. The mapping lives in `config/群组简称表.csv`; only the
shorthand and the room ID have to be maintained by hand, because the group name
is refreshed from the statistics database whenever a room is used.
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path

from .points import normalize_identifier, read_csv_text


COLUMNS = ["群名", "简称", "房间ID"]
DISPLAY_COLUMNS = ("群名", "群名称")
SHORT_COLUMNS = ("简称", "群简称")
ROOM_COLUMNS = ("房间ID", "群ID", "roomid", "RoomID", "room_id")
SHORT_NAME_RE = re.compile(r"(\d+)\s*群")


@dataclass(frozen=True)
class RoomRow:
    display_name: str
    short_name: str
    room_username: str

    @property
    def label(self) -> str:
        """The group as it should appear in a file name, for example "2群"."""
        return f"{self.short_name}群" if self.short_name.isdigit() else self.short_name


def derive_short_name(display_name: str) -> str:
    """Read the group number out of a name such as "炉石萌友小酒馆2群|内战专区"."""
    match = SHORT_NAME_RE.search(display_name or "")
    return match.group(1) if match else ""


def load_room_table(path: Path | None) -> tuple[RoomRow, ...]:
    if not path or not path.is_file():
        return ()
    reader = csv.DictReader(io.StringIO(read_csv_text(path), newline=""))
    fieldnames = [str(name or "").strip() for name in (reader.fieldnames or [])]
    display_column = next((name for name in DISPLAY_COLUMNS if name in fieldnames), "")
    short_column = next((name for name in SHORT_COLUMNS if name in fieldnames), "")
    room_column = next((name for name in ROOM_COLUMNS if name in fieldnames), "")
    if not short_column or not room_column:
        raise ValueError(f"群组简称表必须包含“群名、简称、房间ID”三列: {path}")
    rows: list[RoomRow] = []
    for row in reader:
        normalized_row = {str(key or "").strip(): value for key, value in row.items()}
        display_name = str(normalized_row.get(display_column) or "").strip()
        short_name = str(normalized_row.get(short_column) or "").strip()
        room_username = str(normalized_row.get(room_column) or "").strip()
        if short_name and room_username:
            rows.append(RoomRow(display_name, short_name, room_username))
    return tuple(rows)


def _sort_key(row: RoomRow) -> tuple[int, int, str]:
    if row.short_name.isdigit():
        return (0, int(row.short_name), row.short_name)
    return (1, 0, normalize_identifier(row.short_name))


def write_room_table(path: Path, rows: tuple[RoomRow, ...]) -> tuple[RoomRow, ...]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        for row in sorted(rows, key=_sort_key):
            writer.writerow(
                {
                    "群名": row.display_name,
                    "简称": row.short_name,
                    "房间ID": row.room_username,
                }
            )
    temporary.replace(path)
    return rows


def sync_room_table(
    connection: sqlite3.Connection,
    path: Path | None,
) -> tuple[RoomRow, ...]:
    """Register newly collected rooms and refresh the group names already known."""
    rows = list(load_room_table(path))
    positions = {row.room_username: index for index, row in enumerate(rows)}
    taken = {normalize_identifier(row.short_name) for row in rows}
    changed = False
    for record in connection.execute(
        "select room_username, display_name from groups order by display_name"
    ):
        room_username = str(record["room_username"] or "")
        display_name = str(record["display_name"] or "")
        if not room_username:
            continue
        if room_username in positions:
            existing = rows[positions[room_username]]
            if display_name and existing.display_name != display_name:
                rows[positions[room_username]] = replace(existing, display_name=display_name)
                changed = True
            continue
        short_name = derive_short_name(display_name)
        # Without a group number there is nothing to key a shorthand on, and an
        # existing shorthand always belongs to whoever claimed it first.
        if not short_name or normalize_identifier(short_name) in taken:
            continue
        rows.append(RoomRow(display_name, short_name, room_username))
        taken.add(normalize_identifier(short_name))
        changed = True
    result = tuple(rows)
    if changed and path:
        write_room_table(path, result)
    return result


def find_room(rows: tuple[RoomRow, ...], room_username: str) -> RoomRow | None:
    return next((row for row in rows if row.room_username == room_username), None)


def resolve_room(
    connection: sqlite3.Connection,
    path: Path | None,
    value: str,
) -> tuple[str, tuple[RoomRow, ...]]:
    """Turn "2", "2群", or a full room ID into the room ID to query."""
    rows = sync_room_table(connection, path)
    candidate = (value or "").strip()
    if not candidate:
        raise ValueError("请提供群 ID 或群简称，例如 2")
    if "@" in candidate:
        return candidate, rows

    key = normalize_identifier(candidate)
    if len(key) > 1 and key.endswith("群"):
        key = key[:-1]
    for row in rows:
        if normalize_identifier(row.short_name) == key:
            return row.room_username, rows
    for row in rows:
        if key and key in normalize_identifier(row.display_name):
            return row.room_username, rows
    known = "、".join(f"{row.short_name}={row.room_username}" for row in rows)
    raise ValueError(
        f"无法识别群简称 {candidate}；已知简称：{known or '（空，请先采集或手工填写群组简称表）'}"
    )
