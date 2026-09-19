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
from typing import Callable, Collection

from .points import normalize_identifier, read_csv_text


COLUMNS = ["群名", "简称", "房间ID", "模式"]
DISPLAY_COLUMNS = ("群名", "群名称")
SHORT_COLUMNS = ("简称", "群简称")
ROOM_COLUMNS = ("房间ID", "群ID", "roomid", "RoomID", "room_id")
MODE_COLUMNS = ("模式", "统计模式", "mode")
SHORT_NAME_RE = re.compile(r"(\d+)\s*群")


@dataclass(frozen=True)
class RoomRow:
    display_name: str
    short_name: str
    room_username: str
    mode: str = "single"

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
    mode_column = next((name for name in MODE_COLUMNS if name in fieldnames), "")
    if not short_column or not room_column:
        raise ValueError(f"群组简称表必须包含“群名、简称、房间ID”三列: {path}")
    rows: list[RoomRow] = []
    for row in reader:
        normalized_row = {str(key or "").strip(): value for key, value in row.items()}
        display_name = str(normalized_row.get(display_column) or "").strip()
        short_name = str(normalized_row.get(short_column) or "").strip()
        room_username = str(normalized_row.get(room_column) or "").strip()
        mode = str(normalized_row.get(mode_column) or "single").strip().casefold()
        if mode in {"单打", "普通", "standard"}:
            mode = "single"
        elif mode in {"双打", "duo", "duos"}:
            mode = "doubles"
        if mode not in {"single", "doubles"}:
            raise ValueError(f"群组简称表中的模式只能是单打或双打：{mode}")
        if short_name and room_username:
            rows.append(RoomRow(display_name, short_name, room_username, mode))
    return tuple(rows)


def _sort_key(row: RoomRow) -> tuple[int, int, str]:
    if row.short_name.isdigit():
        return (0, int(row.short_name), row.short_name)
    return (1, 0, normalize_identifier(row.short_name))


def write_room_table(path: Path, rows: tuple[RoomRow, ...]) -> tuple[RoomRow, ...]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=COLUMNS)
            writer.writeheader()
            for row in sorted(rows, key=_sort_key):
                writer.writerow(
                    {
                        "群名": row.display_name,
                        "简称": row.short_name,
                        "房间ID": row.room_username,
                        "模式": "双打" if row.mode == "doubles" else "单打",
                    }
                )
        temporary.replace(path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    return rows


def sync_room_table(
    connection: sqlite3.Connection,
    path: Path | None,
    *,
    on_write_error: Callable[[OSError], None] | None = None,
    excluded_room_usernames: Collection[str] = (),
) -> tuple[RoomRow, ...]:
    """Register newly collected score rooms and refresh known group names.

    ``excluded_room_usernames`` are collector-only targets, such as a group
    that receives scheduled announcements.  They may have messages and member
    snapshots in the database, but must never be auto-promoted into the score
    room table merely because their title happens to contain a group number.
    """
    rows = list(load_room_table(path))
    positions = {row.room_username: index for index, row in enumerate(rows)}
    taken = {normalize_identifier(row.short_name) for row in rows}
    excluded = {str(value or "").strip() for value in excluded_room_usernames}
    changed = False
    for record in connection.execute(
        "select room_username, display_name from groups order by display_name"
    ):
        room_username = str(record["room_username"] or "")
        display_name = str(record["display_name"] or "")
        if not room_username:
            continue
        if room_username in excluded:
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
        try:
            write_room_table(path, result)
        except OSError as error:
            if on_write_error is None:
                raise
            on_write_error(error)
    return result


def find_room(rows: tuple[RoomRow, ...], room_username: str) -> RoomRow | None:
    return next((row for row in rows if row.room_username == room_username), None)


def resolve_room(
    connection: sqlite3.Connection,
    path: Path | None,
    value: str,
    *,
    on_write_error: Callable[[OSError], None] | None = None,
    excluded_room_usernames: Collection[str] = (),
) -> tuple[str, tuple[RoomRow, ...]]:
    """Turn "2", "2群", or a full room ID into the room ID to query."""
    rows = sync_room_table(
        connection,
        path,
        on_write_error=on_write_error,
        excluded_room_usernames=excluded_room_usernames,
    )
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
    exact_display_matches = [
        row for row in rows if normalize_identifier(row.display_name) == key
    ]
    if len(exact_display_matches) == 1:
        return exact_display_matches[0].room_username, rows
    if len(exact_display_matches) > 1:
        candidates = "、".join(
            f"{row.display_name}（{row.short_name}={row.room_username}）"
            for row in exact_display_matches
        )
        raise ValueError(f"群名 {candidate} 匹配多个候选：{candidates}；请使用准确简称或房间ID")
    # Numeric shorthands must be exact: "1群" must never fall through and
    # match the display name of "10群".
    display_matches = [] if key.isdigit() else [
        row for row in rows if key and key in normalize_identifier(row.display_name)
    ]
    if len(display_matches) == 1:
        return display_matches[0].room_username, rows
    if len(display_matches) > 1:
        candidates = "、".join(
            f"{row.display_name}（{row.short_name}={row.room_username}）"
            for row in display_matches
        )
        raise ValueError(f"群名 {candidate} 匹配多个候选：{candidates}；请使用准确简称或房间ID")
    known = "、".join(f"{row.short_name}={row.room_username}" for row in rows)
    raise ValueError(
        f"无法识别群简称 {candidate}；已知简称：{known or '（空，请先采集或手工填写群组简称表）'}"
    )
