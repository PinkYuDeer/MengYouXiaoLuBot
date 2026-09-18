"""Export persistent WeChat group-member changes and current departures."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .online_points import _select_rooms
from .rooms import RoomRow, load_room_table
from .stats_cli import DEFAULT_DB, DEFAULT_ROOM_TABLE, connect


TIMEZONE = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = ROOT / "outputs/online/微信群成员变动.xlsx"
SHEETS = ("按日汇总", "退群名单")
# Bump this whenever the workbook layout or the report fields change.  The
# Linux publisher keeps a small sidecar state file so an unchanged roster does
# not need an expensive openpyxl round trip on every points publish.
MEMBER_WORKBOOK_CACHE_SCHEMA_VERSION = 1
EVENT_LABELS = {
    "joined": "进群",
    "rejoined": "重新进群",
    "left": "退群",
    "renamed": "昵称变更",
}


def member_workbook_state_path(output: Path) -> Path:
    """Return the private cache sidecar used by the Linux publisher."""
    return output.with_suffix(".state.json")


def member_workbook_output_signature(path: Path) -> list[int] | None:
    """A cheap guard against reusing a file edited or replaced out of band."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return [
        int(stat.st_size),
        int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000))),
        int(getattr(stat, "st_ctime_ns", int(stat.st_ctime * 1_000_000_000))),
        int(getattr(stat, "st_ino", 0)),
    ]


def read_member_workbook_state(path: Path) -> dict[str, Any]:
    """Treat a missing or damaged cache sidecar as a normal cache miss."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _update_fingerprint(hasher: Any, value: Any) -> None:
    hasher.update(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    )
    hasher.update(b"\n")


def member_change_input_fingerprint(
    connection: sqlite3.Connection,
    rooms: Sequence[RoomRow],
) -> str:
    """Hash the part of collector state that can change this workbook.

    The collector refreshes ``groups.synced_at`` and the ``last_seen_at`` of
    active members on every poll.  The latter is liveness-only and does not
    appear in the report, so it is deliberately excluded.  ``synced_at`` is
    displayed as the latest roster-check time (and on departure rows), so it
    must remain in the digest.  A departed member's last-seen time, all emitted
    member events, selected room configuration, and every displayed membership
    field also remain in the digest.
    """
    if not rooms:
        raise ValueError("没有可统计的群")
    room_ids = [room.room_username for room in rooms]
    placeholders = ",".join("?" for _ in room_ids)
    hasher = hashlib.sha256()
    _update_fingerprint(
        hasher,
        {
            "schema": MEMBER_WORKBOOK_CACHE_SCHEMA_VERSION,
            "rooms": [
                [room.display_name, room.short_name, room.room_username]
                for room in rooms
            ],
        },
    )

    member_columns = _columns(connection, "group_members")
    has_member_events = _has_table(connection, "member_events")
    _update_fingerprint(
        hasher,
        {
            "member_events": has_member_events,
            "member_columns": sorted(
                column for column in member_columns
                if column in {"room_username", "member_username", "room_nickname", "global_nickname",
                              "active", "first_seen_at", "last_seen_at", "left_at"}
            ),
        },
    )

    # A group row disappearing makes the departure join disappear too.  The
    # live member count is health metadata, but ``synced_at`` is rendered in
    # the report and therefore needs to invalidate the cache.
    group_rows = connection.execute(
        f"select room_username, synced_at from groups where room_username in ({placeholders}) "
        "order by room_username",
        room_ids,
    )
    _update_fingerprint(
        hasher,
        [[str(row["room_username"]), row["synced_at"]] for row in group_rows],
    )

    left_expression = "coalesce(left_at, last_seen_at)" if "left_at" in member_columns else "last_seen_at"
    member_rows = connection.execute(
        f"""
        select room_username, member_username, room_nickname, global_nickname,
               active, first_seen_at,
               case when active=0 then last_seen_at else null end as departure_last_seen_at,
               case when active=0 then {left_expression} else null end as departure_left_at
        from group_members
        where room_username in ({placeholders})
        order by room_username, member_username
        """,
        room_ids,
    )
    for row in member_rows:
        _update_fingerprint(
            hasher,
            [
                row["room_username"], row["member_username"], row["room_nickname"],
                row["global_nickname"], row["active"], row["first_seen_at"],
                row["departure_last_seen_at"], row["departure_left_at"],
            ],
        )

    if has_member_events:
        event_columns = _columns(connection, "member_events")
        event_key_expression = "event_key" if "event_key" in event_columns else "rowid"
        event_rows = connection.execute(
            f"""
            select {event_key_expression} as event_key, room_username, member_username, event_type,
                   room_nickname, global_nickname, previous_room_nickname,
                   previous_global_nickname, last_seen_at, occurred_at,
                   detected_at, source
            from member_events
            where room_username in ({placeholders})
            order by occurred_at, room_username, member_username, event_type,
                     detected_at, event_key
            """,
            room_ids,
        )
        for row in event_rows:
            _update_fingerprint(
                hasher,
                [
                    row["event_key"], row["room_username"], row["member_username"],
                    row["event_type"], row["room_nickname"], row["global_nickname"],
                    row["previous_room_nickname"], row["previous_global_nickname"],
                    row["last_seen_at"], row["occurred_at"], row["detected_at"], row["source"],
                ],
            )
    return hasher.hexdigest()


def member_workbook_cache_matches(
    output: Path,
    state: Mapping[str, Any],
    input_fingerprint: str,
) -> bool:
    """Whether an existing workbook exactly corresponds to this report input."""
    return (
        output.is_file()
        and output.stat().st_size > 0
        and state.get("schema") == MEMBER_WORKBOOK_CACHE_SCHEMA_VERSION
        and state.get("input_fingerprint") == input_fingerprint
        and state.get("output_signature") == member_workbook_output_signature(output)
    )
SOURCE_LABELS = {
    "roster_diff": "成员名单差异",
    "legacy_snapshot": "历史成员快照",
}


def _has_table(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "select 1 from sqlite_master where type='table' and name=?",
        (table,),
    ).fetchone() is not None


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row["name"]) for row in connection.execute(f"pragma table_info({table})")}


def _local_datetime(timestamp: int | None) -> datetime | None:
    if not timestamp:
        return None
    # Excel stores naive wall-clock values. Removing tzinfo here preserves the
    # intended Beijing time instead of exporting the equivalent UTC hour.
    return datetime.fromtimestamp(int(timestamp), TIMEZONE).replace(tzinfo=None)


def _range_clause(
    *,
    start_timestamp: int | None,
    end_timestamp: int | None,
    column: str,
) -> tuple[str, list[int]]:
    clauses: list[str] = []
    values: list[int] = []
    if start_timestamp is not None:
        clauses.append(f"{column} >= ?")
        values.append(start_timestamp)
    if end_timestamp is not None:
        clauses.append(f"{column} < ?")
        values.append(end_timestamp)
    return (" and ".join(clauses), values)


def build_member_change_report(
    connection: sqlite3.Connection,
    rooms: Sequence[RoomRow],
    *,
    start_timestamp: int | None = None,
    end_timestamp: int | None = None,
) -> dict[str, Any]:
    room_by_id = {room.room_username: room for room in rooms}
    if not room_by_id:
        raise ValueError("没有可统计的群")
    placeholders = ",".join("?" for _ in room_by_id)
    room_ids = list(room_by_id)
    has_member_events = _has_table(connection, "member_events")
    events: list[dict[str, Any]] = []
    if has_member_events:
        range_sql, range_values = _range_clause(
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
            column="occurred_at",
        )
        where_range = f" and {range_sql}" if range_sql else ""
        for row in connection.execute(
            f"""
            select room_username, member_username, event_type, room_nickname,
                   global_nickname, previous_room_nickname,
                   previous_global_nickname, last_seen_at, occurred_at,
                   detected_at, source
            from member_events
            where room_username in ({placeholders}){where_range}
            order by occurred_at, room_username, member_username
            """,
            [*room_ids, *range_values],
        ):
            events.append(dict(row))
    else:
        # Read-only compatibility for a database that has not yet been opened
        # by the upgraded collector. First observations after each room's
        # baseline are recoverable as joins; the initial members are not.
        range_sql, range_values = _range_clause(
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
            column="m.first_seen_at",
        )
        where_range = f" and {range_sql}" if range_sql else ""
        for row in connection.execute(
            f"""
            select m.room_username, m.member_username, 'joined' as event_type,
                   m.room_nickname, m.global_nickname,
                   '' as previous_room_nickname,
                   '' as previous_global_nickname, null as last_seen_at,
                   m.first_seen_at as occurred_at,
                   m.first_seen_at as detected_at,
                   'legacy_snapshot' as source
            from group_members m
            join (
                select room_username, min(first_seen_at) as baseline_at
                from group_members group by room_username
            ) baseline on baseline.room_username=m.room_username
            where m.room_username in ({placeholders})
              and m.first_seen_at > baseline.baseline_at{where_range}
            """,
            [*room_ids, *range_values],
        ):
            events.append(dict(row))
        range_sql, range_values = _range_clause(
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
            column="last_seen_at",
        )
        where_range = f" and {range_sql}" if range_sql else ""
        for row in connection.execute(
            f"""
            select room_username, member_username, 'left' as event_type,
                   room_nickname, global_nickname, '' as previous_room_nickname,
                   '' as previous_global_nickname, last_seen_at,
                   last_seen_at as occurred_at, last_seen_at as detected_at,
                   'legacy_snapshot' as source
            from group_members
            where room_username in ({placeholders}) and active=0{where_range}
            """,
            [*room_ids, *range_values],
        ):
            events.append(dict(row))

    daily: dict[date, Counter[str]] = defaultdict(Counter)
    daily_rooms: dict[date, Counter[str]] = defaultdict(Counter)
    for event in events:
        event_day = datetime.fromtimestamp(int(event["occurred_at"]), TIMEZONE).date()
        event_type = str(event["event_type"])
        daily[event_day][event_type] += 1
        if event_type == "left":
            daily_rooms[event_day][str(event["room_username"])] += 1

    summary_rows: list[dict[str, Any]] = []
    for day in sorted(daily, reverse=True):
        counts = daily[day]
        joined = counts["joined"]
        rejoined = counts["rejoined"]
        left = counts["left"]
        summary_rows.append(
            {
                "日期": day,
                "进群": joined,
                "重新进群": rejoined,
                "退群": left,
                "净变化": joined + rejoined - left,
                "昵称变更": counts["renamed"],
                "各群退群": {
                    room.short_name: daily_rooms[day][room.room_username]
                    for room in rooms
                },
            }
        )

    member_columns = _columns(connection, "group_members")
    left_expression = "coalesce(m.left_at, m.last_seen_at)" if "left_at" in member_columns else "m.last_seen_at"
    current_departures: list[dict[str, Any]] = []
    for row in connection.execute(
        f"""
        select m.room_username, m.member_username, m.room_nickname,
               m.global_nickname, m.first_seen_at, m.last_seen_at,
               {left_expression} as left_at, g.synced_at
        from group_members m
        join groups g on g.room_username=m.room_username
        where m.room_username in ({placeholders}) and m.active=0
        """,
        room_ids,
    ):
        record = dict(row)
        event = None
        if has_member_events:
            event = connection.execute(
                """
                select detected_at, source from member_events
                where room_username=? and member_username=? and event_type='left'
                order by occurred_at desc, detected_at desc limit 1
                """,
                (record["room_username"], record["member_username"]),
            ).fetchone()
        room = room_by_id[str(record["room_username"])]
        current_departures.append(
            {
                "退群日期": datetime.fromtimestamp(int(record["left_at"]), TIMEZONE).date(),
                "群编号": room.short_name,
                "群名": room.display_name,
                "群昵称": str(record["room_nickname"] or ""),
                "微信昵称": str(record["global_nickname"] or ""),
                "微信内部ID": str(record["member_username"]),
                "首次采集": int(record["first_seen_at"]),
                "最后在群": int(record["last_seen_at"]),
                "首次缺失": int(record["left_at"]),
                "确认时间": int(event["detected_at"] if event else record["left_at"]),
                "核对时间": int(record["synced_at"]),
                "记录来源": SOURCE_LABELS.get(str(event["source"]), str(event["source"])) if event else "历史成员快照",
            }
        )
    current_departures.sort(
        key=lambda row: (
            -int(row["首次缺失"]),
            int(row["群编号"]) if str(row["群编号"]).isdigit() else 9999,
            row["群昵称"] or row["微信昵称"] or row["微信内部ID"],
        )
    )
    latest_sync = max(
        (
            int(row["synced_at"])
            for row in connection.execute(
                f"select synced_at from groups where room_username in ({placeholders})",
                room_ids,
            )
        ),
        default=0,
    )
    return {
        "generated_at": int(datetime.now(TIMEZONE).timestamp()),
        "latest_sync": latest_sync,
        "rooms": list(rooms),
        "events": events,
        "summary": summary_rows,
        "departures": current_departures,
    }


def _style_sheet(sheet: Any, widths: Sequence[int], *, header_row: int = 4) -> None:
    sheet.sheet_view.showGridLines = False
    sheet.freeze_panes = f"A{header_row + 1}"
    if sheet.max_row >= header_row:
        sheet.auto_filter.ref = f"A{header_row}:{get_column_letter(sheet.max_column)}{sheet.max_row}"
    thin = Side(style="thin", color="CBD5E1")
    for row in sheet.iter_rows(min_row=header_row, max_row=sheet.max_row):
        for cell in row:
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.font = Font(name="Arial", size=10, color="1E293B")
    for cell in sheet[header_row]:
        cell.fill = PatternFill("solid", fgColor="334155")
        cell.font = Font(name="Arial", size=10, color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width


def _title(sheet: Any, title: str, subtitle: str, note: str) -> None:
    sheet.append([title])
    sheet.append([subtitle])
    sheet.append([note])
    sheet["A1"].font = Font(name="Arial", size=16, bold=True, color="0F172A")
    sheet["A2"].font = Font(name="Arial", size=10, italic=True, color="475569")
    sheet["A3"].fill = PatternFill("solid", fgColor="FFF7ED")
    sheet["A3"].font = Font(name="Arial", size=10, color="9A3412")


def write_workbook(report: Mapping[str, Any], path: Path) -> Path:
    workbook = Workbook()
    workbook.remove(workbook.active)
    sync_text = (
        _local_datetime(int(report["latest_sync"])).strftime("%Y-%m-%d %H:%M:%S")
        if report["latest_sync"] else "无成员同步记录"
    )
    rooms: Sequence[RoomRow] = report["rooms"]

    summary = workbook.create_sheet("按日汇总")
    _title(
        summary,
        "微信群成员变动按日汇总",
        f"最新成员名单核对时间：{sync_text}（北京时间）",
        "首次同步只建立基线；其后首次出现可回填进群。退群需连续两次成员刷新缺失后确认。",
    )
    summary_headers = ["日期", "进群", "重新进群", "退群", "净变化", "昵称变更"] + [
        f"{room.label}退群" for room in rooms
    ]
    summary.append(summary_headers)
    for row in report["summary"]:
        summary.append(
            [
                row["日期"], row["进群"], row["重新进群"], row["退群"],
                row["净变化"], row["昵称变更"],
                *(row["各群退群"][room.short_name] for room in rooms),
            ]
        )
    _style_sheet(summary, [14, 10, 12, 10, 10, 12] + [12] * len(rooms))
    for cell in summary["A"][4:]:
        cell.number_format = "yyyy-mm-dd"
    for row in summary.iter_rows(min_row=5, min_col=2, max_col=summary.max_column):
        for cell in row:
            cell.number_format = "0"

    departures = workbook.create_sheet("退群名单")
    _title(
        departures,
        "微信群退群名单",
        f"最新成员名单核对时间：{sync_text}（北京时间）；仅列出当前仍不在群的成员",
        "“首次缺失”是第一次未出现在成员列表的时间；“确认时间”是连续第二次缺失并确认退群的时间，不能区分主动退群和被移出。",
    )
    departure_headers = [
        "退群日期", "群编号", "群名", "群昵称", "微信昵称", "微信内部ID",
        "首次采集", "最后在群", "首次缺失", "确认时间", "核对时间", "记录来源",
    ]
    departures.append(departure_headers)
    for row in report["departures"]:
        departures.append(
            [
                row["退群日期"], row["群编号"], row["群名"], row["群昵称"],
                row["微信昵称"], row["微信内部ID"], _local_datetime(row["首次采集"]),
                _local_datetime(row["最后在群"]), _local_datetime(row["首次缺失"]),
                _local_datetime(row["确认时间"]), _local_datetime(row["核对时间"]),
                row["记录来源"],
            ]
        )
    _style_sheet(departures, [14, 9, 34, 24, 20, 28, 21, 21, 21, 21, 21, 16])
    for cell in departures["A"][4:]:
        cell.number_format = "yyyy-mm-dd"
    for column in ("G", "H", "I", "J", "K"):
        for cell in departures[column][4:]:
            cell.number_format = "yyyy-mm-dd hh:mm:ss"

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp.xlsx")
    try:
        workbook.save(temporary)
        workbook.close()
        check = load_workbook(temporary, read_only=True, data_only=False)
        try:
            if tuple(check.sheetnames) != SHEETS:
                raise RuntimeError("成员变动工作簿 Sheet 校验失败")
            if check["按日汇总"]["A4"].value != "日期":
                raise RuntimeError("成员变动汇总表头校验失败")
            if check["退群名单"]["A4"].value != "退群日期":
                raise RuntimeError("退群名单表头校验失败")
            if check["退群名单"].max_row != len(report["departures"]) + 4:
                raise RuntimeError("退群名单行数校验失败")
        finally:
            check.close()
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("--room", action="append", default=[], help="群简称，可重复；默认配置中的全部群")
    command.add_argument("--start", help="开始日期 YYYY-MM-DD；仅限制按日汇总")
    command.add_argument("--end", help="结束日期 YYYY-MM-DD（含）；仅限制按日汇总")
    command.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    command.add_argument("--database", type=Path, default=DEFAULT_DB)
    command.add_argument("--rooms", type=Path, default=DEFAULT_ROOM_TABLE)
    return command


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args()
    if bool(args.start) != bool(args.end):
        raise SystemExit("--start/--end 必须同时使用")
    start_timestamp = None
    end_timestamp = None
    if args.start:
        start_day = date.fromisoformat(args.start)
        end_day = date.fromisoformat(args.end)
        if end_day < start_day:
            raise SystemExit("--end 不能早于 --start")
        start_timestamp = int(datetime.combine(start_day, time.min, TIMEZONE).timestamp())
        end_timestamp = int(datetime.combine(end_day + timedelta(days=1), time.min, TIMEZONE).timestamp())
    rooms = _select_rooms(load_room_table(args.rooms), args.room)
    with connect(args.database) as connection:
        report = build_member_change_report(
            connection,
            rooms,
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
        )
    output = write_workbook(report, args.output.resolve())
    print(f"成员变动统计完成：{output}")
    print(
        f"群聊：{'、'.join(room.label for room in rooms)}；"
        f"汇总日期：{len(report['summary'])}；当前退群：{len(report['departures'])}"
    )


if __name__ == "__main__":
    main()
