"""Group activity using stored speech and game results, without recalculating points."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from functools import cache
from pathlib import Path
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import to_excel

from .online_points import _select_rooms
from .points import AliasTable, MemberIndex, load_aliases
from .rooms import RoomRow, load_room_table
from .stats_cli import DEFAULT_DB, DEFAULT_POINT_ALIASES, DEFAULT_ROOM_TABLE, connect

TIMEZONE = ZoneInfo("Asia/Shanghai")
TRACKING_START = date(2026, 9, 4)
DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "outputs/activity/微信群成员活跃度统计.xlsx"
DEFAULT_SNAPSHOTS = Path(__file__).resolve().parents[2] / "data/linux/realtime-snapshots"
DEFAULT_DAILY_WORKBOOKS = Path(__file__).resolve().parents[2] / "outputs/online"
SHEETS = ("用户统计", "仅七天用户统计", "未发言名单", "未打内战名单")


def _battle_id(member: Any) -> str:
    return str(member.battle_id if member else "")


def _room_order(value: str) -> tuple[int, str]:
    return (int(value), value) if value.isdigit() else (9999, value)


def _days(start_timestamp: int, end_timestamp: int) -> list[date]:
    first = datetime.fromtimestamp(start_timestamp, TIMEZONE).date()
    last = datetime.fromtimestamp(end_timestamp - 1, TIMEZONE).date()
    return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]


def _daily_workbook_records(
    connection: sqlite3.Connection, path: Path, day: date, room_username: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Read just the car and player matrices from an already generated daily file."""
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        cars = workbook["车次表"].iter_rows(min_row=4, values_only=True)
        car_headers = list(next(cars))
        car_id_column = car_headers.index("车次ID")
        status_column = car_headers.index("积分状态")
        final_column = car_headers.index("最终登记消息")
        events: dict[str, dict[str, Any]] = {}
        counted_cars: set[str] = set()
        for values in cars:
            car_id = str(values[car_id_column] or "")
            if not car_id or car_id == "暂无记录":
                continue
            if str(values[status_column] or "").startswith("已记分"):
                counted_cars.add(car_id)
            message = str(values[final_column] or "").splitlines()
            message_key = message[0].removeprefix("msg-") if message else car_id
            events[car_id] = {
                "message_key": message_key,
                # The car time is relay start, which can be the previous day.
                # Recover score time by message key below; never use relay time.
                "created_at": int(datetime.combine(day, time(12), TIMEZONE).timestamp()),
                "participants": [],
            }
        matrix_name = "名次表" if "名次表" in workbook.sheetnames else "积分表"
        matrix = workbook[matrix_name].iter_rows(min_row=4, values_only=True)
        headers = list(next(matrix))
        player_column = headers.index("战网ID/群昵称")
        username_column = headers.index("微信ID") if "微信ID" in headers else None
        game_start = 2 if username_column is not None else 1
        game_columns = {str(car): column for column, car in enumerate(headers[game_start:-2], game_start)}
        if set(game_columns) != set(events):
            raise ValueError("车次表与成员矩阵的车次列不一致")
        for values in matrix:
            if not values[player_column] or values[player_column] == "暂无记录":
                continue
            for car_id, column in game_columns.items():
                if values[column] is not None:
                    events[car_id]["participants"].append({
                        "room_nickname": str(values[player_column]),
                        "member_username": str(values[username_column] or "") if username_column is not None else "",
                    })
        # Matrices also contain confirmed players from pending cars. Match
        # snapshot valid_messages semantics, which count only accepted cars.
        events = {car: event for car, event in events.items() if car in counted_cars}
        timestamps: dict[str, int] = {}
        if "message_key" in {row[1] for row in connection.execute("pragma table_info(messages)")}:
            keys = list({str(event["message_key"]) for event in events.values()})
            for start in range(0, len(keys), 400):
                batch = keys[start:start + 400]
                timestamps.update({str(row[0]): int(row[1]) for row in connection.execute(
                    f"select message_key, created_at from messages where room_username=? and message_key in ({','.join('?' for _ in batch)})",
                    (room_username, *batch),
                )})
        approximate = False
        for event in events.values():
            timestamp = timestamps.get(str(event["message_key"]))
            if timestamp is not None and datetime.fromtimestamp(timestamp, TIMEZONE).date() == day:
                event["created_at"] = timestamp
            elif event["participants"]:
                approximate = True
        return list(events.values()), approximate
    finally:
        workbook.close()


def _stored_game_records(
    connection: sqlite3.Connection, rooms: Sequence[RoomRow], room_starts: Mapping[str, int], *, end_timestamp: int,
    snapshot_directory: Path, daily_workbook_directory: Path,
) -> tuple[dict[str, list[Mapping[str, Any]]], dict[str, set[date]], list[str]]:
    records: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    covered: dict[str, set[date]] = defaultdict(set)
    warnings: list[str] = []
    required = {room.room_username: set(_days(room_starts[room.room_username], end_timestamp)) for room in rooms}
    # First member synchronization bounds required coverage, not historical
    # results: imported messages/snapshots can predate that synchronization.
    tracking_start = int(datetime.combine(TRACKING_START, time.min, TIMEZONE).timestamp())
    all_days = _days(tracking_start, end_timestamp) if rooms else []
    for day in all_days:
        path = snapshot_directory / f"{day.isoformat()}.json"
        results: dict[str, Mapping[str, Any]] = {}
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(payload, Mapping) or payload.get("snapshot_schema_version") != 1 or payload.get("day") != day.isoformat():
                    raise ValueError("快照版本或日期不匹配")
                if not isinstance(payload.get("results"), list):
                    raise ValueError("快照缺少 results")
                for result in payload["results"]:
                    room_id = str(result["room_username"])
                    if room_id in results:
                        raise ValueError(f"快照重复群：{room_id}")
                    results[room_id] = result
            except (OSError, ValueError, TypeError, KeyError) as error:
                warnings.append(f"快照无法使用 {path.name}：{error}")
                results = {}
        for room in rooms:
            room_id = room.room_username
            result = results.get(room_id)
            if result is not None:
                try:
                    start = int(datetime.combine(day, time.min, TIMEZONE).timestamp())
                    finish = min(end_timestamp, start + 86400)
                    if int(result["start_timestamp"]) > max(start, room_starts[room_id]) or int(result["end_timestamp"]) < finish:
                        raise ValueError("快照统计区间不完整")
                    values = result["valid_messages"]
                    if not isinstance(values, list) or any(
                        not isinstance(value, Mapping) or not isinstance(value.get("created_at"), int)
                        or not isinstance(value.get("participants"), list)
                        or any(not isinstance(player, Mapping) for player in value["participants"])
                        or datetime.fromtimestamp(value["created_at"], TIMEZONE).date() != day
                        for value in values
                    ):
                        raise ValueError("快照场次记录损坏")
                    # Keep only attribution fields across days. Full snapshots
                    # also contain messages and matching evidence we do not need.
                    records[room_id].extend({
                        "message_key": str(value.get("message_key") or value["created_at"]),
                        "created_at": value["created_at"],
                        "participants": [{
                            "room_nickname": str(player.get("room_nickname") or ""),
                            "member_username": str(player.get("member_username") or ""),
                        } for player in value["participants"]],
                    } for value in values)
                    covered[room_id].add(day)
                    continue
                except (ValueError, TypeError, KeyError) as error:
                    warnings.append(f"{room.label} {day} 快照无法使用：{error}")
            legacy = daily_workbook_directory / f"points-{room.short_name}-{day.isoformat()}.xlsx"
            if legacy.is_file():
                try:
                    legacy_records, approximate = _daily_workbook_records(connection, legacy, day, room_id)
                    if approximate:
                        warnings.append(f"{legacy.name}部分报分消息时间缺失，仅按日统计，时间以当天12:00表示")
                    records[room_id].extend(legacy_records)
                    covered[room_id].add(day)
                except (OSError, ValueError, TypeError, KeyError, StopIteration, BadZipFile) as error:
                    warnings.append(f"单日表无法使用 {legacy.name}：{error}")
    for room in rooms:
        missing = sorted(required[room.room_username] - covered[room.room_username])
        if missing:
            dates = "、".join(day.isoformat() for day in missing[:7])
            warnings.append(f"{room.label}内战记录缺少{len(missing)}天覆盖：{dates}{'…' if len(missing) > 7 else ''}")
    return dict(records), dict(covered), warnings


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
    trust: bool = False,
    snapshot_directory: Path = DEFAULT_SNAPSHOTS,
    daily_workbook_directory: Path = DEFAULT_DAILY_WORKBOOKS,
    game_end_timestamp: int | None = None,
) -> dict[str, Any]:
    start_timestamp = int(datetime.combine(TRACKING_START, time.min, TIMEZONE).timestamp())
    if end_timestamp <= start_timestamp:
        raise ValueError("统计结束时间必须晚于 2026-09-04 00:00")
    as_of_date = datetime.fromtimestamp(end_timestamp - 1, TIMEZONE).date()
    seven_day_start = int(datetime.combine(
        as_of_date - timedelta(days=6), time.min, TIMEZONE
    ).timestamp())
    seven_day_start = max(start_timestamp, seven_day_start)
    game_end_timestamp = min(end_timestamp, game_end_timestamp if game_end_timestamp is not None else end_timestamp)
    game_as_of = datetime.fromtimestamp(game_end_timestamp - 1, TIMEZONE).date()
    game_seven_day_start = max(start_timestamp, int(datetime.combine(
        game_as_of - timedelta(days=6), time.min, TIMEZONE,
    ).timestamp()))
    ordered_rooms = sorted(rooms, key=lambda room: _room_order(room.short_name))
    room_numbers = [room.short_name for room in ordered_rooms]
    room_meta = [
        {"群编号": room.short_name, "群名": room.display_name, "房间ID": room.room_username}
        for room in ordered_rooms
    ]
    rows: list[dict[str, Any]] = []
    games_by_username: dict[str, set[tuple[str, str, int]]] = defaultdict(set)
    games_by_battle: dict[str, set[tuple[str, str, int]]] = defaultdict(set)
    # ``trust`` remains a no-op for existing callers; completed results already
    # record the matching policy used by the realtime publisher.
    room_starts = {}
    for room in ordered_rooms:
        first_seen = connection.execute(
            "select min(first_seen_at) from group_members where room_username=?",
            (room.room_username,),
        ).fetchone()[0]
        room_starts[room.room_username] = max(start_timestamp, int(first_seen or start_timestamp))
    stored, game_coverage, coverage_warnings = _stored_game_records(
        connection, ordered_rooms, room_starts, end_timestamp=game_end_timestamp,
        snapshot_directory=snapshot_directory, daily_workbook_directory=daily_workbook_directory,
    )
    monitored_room_numbers = {room.short_name for room in ordered_rooms if game_coverage.get(room.room_username)}

    @cache
    def game_complete(room: RoomRow, window_start: int) -> bool:
        return set(_days(max(room_starts[room.room_username], window_start), game_end_timestamp)) <= game_coverage.get(room.room_username, set())

    indexes: dict[str, MemberIndex] = {}
    for room in ordered_rooms:
        index = MemberIndex.from_database(connection, room.room_username, aliases)
        indexes[room.room_username] = index
        for record in stored.get(room.room_username, []):
            occurred = int(record["created_at"])
            if not start_timestamp <= occurred < game_end_timestamp:
                continue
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

    def build_user_rows(window_start: int, game_window_start: int) -> list[dict[str, Any]]:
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
            game_events = {event for event in game_events if event[2] >= game_window_start}
            complete = all(game_complete(room, game_window_start) for room in ordered_rooms if room.short_name in person["分群"])

            def game_count(events: set[tuple[str, str, int]], complete: bool) -> int | str | None:
                return len(events) if complete else (f"≥{len(events)}" if events else None)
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
                "总内战场次": game_count(game_events, complete),
                "总最后发言时间": max(
                    (int(item[last_key]) for _, item in memberships if item[last_key]),
                    default=None,
                ),
                "最后内战时间": (
                    max((event[2] for event in game_events), default=None)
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
                    game_count(room_events, game_complete(room, game_window_start))
                )
                row[f"{room.short_name}群最后发言时间"] = membership[last_key]
            answer.append(row)
        _assign_speech_ranks(answer, room_numbers)
        answer.sort(key=lambda row: (
            row["总发言排名"], _room_order(row["群编号"].split("、")[0]), row["群昵称"]
        ))
        return answer

    rows = build_user_rows(start_timestamp, start_timestamp)
    seven_day_rows = build_user_rows(seven_day_start, game_seven_day_start)

    def inactive(kind: str, thresholds: tuple[int, ...]) -> dict[int, list[dict[str, Any]]]:
        last_key = "总最后发言时间" if kind == "speech" else "最后内战时间"
        answer = {}
        for days in thresholds:
            cutoff = (end_timestamp if kind == "speech" else game_end_timestamp) - days * 86400
            if kind == "games":
                # Legacy files may only establish the calendar day of a game.
                # Use complete days for inactivity to avoid a false positive
                # when a caller supplies an end time in the middle of a day.
                cutoff = int(datetime.combine(
                    datetime.fromtimestamp(cutoff, TIMEZONE).date(), time.min, TIMEZONE,
                ).timestamp())
            answer[days] = [
                row for row in rows
                if row["观察起点"] <= cutoff
                and (row[last_key] is None or row[last_key] <= cutoff)
                and (kind != "games" or all(
                    game_complete(room, max(start_timestamp, cutoff))
                    for room in ordered_rooms if room.short_name in row["分群"]
                ))
            ]
        return answer

    return {
        "start": start_timestamp,
        "seven_day_start": seven_day_start,
        "end": end_timestamp,
        "game_end": game_end_timestamp,
        "game_seven_day_start": game_seven_day_start,
        "rooms": room_meta,
        "monitored_room_numbers": sorted(monitored_room_numbers, key=_room_order),
        "game_coverage": {room: sorted(day.isoformat() for day in days) for room, days in game_coverage.items()},
        "coverage_warnings": coverage_warnings,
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
    coverage_note = (
        "；内战记录说明：覆盖不完整时≥N为已知场次下限，空白为未知，最后内战为已知记录；未打名单仅含近期覆盖完整成员。"
        + "；".join(report.get("coverage_warnings", []))
        if report.get("coverage_warnings") else ""
    )
    game_end = datetime.fromtimestamp(int(report["game_end"]) - 1, TIMEZONE)
    game_start = datetime.fromtimestamp(int(report["game_seven_day_start"]), TIMEZONE)
    game_period_note = f"；内战记录截至 {game_end:%Y-%m-%d %H:%M:%S}"

    def add_user_sheet(name: str, title: str, rows: Sequence[Mapping[str, Any]]) -> None:
        users = workbook.create_sheet(name)
        users.append([title + game_period_note + coverage_note])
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
        if coverage_note:
            users["A1"].alignment = Alignment(wrap_text=True, vertical="center")
            users.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_column)
        users.row_dimensions[1].height = 24
        if coverage_note:
            users.row_dimensions[1].height = 72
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
        f"微信群成员近七天活跃度统计（发言 {seven_day_start_date.isoformat()} 至 {as_of.date().isoformat()}；内战 {game_start:%Y-%m-%d} 至 {game_end:%Y-%m-%d}）",
        report["users_seven_days"],
    )

    def list_sheet(name: str, groups: Mapping[int, list[dict[str, Any]]], noun: str) -> None:
        sheet = workbook.create_sheet(name)
        sheet.append([f"{name}（统计起点 {TRACKING_START.isoformat()}；仅当前群成员）" + game_period_note + coverage_note])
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
        if coverage_note:
            sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_column)
            sheet["A1"].alignment = Alignment(wrap_text=True, vertical="center")
            sheet.row_dimensions[1].height = 72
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
    command.add_argument("--trust", action="store_true", help="兼容旧参数；仅复用已有结果，不重新分析积分")
    command.add_argument("--snapshots", type=Path, default=DEFAULT_SNAPSHOTS, help="实时每日分析快照目录")
    command.add_argument("--daily-workbooks", type=Path, default=DEFAULT_DAILY_WORKBOOKS, help="缺日补充用的已有分群单日积分表目录")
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
    game_end = end if args.date else datetime.combine(end.date(), time.min, TIMEZONE)
    rooms = _select_rooms(load_room_table(args.rooms), args.room)
    with connect(args.database) as connection:
        report = build_activity_report(connection, rooms, end_timestamp=int(end.timestamp()),
                                       aliases=load_aliases(args.aliases), trust=args.trust,
                                       snapshot_directory=args.snapshots,
                                       daily_workbook_directory=args.daily_workbooks,
                                       game_end_timestamp=int(game_end.timestamp()))
    output = write_workbook(report, args.output.resolve())
    print(f"活跃度统计完成：{output}")
    monitored = "、".join(f"{number}群" for number in report["monitored_room_numbers"])
    print(
        f"群聊：{'、'.join(room.label for room in rooms)}；用户：{len(report['users'])}；"
        f"内战记录覆盖：{monitored or '无'}；仅复用已生成结果，不重新分析积分"
    )
    for warning in report["coverage_warnings"]:
        print(f"内战覆盖警告：{warning}")
    print(f"发言截至 {end:%Y-%m-%d %H:%M:%S}；内战截至 {game_end - timedelta(seconds=1):%Y-%m-%d %H:%M:%S}")
    if args.send_to_group:
        from .activity_delivery import deliver_activity
        from .linux_config import ROOT
        status = asyncio.run(deliver_activity(output, end.date().isoformat(),
                            ROOT / "data/linux/activity-delivery.json"))
        print(f"内幕群活跃度附件：{status}（未上传金山文档）", flush=True)


if __name__ == "__main__":
    main()
