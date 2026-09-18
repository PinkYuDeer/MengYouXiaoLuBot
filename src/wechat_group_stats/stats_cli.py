from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from .points import (
    MemberIndex,
    analyze_points,
    export_csv_tables,
    load_aliases,
    resolve_period,
    save_alias,
    write_aliases,
)
from .online_config import load_scheduled_extra_rooms
from .rooms import RoomRow, find_room, resolve_room, sync_room_table
from .recall_sync import reconcile_log_line, request_recall_reconcile


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = ROOT / "data" / "wechat-ai" / "group_stats" / "group_stats.db"
DEFAULT_POINT_ALIASES = ROOT / "config" / "积分别名表.csv"
DEFAULT_ROOM_TABLE = ROOT / "config" / "群组简称表.csv"

for stream in (sys.stdout, sys.stderr):
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8")


def connect(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise SystemExit(f"统计数据库尚未生成: {path}")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def scalar(connection: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> int:
    row = connection.execute(sql, params).fetchone()
    return int(row[0] or 0) if row else 0


def output(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def status(
    connection: sqlite3.Connection,
    database_path: Path,
    room_table: tuple[RoomRow, ...] = (),
) -> dict[str, Any]:
    groups = [dict(row) for row in connection.execute(
        "select room_username, display_name, owner_username, room_capacity, member_count, synced_at "
        "from groups order by display_name"
    )]
    for group in groups:
        room_row = find_room(room_table, group["room_username"])
        group["short_name"] = room_row.short_name if room_row else ""
        room = group["room_username"]
        group["active_members"] = scalar(
            connection,
            "select count(*) from group_members where room_username=? and active=1",
            (room,),
        )
        group["members_with_room_nickname"] = scalar(
            connection,
            "select count(*) from group_members where room_username=? and active=1 and room_nickname!=''",
            (room,),
        )
        group["messages"] = scalar(
            connection, "select count(*) from messages where room_username=?", (room,)
        )
        group["valid_text_messages"] = scalar(
            connection,
            "select count(*) from messages where room_username=? and is_valid=1 and local_type in (1,2)",
            (room,),
        )
        group["messages_with_explicit_room_nickname"] = scalar(
            connection,
            "select count(*) from messages where room_username=? and sender_room_nickname_is_explicit=1",
            (room,),
        )
        group["invalid_recalled_messages"] = scalar(
            connection,
            "select count(*) from messages where room_username=? and is_valid=0 and invalid_reason='recalled'",
            (room,),
        )
        group["recall_events"] = scalar(
            connection, "select count(*) from recall_events where room_username=?", (room,)
        )
        group["unmatched_recall_events"] = scalar(
            connection,
            "select count(*) from recall_events where room_username=? and match_confidence='unmatched'",
            (room,),
        )
    return {"database": str(database_path.resolve()), "groups": groups}


def members(connection: sqlite3.Connection, room: str, limit: int) -> dict[str, Any]:
    rows = [dict(row) for row in connection.execute(
        """
        select member_username, room_nickname, global_nickname, remark, alias,
               member_state, active, last_seen_at
        from group_members
        where room_username = ?
        order by active desc, room_nickname, global_nickname
        limit ?
        """,
        (room, limit),
    )]
    return {"room_username": room, "count": len(rows), "members": rows}


def summary(connection: sqlite3.Connection, room: str, since: int, limit: int) -> dict[str, Any]:
    rows = [dict(row) for row in connection.execute(
        """
        with filtered as (
            select * from messages
            where room_username = ? and is_valid = 1 and local_type in (1, 2)
              and created_at >= ?
        ), latest_names as (
            select sender_username, sender_room_nickname, sender_global_nickname,
                   sender_room_nickname_is_explicit,
                   row_number() over (
                       partition by sender_username
                       order by created_at desc, sort_seq desc
                   ) as name_rank
            from filtered
        ), aggregates as (
            select sender_username, count(*) as valid_message_count,
                   min(created_at) as first_message_at,
                   max(created_at) as last_message_at
            from filtered
            group by sender_username
        )
        select aggregates.sender_username,
               latest_names.sender_room_nickname as room_nickname,
               latest_names.sender_global_nickname as global_nickname,
               latest_names.sender_room_nickname_is_explicit as room_nickname_is_explicit,
               aggregates.valid_message_count,
               aggregates.first_message_at,
               aggregates.last_message_at
        from aggregates
        join latest_names on latest_names.sender_username = aggregates.sender_username
                         and latest_names.name_rank = 1
        order by aggregates.valid_message_count desc, aggregates.last_message_at desc
        limit ?
        """,
        (room, since, limit),
    )]
    return {"room_username": room, "since": since, "count": len(rows), "members": rows}


def recalls(connection: sqlite3.Connection, room: str, limit: int) -> dict[str, Any]:
    rows = [dict(row) for row in connection.execute(
        """
        select event_key, actor_display_name, content, occurred_at,
               matched_message_key, match_method, match_confidence
        from recall_events
        where room_username = ?
        order by occurred_at desc
        limit ?
        """,
        (room, limit),
    )]
    return {"room_username": room, "count": len(rows), "recalls": rows}


ROOM_HELP = "群 ID 或群简称，例如 49288330907@chatroom、2、2群"


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Query the realtime WeChat statistics database.")
    root.add_argument("--database", type=Path, default=DEFAULT_DB)
    root.add_argument(
        "--rooms",
        type=Path,
        default=DEFAULT_ROOM_TABLE,
        help="群名、简称与房间 ID 的对照表，群名会自动更新。",
    )
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("status")

    member_command = commands.add_parser("members")
    member_command.add_argument("room", help=ROOM_HELP)
    member_command.add_argument("--limit", type=int, default=20)

    summary_command = commands.add_parser("summary")
    summary_command.add_argument("room", help=ROOM_HELP)
    summary_command.add_argument("--since", type=int, default=0, help="Unix timestamp, inclusive")
    summary_command.add_argument("--limit", type=int, default=50)

    recall_command = commands.add_parser("recalls")
    recall_command.add_argument("room", help=ROOM_HELP)
    recall_command.add_argument("--limit", type=int, default=20)

    confirm_command = commands.add_parser(
        "confirm",
        help="Confirm a template ID as an exact group member alias.",
    )
    confirm_command.add_argument("room", help=ROOM_HELP)
    confirm_command.add_argument("input_id", help="模板中的玩家 ID")
    confirm_command.add_argument("room_nickname", help="准确的完整群昵称")
    confirm_command.add_argument("--aliases", type=Path, default=DEFAULT_POINT_ALIASES)

    points_command = commands.add_parser(
        "points",
        help="Parse valid point templates and build rank/point tables.",
    )
    points_command.add_argument("room", help=ROOM_HELP)
    points_command.add_argument("--date", help="Asia/Shanghai date, for example 2026-08-30")
    points_command.add_argument("--start", help="Inclusive local datetime or Unix timestamp")
    points_command.add_argument("--end", help="Exclusive local datetime or Unix timestamp")
    points_command.add_argument("--timezone", default="Asia/Shanghai")
    points_command.add_argument("--aliases", type=Path, default=DEFAULT_POINT_ALIASES)
    points_command.add_argument(
        "--trust",
        action="store_true",
        help="Accept medium/high confidence matches assigned to a member (>=75%) for scoring.",
    )
    points_command.add_argument(
        "--progress",
        action="store_true",
        help="Show analysis progress on stderr.",
    )
    points_command.add_argument("--duplicate-window", type=int, default=600)
    points_command.add_argument("--output-dir", type=Path)
    points_command.add_argument("--json-output", type=Path)
    points_command.add_argument(
        "--watch",
        type=float,
        default=0,
        metavar="SECONDS",
        help="Continuously refresh the analysis and CSV files.",
    )
    return root


def main() -> None:
    args = parser().parse_args()
    connection = connect(args.database)
    try:
        # Announcement-only rooms are deliberately collected, but must not be
        # auto-added to the shorthand CSV and become scoring inputs.
        try:
            announcement_only_room_ids = {
                row["room_username"] for row in load_scheduled_extra_rooms()
            }
        except ValueError as error:
            raise SystemExit(str(error)) from error

        def warn_room_table_write(error: OSError) -> None:
            sys.stderr.write(f"Warning: 群组简称表更新失败，继续使用内存中的最新映射: {error}\n")
            sys.stderr.flush()

        read_only_command = args.command in {"status", "members", "summary", "recalls"}
        room_write_error_handler = warn_room_table_write if read_only_command else None
        room_table: tuple[RoomRow, ...] = ()
        if getattr(args, "room", None) is not None:
            try:
                args.room, room_table = resolve_room(
                    connection,
                    args.rooms,
                    args.room,
                    on_write_error=room_write_error_handler,
                    excluded_room_usernames=announcement_only_room_ids,
                )
            except (OSError, ValueError) as error:
                raise SystemExit(str(error)) from error
        room_row = find_room(room_table, getattr(args, "room", ""))

        if args.command == "status":
            payload = status(
                connection,
                args.database,
                sync_room_table(
                    connection,
                    args.rooms,
                    on_write_error=room_write_error_handler,
                    excluded_room_usernames=announcement_only_room_ids,
                ),
            )
        elif args.command == "members":
            payload = members(connection, args.room, max(1, args.limit))
        elif args.command == "summary":
            payload = summary(connection, args.room, max(0, args.since), max(1, args.limit))
        elif args.command == "recalls":
            payload = recalls(connection, args.room, max(1, args.limit))
        elif args.command == "confirm":
            member_index = MemberIndex.from_database(connection, args.room)
            member = member_index.resolve_override_target(args.room_nickname)
            if not member:
                raise SystemExit(
                    f"群成员中无法唯一定位该昵称，请复制待确认表中的准确完整群昵称: {args.room_nickname}"
                )
            try:
                save_alias(args.aliases, args.input_id, member.room_nickname or member.display_name)
            except (OSError, ValueError) as error:
                raise SystemExit(str(error)) from error
            payload = {
                "confirmed": True,
                "input_id": args.input_id,
                "room_nickname": member.room_nickname or member.display_name,
                "member_username": member.username,
                "aliases_file": str(args.aliases.resolve()),
                "next_step": "重新运行积分统计或 Excel 导出命令",
            }
        elif args.command == "points":
            progress_state = {"complete": True}
            reconciled_period: tuple[int, int] | None = None

            def report_progress(percent: int, message: str) -> None:
                width = 30
                filled = int(width * percent / 100)
                bar = "#" * filled + "-" * (width - filled)
                ending = "\n" if percent >= 100 else "\r"
                sys.stderr.write(f"[{bar}] {percent:3d}% {message:<60}{ending}")
                sys.stderr.flush()
                progress_state["complete"] = percent >= 100

            def refresh() -> dict[str, Any]:
                nonlocal reconciled_period
                # Dynamic ranges (especially an omitted --end) and aliases
                # must be refreshed on every watch iteration.
                try:
                    start_timestamp, end_timestamp, timezone = resolve_period(
                        timezone_name=args.timezone,
                        day=args.date,
                        start=args.start,
                        end=args.end,
                    )
                    explicit_period = bool(args.date or args.start or args.end)
                    period = (start_timestamp, end_timestamp)
                    if explicit_period and reconciled_period != period:
                        reconcile_result = request_recall_reconcile(
                            args.database,
                            args.room,
                            start_timestamp,
                            end_timestamp,
                        )
                        sys.stderr.write(
                            reconcile_log_line(room_row.label if room_row else args.room, reconcile_result)
                            + "\n"
                        )
                        sys.stderr.flush()
                        reconciled_period = period
                    aliases = load_aliases(args.aliases)
                    enriched_aliases = MemberIndex.from_database(
                        connection,
                        args.room,
                        aliases,
                    ).alias_table
                    if enriched_aliases != aliases:
                        aliases = write_aliases(args.aliases, enriched_aliases)
                        sys.stderr.write(f"Alias table updated: {args.aliases}\n")
                        sys.stderr.flush()
                except (OSError, ValueError) as error:
                    raise SystemExit(str(error)) from error
                progress_state["complete"] = not args.progress
                try:
                    result = analyze_points(
                        connection,
                        args.room,
                        start_timestamp,
                        end_timestamp,
                        timezone=timezone,
                        aliases=aliases,
                        duplicate_window_seconds=max(1, args.duplicate_window),
                        trust_context=args.trust,
                        progress=report_progress if args.progress else None,
                    )
                finally:
                    if args.progress and not progress_state["complete"]:
                        sys.stderr.write("\n")
                        sys.stderr.flush()
                result["room_short_name"] = room_row.short_name if room_row else ""
                result["room_label"] = room_row.label if room_row else ""
                result["room_display_name"] = room_row.display_name if room_row else ""
                result["room_table"] = [
                    {
                        "display_name": row.display_name,
                        "short_name": row.short_name,
                        "room_username": row.room_username,
                        "is_current": row.room_username == args.room,
                    }
                    for row in room_table
                ]
                if args.output_dir:
                    result["written_files"] = [
                        str(path.resolve()) for path in export_csv_tables(result, args.output_dir)
                    ]
                if args.json_output:
                    args.json_output.parent.mkdir(parents=True, exist_ok=True)
                    args.json_output.write_text(
                        json.dumps(result, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                return result

            if args.watch <= 0:
                payload = refresh()
            else:
                try:
                    while True:
                        payload = refresh()
                        output(
                            {
                                "generated_at": payload["generated_at"],
                                "valid_message_count": payload["valid_message_count"],
                                "rejected_message_count": payload["rejected_message_count"],
                                "written_files": payload.get("written_files", []),
                            }
                        )
                        time.sleep(max(1.0, args.watch))
                except KeyboardInterrupt:
                    return
        else:
            raise AssertionError(args.command)
        if args.command != "points" or args.watch <= 0:
            output(payload)
    finally:
        connection.close()


if __name__ == "__main__":
    main()
