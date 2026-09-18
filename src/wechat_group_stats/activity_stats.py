"""Group-member speech and internal-game activity, tracked from 2026-09-04."""
from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import to_excel

from .online_points import _select_rooms
from .points import AliasTable, MemberIndex, analyze_points, load_aliases
from .rooms import RoomRow, load_room_table
from .stats_cli import DEFAULT_DB, DEFAULT_POINT_ALIASES, DEFAULT_ROOM_TABLE, connect

TIMEZONE = ZoneInfo("Asia/Shanghai")
TRACKING_START = date(2026, 9, 4)
DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "outputs/activity/微信群成员活跃度统计.xlsx"
SHEETS = ("用户统计", "仅七天用户统计", "未发言名单", "未打内战名单")


def _battle_id(member: Any) -> str:
    return str(member.battle_id if member else "")


def _room_order(value: str) -> tuple[int, str]:
    return (int(value), value) if value.isdigit() else (9999, value)


def _assign_speech_ranks(rows: list[dict[str, Any]], room_numbers: Sequence[str]) -> None:
    def assign(members: Sequence[dict[str, Any]], count_key: str, rank_key: str) -> None:
        last: int | None = None
        rank = 0
        for position, row in enumerate(
            sorted(members, key=lambda item: (-int(item[count_key]), item["群昵称"])), 1
        ):
            if int(row[count_key]) != last:
                rank = position
                last = int(row[count_key])
            row[rank_key] = rank

    assign(rows, "总发言次数", "总发言排名")
    for room_number in room_numbers:
        members = [row for row in rows if room_number in row["分群"]]
        assign(members, f"{room_number}群发言次数", f"{room_number}群发言排名")


def build_activity_report(
    connection: sqlite3.Connection,
    rooms: Sequence[RoomRow],
    *,
    end_timestamp: int,
    aliases: AliasTable,
    trust: bool,
    analyzer: Callable[..., Mapping[str, Any]] = analyze_points,
) -> dict[str, Any]:
    start_timestamp = int(datetime.combine(TRACKING_START, time.min, TIMEZONE).timestamp())
    if end_timestamp <= start_timestamp:
        raise ValueError("统计结束时间必须晚于 2026-09-04 00:00")
    as_of_date = datetime.fromtimestamp(end_timestamp - 1, TIMEZONE).date()
    seven_day_start = int(datetime.combine(
        as_of_date - timedelta(days=6), time.min, TIMEZONE
    ).timestamp())
    seven_day_start = max(start_timestamp, seven_day_start)
    ordered_rooms = sorted(rooms, key=lambda room: _room_order(room.short_name))
    room_numbers = [room.short_name for room in ordered_rooms]
    room_meta = [
        {"群编号": room.short_name, "群名": room.display_name, "房间ID": room.room_username}
        for room in ordered_rooms
    ]
    rows: list[dict[str, Any]] = []
    games_by_username: dict[str, set[tuple[str, str, int]]] = defaultdict(set)
    games_by_battle: dict[str, set[tuple[str, str, int]]] = defaultdict(set)
    # Every selected/configured room is covered by the same message and points
    # analysis pipeline, even when it has not produced a valid car yet. This is
    # different from a person not belonging to that room: members show zero;
    # non-members remain blank.
    monitored_room_numbers: set[str] = set(room_numbers)
    indexes: dict[str, MemberIndex] = {}
    for room in ordered_rooms:
        index = MemberIndex.from_database(connection, room.room_username, aliases)
        indexes[room.room_username] = index
        result = analyzer(connection, room.room_username, start_timestamp, end_timestamp,
                          timezone=TIMEZONE, aliases=aliases, trust_context=trust)
        for record in result.get("valid_messages", []):
            occurred = int(record["created_at"])
            event = (room.room_username, str(record.get("message_key") or occurred), occurred)
            for player in record["participants"]:
                battle = str(player.get("room_nickname") or "")
                username = str(player.get("member_username") or "")
                if username:
                    games_by_username[username].add(event)
                if battle:
                    games_by_battle[battle].add(event)

    # A WeChat account is one person in this report even if it belongs to
    # several managed groups. Room-specific metrics remain separate below.
    people: dict[str, dict[str, Any]] = {}
    for room in ordered_rooms:
        index = indexes[room.room_username]
        messages = {
            str(row["sender_username"]): (
                int(row["count"]), int(row["last_at"]),
                int(row["seven_day_count"]),
                int(row["seven_day_last_at"]) if row["seven_day_last_at"] else 0,
            )
            for row in connection.execute(
                """select sender_username, count(*) as count, max(created_at) as last_at,
                          sum(case when created_at>=? then 1 else 0 end) as seven_day_count,
                          max(case when created_at>=? then created_at end) as seven_day_last_at
                   from messages where room_username=? and created_at>=? and created_at<?
                     and is_valid=1 and local_type!=10000 and sender_username!=''
                   group by sender_username""",
                (seven_day_start, seven_day_start, room.room_username,
                 start_timestamp, end_timestamp),
            )
        }
        for record in connection.execute(
            """select member_username, room_nickname, global_nickname, first_seen_at
               from group_members where room_username=? and active=1""", (room.room_username,)
        ):
            username = str(record["member_username"])
            member = index.member_for_username(username)
            count, last_at, seven_day_count, seven_day_last_at = messages.get(
                username, (0, 0, 0, 0)
            )
            battle = _battle_id(member)
            nickname = str(record["room_nickname"] or record["global_nickname"] or username)
            if not battle and nickname:
                resolved = index.resolve(nickname)
                if resolved.member and resolved.confidence >= 1.0:
                    battle = _battle_id(resolved.member)
            observed_from = max(start_timestamp, int(record["first_seen_at"] or start_timestamp))
            person = people.setdefault(username, {
                "微信内部ID": username,
                "分群": {},
                "观察起点": observed_from,
            })
            person["观察起点"] = min(int(person["观察起点"]), observed_from)
            person["分群"][room.short_name] = {
                "群名": room.display_name,
                "群昵称": nickname,
                "战网ID": battle,
                "发言次数": count,
                "最后发言时间": last_at or None,
                "七天发言次数": seven_day_count,
                "七天最后发言时间": seven_day_last_at or None,
                "房间ID": room.room_username,
            }

    def build_user_rows(window_start: int) -> list[dict[str, Any]]:
        weekly = window_start == seven_day_start and seven_day_start > start_timestamp
        count_key = "七天发言次数" if weekly else "发言次数"
        last_key = "七天最后发言时间" if weekly else "最后发言时间"
        answer: list[dict[str, Any]] = []
        for username, person in people.items():
            memberships = [
                (room_number, person["分群"][room_number])
                for room_number in room_numbers if room_number in person["分群"]
            ]
            battle = next(
                (str(membership["战网ID"]) for _, membership in memberships
                 if membership.get("战网ID")),
                "",
            )
            # Once any room identifies this WeChat account's BattleTag, use it
            # for all-room game attribution, including aliases found elsewhere.
            game_events = set(games_by_username.get(username, set()))
            if battle:
                game_events.update(games_by_battle.get(battle, set()))
            game_events = {event for event in game_events if event[2] >= window_start}
            monitored_memberships = {
                room_number for room_number, _ in memberships
                if room_number in monitored_room_numbers
            }
            row: dict[str, Any] = {
                "群编号": "、".join(room_number for room_number, _ in memberships),
                "群名": "、".join(str(item["群名"]) for _, item in memberships),
                "群昵称": next(
                    (str(item["群昵称"]) for _, item in memberships if item["群昵称"]),
                    username,
                ),
                "战网ID": battle,
                "微信内部ID": username,
                "总发言次数": sum(int(item[count_key]) for _, item in memberships),
                "总发言排名": 0,
                "总内战场次": len(game_events) if monitored_memberships else None,
                "总最后发言时间": max(
                    (int(item[last_key]) for _, item in memberships if item[last_key]),
                    default=None,
                ),
                "最后内战时间": (
                    max((event[2] for event in game_events), default=None)
                    if monitored_memberships else None
                ),
                "观察起点": int(person["观察起点"]),
                "分群": person["分群"],
            }
            for room in ordered_rooms:
                membership = person["分群"].get(room.short_name)
                if membership is None:
                    row[f"{room.short_name}群发言次数"] = None
                    row[f"{room.short_name}群发言排名"] = None
                    row[f"{room.short_name}群内战场次"] = None
                    row[f"{room.short_name}群最后发言时间"] = None
                    continue
                room_events = {
                    event for event in game_events if event[0] == room.room_username
                }
                row[f"{room.short_name}群发言次数"] = int(membership[count_key])
                row[f"{room.short_name}群发言排名"] = 0
                row[f"{room.short_name}群内战场次"] = (
                    len(room_events) if room.short_name in monitored_room_numbers else None
                )
                row[f"{room.short_name}群最后发言时间"] = membership[last_key]
            answer.append(row)
        _assign_speech_ranks(answer, room_numbers)
        answer.sort(key=lambda row: (
            row["总发言排名"], _room_order(row["群编号"].split("、")[0]), row["群昵称"]
        ))
        return answer

    rows = build_user_rows(start_timestamp)
    seven_day_rows = build_user_rows(seven_day_start)

    def inactive(kind: str, thresholds: tuple[int, ...]) -> dict[int, list[dict[str, Any]]]:
        last_key = "总最后发言时间" if kind == "speech" else "最后内战时间"
        answer = {}
        for days in thresholds:
            cutoff = end_timestamp - days * 86400
            answer[days] = [
                row for row in rows
                if row["观察起点"] <= cutoff
                and (row[last_key] is None or row[last_key] <= cutoff)
                and (kind != "games" or row["总内战场次"] is not None)
            ]
        return answer

    return {
        "start": start_timestamp,
        "seven_day_start": seven_day_start,
        "end": end_timestamp,
        "rooms": room_meta,
        "monitored_room_numbers": sorted(monitored_room_numbers, key=_room_order),
        "users": rows,
        "users_seven_days": seven_day_rows,
        "silent": inactive("speech", (15, 7, 3)),
        "no_games": inactive("games", (30, 15, 7)),
    }


def _time_value(timestamp: int | None) -> str:
    return datetime.fromtimestamp(timestamp, TIMEZONE).strftime("%Y-%m-%d %H:%M") if timestamp else "从统计起点无记录"


def _excel_time(timestamp: int | None) -> datetime | None:
    return datetime.fromtimestamp(timestamp, TIMEZONE).replace(tzinfo=None) if timestamp else None


def write_workbook(report: Mapping[str, Any], path: Path) -> Path:
    workbook = Workbook()
    workbook.remove(workbook.active)
    room_numbers = [str(room["群编号"]) for room in report["rooms"]]
    metric_headers = ["总计", *(f"{room_number}群" for room_number in room_numbers)]
    base_headers = ["群编号", "群昵称", "战网ID", "微信内部ID"]
    headers = [
        *base_headers,
        *metric_headers,
        *metric_headers,
        *metric_headers,
        *metric_headers,
        "最后内战",
    ]
    group_size = len(metric_headers)
    as_of = datetime.fromtimestamp(int(report["end"]) - 1, TIMEZONE).replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    )

    def add_user_sheet(name: str, title: str, rows: Sequence[Mapping[str, Any]]) -> None:
        users = workbook.create_sheet(name)
        users.append([title])
        users.append([
            "成员信息", "", "", "",
            "发言次数", *("" for _ in room_numbers),
            "发言排名", *("" for _ in room_numbers),
            "内战场次", *("" for _ in room_numbers),
            "最后发言", *("" for _ in room_numbers),
            "内战记录",
        ])
        users.append(headers)
        for row in rows:
            users.append([
                *(row[key] for key in base_headers),
                row["总发言次数"], *(row[f"{number}群发言次数"] for number in room_numbers),
                row["总发言排名"], *(row[f"{number}群发言排名"] for number in room_numbers),
                row["总内战场次"], *(row[f"{number}群内战场次"] for number in room_numbers),
                _excel_time(row["总最后发言时间"]),
                *(_excel_time(row[f"{number}群最后发言时间"]) for number in room_numbers),
                _excel_time(row["最后内战时间"]),
            ])

        last_column = users.max_column
        last_row = users.max_row
        users.merge_cells(start_row=2, start_column=1, end_row=2, end_column=4)
        for start in (5, 5 + group_size, 5 + group_size * 2, 5 + group_size * 3):
            users.merge_cells(
                start_row=2, start_column=start,
                end_row=2, end_column=start + group_size - 1,
            )
        users.freeze_panes = "E4"
        users.auto_filter.ref = f"A3:{get_column_letter(last_column)}{last_row}"
        users.sheet_view.showGridLines = True
        thin = Side(style="thin", color="D9E2F3")
        for worksheet_row in users.iter_rows(min_row=2, max_row=last_row, max_col=last_column):
            for cell in worksheet_row:
                cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
                cell.alignment = Alignment(vertical="center")
                cell.font = Font(name="Arial", size=10)
        for header_row in (2, 3):
            for cell in users[header_row]:
                cell.fill = PatternFill("solid", fgColor="4472C4")
                cell.font = Font(name="Arial", size=10, color="FFFFFF", bold=True)
                cell.alignment = Alignment(horizontal="center", vertical="center")
        users["A1"].font = Font(name="Arial", size=14, bold=True)
        users.row_dimensions[1].height = 24
        users.row_dimensions[2].height = 22
        users.row_dimensions[3].height = 22
        widths = [14, 26, 24, 28]
        widths.extend([10] * group_size * 3)
        widths.extend([18] * group_size)
        widths.append(18)
        for index, width in enumerate(widths, 1):
            users.column_dimensions[get_column_letter(index)].width = width

        first_count = 5
        first_rank = first_count + group_size
        first_games = first_rank + group_size
        first_last = first_games + group_size
        non_member_fill = PatternFill(fill_type="solid", fgColor="D9D9D9")
        for row_number, row in enumerate(rows, 4):
            memberships = row["分群"]
            for room_offset, room_number in enumerate(room_numbers, 1):
                if room_number in memberships:
                    continue
                for first_column in (first_count, first_rank, first_games, first_last):
                    users.cell(row_number, first_column + room_offset).fill = non_member_fill
        for offset in range(group_size):
            for first_column, reverse in ((first_count, False), (first_rank, True)):
                colors = ("63BE7B", "C6EFCE", "FFFFFF") if reverse else (
                    "FFFFFF", "C6EFCE", "63BE7B"
                )
                column = get_column_letter(first_column + offset)
                users.conditional_formatting.add(
                    f"{column}4:{column}{last_row}",
                    ColorScaleRule(
                        start_type="min", start_color=colors[0],
                        mid_type="percentile", mid_value=50, mid_color=colors[1],
                        end_type="max", end_color=colors[2],
                    ),
                )

            # Do not color a whole no-game column green. A game scale is useful
            # only when the visible column contains at least one game.
            game_column = first_games + offset
            game_values = [
                users.cell(row_number, game_column).value
                for row_number in range(4, last_row + 1)
            ]
            if max((value for value in game_values if isinstance(value, int)), default=0) > 0:
                column = get_column_letter(game_column)
                game_range = f"{column}4:{column}{last_row}"
                # A zero means "no games", not low activity. Mask it before the
                # color scale so only positive game counts receive a fill.
                users.conditional_formatting.add(
                    game_range,
                    CellIsRule(
                        operator="equal",
                        formula=["0"],
                        fill=PatternFill(fill_type="solid", fgColor="FFFFFF"),
                        stopIfTrue=True,
                    ),
                )
                users.conditional_formatting.add(
                    game_range,
                    ColorScaleRule(
                        start_type="min", start_color="FFFFFF",
                        mid_type="percentile", mid_value=50, mid_color="C6EFCE",
                        end_type="max", end_color="63BE7B",
                    ),
                )

        for offset in range(group_size):
            column = get_column_letter(first_last + offset)
            users.conditional_formatting.add(
                f"{column}4:{column}{last_row}",
                ColorScaleRule(
                    start_type="num", start_value=to_excel(as_of - timedelta(days=7)),
                    start_color="F8696B",
                    mid_type="num", mid_value=to_excel(as_of - timedelta(days=4)),
                    mid_color="FFFFFF",
                    end_type="num", end_value=to_excel(as_of), end_color="63BE7B",
                ),
            )
            for row_number in range(4, last_row + 1):
                users.cell(row_number, first_last + offset).number_format = "yyyy-mm-dd hh:mm"
                users.cell(row_number, first_last + offset).alignment = Alignment(
                    horizontal="center", vertical="center"
                )
        users.cell(3, last_column).alignment = Alignment(horizontal="center", vertical="center")
        for row_number in range(4, last_row + 1):
            users.cell(row_number, last_column).number_format = "yyyy-mm-dd hh:mm"
            users.cell(row_number, last_column).alignment = Alignment(
                horizontal="center", vertical="center"
            )

    add_user_sheet(
        "用户统计",
        f"微信群成员活跃度统计（自 {TRACKING_START.isoformat()} 起）",
        report["users"],
    )
    seven_day_start_date = datetime.fromtimestamp(
        int(report["seven_day_start"]), TIMEZONE
    ).date()
    add_user_sheet(
        "仅七天用户统计",
        f"微信群成员近七天活跃度统计（{seven_day_start_date.isoformat()} 至 {as_of.date().isoformat()}）",
        report["users_seven_days"],
    )

    def list_sheet(name: str, groups: Mapping[int, list[dict[str, Any]]], noun: str) -> None:
        sheet = workbook.create_sheet(name)
        sheet.append([f"{name}（统计起点 {TRACKING_START.isoformat()}；仅当前群成员）"])
        thresholds = list(groups.items())
        second_header: list[str] = []
        third_header: list[str] = []
        for days, _members in thresholds:
            second_header.extend([f"{days}天未{noun}", "", "", ""])
            third_header.extend([
                "群编号", "群昵称", "战网ID", f"最后{noun}",
            ])
        sheet.append(second_header)
        sheet.append(third_header)
        maximum = max((len(members) for _days, members in thresholds), default=0)
        for index in range(maximum):
            values: list[Any] = []
            for _days, members in thresholds:
                if index >= len(members):
                    values.extend([None, None, None, None])
                    continue
                row = members[index]
                timestamp = row["总最后发言时间" if noun == "发言" else "最后内战时间"]
                values.extend([
                    row["群编号"], row["群昵称"], row["战网ID"] or "无战网ID",
                    _excel_time(timestamp) or "从统计起点无记录",
                ])
            sheet.append(values)
        last_column = max(1, sheet.max_column)
        last_row = max(3, sheet.max_row)
        for block in range(len(thresholds)):
            start = 1 + block * 4
            sheet.merge_cells(start_row=2, start_column=start, end_row=2, end_column=start + 3)
        sheet.freeze_panes = "A4"
        sheet.auto_filter.ref = f"A3:{get_column_letter(last_column)}{last_row}"
        sheet.sheet_view.showGridLines = True
        thin = Side(style="thin", color="D9E2F3")
        for worksheet_row in sheet.iter_rows(min_row=2, max_row=last_row, max_col=last_column):
            for cell in worksheet_row:
                cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
                cell.alignment = Alignment(vertical="center")
                cell.font = Font(name="Arial", size=10)
        for header_row in (2, 3):
            for cell in sheet[header_row]:
                cell.fill = PatternFill("solid", fgColor="4472C4")
                cell.font = Font(name="Arial", size=10, color="FFFFFF", bold=True)
                cell.alignment = Alignment(horizontal="center", vertical="center")
        sheet["A1"].font = Font(name="Arial", size=14, bold=True)
        for block in range(len(thresholds)):
            widths = (14, 26, 24, 20)
            for offset, width in enumerate(widths):
                sheet.column_dimensions[get_column_letter(1 + block * 4 + offset)].width = width
            last_time_column = 4 + block * 4
            for row_number in range(4, last_row + 1):
                sheet.cell(row_number, last_time_column).number_format = "yyyy-mm-dd hh:mm"

    list_sheet("未发言名单", report["silent"], "发言")
    list_sheet("未打内战名单", report["no_games"], "打内战")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp.xlsx")
    try:
        workbook.save(temporary)
        workbook.close()
        check = load_workbook(temporary, read_only=True, data_only=False)
        try:
            if tuple(check.sheetnames) != SHEETS or any(not check[name]["A1"].value for name in SHEETS):
                raise RuntimeError("活跃度工作簿校验失败")
        finally:
            check.close()
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("--date", help="统计截至日期；默认截至当前时刻")
    command.add_argument("--room", action="append", default=[], help="群简称，可重复；默认全部")
    command.add_argument("--trust", action="store_true")
    command.add_argument("--send-to-group", action="store_true", help="生成后发送 Excel 到内幕群，不上传在线文档")
    command.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    command.add_argument("--database", type=Path, default=DEFAULT_DB)
    command.add_argument("--rooms", type=Path, default=DEFAULT_ROOM_TABLE)
    command.add_argument("--aliases", type=Path, default=DEFAULT_POINT_ALIASES)
    return command


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args()
    if args.send_to_group:
        from .linux_config import load_runtime_environment
        load_runtime_environment()
        from .linux_pipeline import require_live_collector
        asyncio.run(require_live_collector())
    end = (datetime.combine(date.fromisoformat(args.date) + timedelta(days=1), time.min, TIMEZONE)
           if args.date else datetime.now(TIMEZONE))
    rooms = _select_rooms(load_room_table(args.rooms), args.room)
    with connect(args.database) as connection:
        report = build_activity_report(connection, rooms, end_timestamp=int(end.timestamp()),
                                       aliases=load_aliases(args.aliases), trust=args.trust)
    output = write_workbook(report, args.output.resolve())
    print(f"活跃度统计完成：{output}")
    monitored = "、".join(f"{number}群" for number in report["monitored_room_numbers"])
    print(
        f"群聊：{'、'.join(room.label for room in rooms)}；用户：{len(report['users'])}；"
        f"内战监控：{monitored or '无'}"
    )
    if args.send_to_group:
        from .activity_delivery import deliver_activity
        from .linux_config import ROOT
        status = asyncio.run(deliver_activity(output, end.date().isoformat(),
                            ROOT / "data/linux/activity-delivery.json"))
        print(f"内幕群活跃度附件：{status}（未上传金山文档）", flush=True)


if __name__ == "__main__":
    main()
