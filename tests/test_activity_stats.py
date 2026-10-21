from __future__ import annotations

import sqlite3
import json
import tempfile
import unittest
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook

from wechat_group_stats.activity_stats import SHEETS, build_activity_report, main, parser, write_workbook
from wechat_group_stats.points import AliasTable
from wechat_group_stats.rooms import RoomRow


TZ = ZoneInfo("Asia/Shanghai")


def stamp(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=TZ).timestamp())


class ActivityStatsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.snapshots = Path(self.directory.name)
        self.daily_workbooks = self.snapshots / "workbooks"
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            create table group_members (
              room_username text, member_username text, room_nickname text,
              global_nickname text, remark text, alias text, active integer,
              first_seen_at integer
            );
            create table messages (
              room_username text, sender_username text, created_at integer,
              is_valid integer, local_type integer
            );
        """)
        self.room = RoomRow("测试群", "2", "room@chatroom")
        self.db.executemany("insert into group_members values (?,?,?,?,?,?,?,?)", [
            (self.room.room_username, "alice", "Alice#1001", "", "", "", 1, stamp("2026-09-01 00:00")),
            (self.room.room_username, "bob", "Bob#1002", "", "", "", 1, stamp("2026-09-04 00:00")),
            (self.room.room_username, "charlie", "Charlie#1003", "", "", "", 1, stamp("2026-09-04 00:00")),
            (self.room.room_username, "left", "Left#1004", "", "", "", 0, stamp("2026-09-04 00:00")),
        ])
        self.db.executemany("insert into messages values (?,?,?,?,?)", [
            (self.room.room_username, "alice", stamp("2026-09-10 12:00"), 1, 1),
            (self.room.room_username, "alice", stamp("2026-09-11 12:00"), 1, 3),
            (self.room.room_username, "bob", stamp("2026-09-12 12:00"), 0, 1),
            (self.room.room_username, "bob", stamp("2026-09-13 12:00"), 1, 10000),
        ])
        self.write_snapshots([self.room])

    def tearDown(self) -> None:
        self.db.close()
        self.directory.cleanup()

    def write_snapshots(self, rooms, *, records=None) -> None:
        for offset in range(17):
            day = datetime(2026, 9, 4, tzinfo=TZ) + timedelta(days=offset)
            payload = {
                "snapshot_schema_version": 1,
                "day": day.date().isoformat(),
                "results": [{
                    "room_username": room.room_username,
                    "start_timestamp": int(day.timestamp()),
                    "end_timestamp": int((day + timedelta(days=1)).timestamp()),
                    "valid_messages": (self.analyzer()["valid_messages"] if records is None else records)
                        if offset == 8 and room == self.room else [],
                } for room in rooms],
            }
            (self.snapshots / f"{day.date().isoformat()}.json").write_text(json.dumps(payload), encoding="utf-8")

    @staticmethod
    def analyzer(*args, **kwargs):
        return {"valid_messages": [{"created_at": stamp("2026-09-12 20:00"), "participants": [
            {"room_nickname": "Alice#1001", "member_username": "alice"},
            {"room_nickname": "Bob#1002", "member_username": "bob"},
        ]}]}

    def test_counts_ranks_thresholds_and_wip(self) -> None:
        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, snapshot_directory=self.snapshots,
            daily_workbook_directory=self.daily_workbooks,
        )
        users = {row["群昵称"].split("#")[0]: row for row in report["users"]}
        self.assertEqual(set(users), {"Alice", "Bob", "Charlie"})
        self.assertEqual((users["Alice"]["总发言次数"], users["Alice"]["总发言排名"]), (2, 1))
        self.assertEqual((users["Bob"]["总发言次数"], users["Bob"]["总发言排名"]), (0, 2))
        self.assertEqual((users["Alice"]["总内战场次"], users["Bob"]["总内战场次"], users["Charlie"]["总内战场次"]), (1, 1, 0))
        self.assertEqual(len(report["users_seven_days"]), len(report["users"]))
        self.assertEqual({r["群昵称"] for r in report["silent"][15]}, {"Bob#1002", "Charlie#1003"})
        self.assertEqual({r["群昵称"] for r in report["silent"][7]}, {"Alice#1001", "Bob#1002", "Charlie#1003"})
        self.assertEqual(report["no_games"][30], [])
        self.assertEqual({r["群昵称"] for r in report["no_games"][15]}, {"Charlie#1003"})

    def test_new_member_is_not_prematurely_inactive(self) -> None:
        self.db.execute("update group_members set first_seen_at=? where member_username='charlie'",
                        (stamp("2026-09-19 00:00"),))
        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=False, snapshot_directory=self.snapshots,
            daily_workbook_directory=self.daily_workbooks,
        )
        self.assertFalse(any(row["群昵称"] == "Charlie#1003" for rows in report["silent"].values() for row in rows))

    def test_workbook_has_exactly_four_sheets(self) -> None:
        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, snapshot_directory=self.snapshots,
            daily_workbook_directory=self.daily_workbooks,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = write_workbook(report, Path(directory) / "activity.xlsx")
            book = load_workbook(path, read_only=False)
            try:
                self.assertEqual(tuple(book.sheetnames), SHEETS)
                self.assertIn("2026-09-14", book["仅七天用户统计"]["A1"].value)
                self.assertEqual(book["用户统计"]["A3"].value, "群编号")
                self.assertEqual(book["用户统计"]["E3"].value, "总计")
                self.assertEqual(book["用户统计"]["B4"].value, "Alice#1001")
                self.assertGreater(len(book["用户统计"].conditional_formatting), 0)
            finally:
                book.close()

    def test_same_wechat_account_is_aggregated_across_rooms_in_number_order(self) -> None:
        other = RoomRow("内幕群", "0", "inside@chatroom")
        self.db.executemany("insert into group_members values (?,?,?,?,?,?,?,?)", [
            (other.room_username, "alice", "早序昵称", "", "", "", 1, stamp("2026-09-04 00:00")),
            (other.room_username, "only_inside", "Inside#2001", "", "", "", 1, stamp("2026-09-04 00:00")),
        ])
        self.db.executemany("insert into messages values (?,?,?,?,?)", [
            (other.room_username, "alice", stamp("2026-09-15 12:00"), 1, 1),
            (other.room_username, "only_inside", stamp("2026-09-16 12:00"), 1, 1),
        ])
        self.write_snapshots([self.room, other])

        report = build_activity_report(
            self.db, [self.room, other], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, snapshot_directory=self.snapshots,
            daily_workbook_directory=self.daily_workbooks,
        )
        alice_rows = [row for row in report["users"] if row["微信内部ID"] == "alice"]
        self.assertEqual(len(alice_rows), 1)
        alice = alice_rows[0]
        self.assertEqual(alice["群编号"], "0、2")
        self.assertEqual(alice["群昵称"], "早序昵称")
        self.assertEqual(alice["战网ID"], "Alice#1001")
        self.assertEqual(alice["总发言次数"], 3)
        self.assertEqual(alice["0群发言次数"], 1)
        self.assertEqual(alice["2群发言次数"], 2)
        inside = next(row for row in report["users"] if row["微信内部ID"] == "only_inside")
        self.assertIsNone(inside["2群发言次数"])
        self.assertEqual(inside["0群内战场次"], 0)
        self.assertIsNone(inside["2群内战场次"])

        with tempfile.TemporaryDirectory() as directory:
            path = write_workbook(report, Path(directory) / "activity.xlsx")
            book = load_workbook(path, read_only=False)
            try:
                sheet = book["用户统计"]
                inside_row = next(
                    cell.row for cell in sheet["D"] if cell.value == "only_inside"
                )
                # With rooms 0 and 2, columns F/I/L/O are room 0 and
                # G/J/M/P are room 2. Membership zero stays visible/unfilled;
                # non-membership stays blank and is shaded gray.
                self.assertEqual(sheet.cell(inside_row, 12).value, 0)
                self.assertEqual(sheet.cell(inside_row, 12).fill.fill_type, None)
                for column in (7, 10, 13, 16):
                    cell = sheet.cell(inside_row, column)
                    self.assertIsNone(cell.value)
                    self.assertEqual(cell.fill.fill_type, "solid")
                    self.assertEqual(cell.fill.fgColor.rgb, "00D9D9D9")
            finally:
                book.close()

    def test_seven_day_sheet_uses_calendar_week_window(self) -> None:
        self.db.execute(
            "insert into messages values (?,?,?,?,?)",
            (self.room.room_username, "alice", stamp("2026-09-18 12:00"), 1, 1),
        )
        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, snapshot_directory=self.snapshots,
            daily_workbook_directory=self.daily_workbooks,
        )
        full = next(row for row in report["users"] if row["微信内部ID"] == "alice")
        weekly = next(
            row for row in report["users_seven_days"] if row["微信内部ID"] == "alice"
        )
        self.assertEqual(full["总发言次数"], 3)
        self.assertEqual(weekly["总发言次数"], 1)
        self.assertEqual(weekly["总内战场次"], 0)
        self.assertEqual(report["seven_day_start"], stamp("2026-09-14 00:00"))

    def test_zero_game_columns_have_no_color_scale(self) -> None:
        self.write_snapshots([self.room], records=[])
        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, snapshot_directory=self.snapshots,
            daily_workbook_directory=self.daily_workbooks,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = write_workbook(report, Path(directory) / "activity.xlsx")
            book = load_workbook(path, read_only=False)
            try:
                sheet = book["用户统计"]
                ranges = {str(item.sqref) for item in sheet.conditional_formatting}
                # One configured room gives total + one room column. Internal
                # game columns are I:J and both have a maximum of zero.
                self.assertFalse(any(value.startswith("I4:") for value in ranges))
                self.assertFalse(any(value.startswith("J4:") for value in ranges))
            finally:
                book.close()

    def test_zero_game_cells_are_masked_when_column_has_positive_values(self) -> None:
        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, snapshot_directory=self.snapshots,
            daily_workbook_directory=self.daily_workbooks,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = write_workbook(report, Path(directory) / "activity.xlsx")
            book = load_workbook(path, read_only=False)
            try:
                sheet = book["用户统计"]
                # One room means internal-game columns are I (total) and J
                # (room). Both contain positive and zero values.
                for cell_range in ("I4:I6", "J4:J6"):
                    rules = list(sheet.conditional_formatting[cell_range])
                    self.assertEqual([rule.type for rule in rules], ["cellIs", "colorScale"])
                    self.assertEqual(rules[0].operator, "equal")
                    self.assertEqual(rules[0].formula, ["0"])
                    self.assertTrue(rules[0].stopIfTrue)
            finally:
                book.close()

    def report(self, **kwargs):
        return build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), snapshot_directory=self.snapshots,
            daily_workbook_directory=self.daily_workbooks, **kwargs,
        )

    def write_daily_workbook(self, day: str, *, empty=False, relay_at=None, status="已记分") -> Path:
        book = Workbook()
        cars = book.active
        cars.title = "车次表"
        cars.append(["title"])
        cars.append(["subtitle"])
        cars.append([])
        cars.append(["车次ID", "日期", "时间", "积分状态", "最终登记消息"])
        matrix = book.create_sheet("名次表")
        matrix.append(["title"])
        matrix.append(["subtitle"])
        matrix.append([])
        matrix.append(["战网ID/群昵称", "微信ID", *([] if empty else ["车01"]), "局数", "平均名次"])
        if empty:
            cars.append(["暂无记录"])
            matrix.append(["暂无记录"])
        else:
            occurred = relay_at or datetime.fromisoformat(day + " 20:00")
            cars.append(["车01", occurred, occurred, status, "msg-score-1\n发送人\n报分内容"])
            matrix.append(["Alice#1001", "alice", 1, 1, 1])
            matrix.append(["Bob#1002", "bob", None, 0, 0])
        self.daily_workbooks.mkdir(exist_ok=True)
        path = self.daily_workbooks / f"points-2-{day}.xlsx"
        book.save(path)
        book.close()
        return path

    def test_missing_snapshot_keeps_known_lower_bound_and_avoids_false_inactivity(self) -> None:
        (self.snapshots / "2026-09-19.json").unlink()
        report = self.report()
        users = {row["微信内部ID"]: row for row in report["users"]}
        self.assertEqual(users["alice"]["总内战场次"], "≥1")
        self.assertIsNone(users["charlie"]["总内战场次"])
        self.assertEqual(report["no_games"][7], [])
        self.assertTrue(report["coverage_warnings"])
        self.assertEqual(users["alice"]["总发言次数"], 2)
        with tempfile.TemporaryDirectory() as directory:
            output = write_workbook(report, Path(directory) / "activity.xlsx")
            with closing(load_workbook(output, read_only=True)) as book:
                self.assertEqual(tuple(book.sheetnames), SHEETS)
                self.assertIn("≥N", book["用户统计"]["A1"].value)
                self.assertIn("2026-09-19", book["未打内战名单"]["A1"].value)

    def test_early_gap_does_not_block_complete_recent_no_game_windows(self) -> None:
        (self.snapshots / "2026-09-04.json").unlink()
        report = self.report()
        self.assertEqual({row["微信内部ID"] for row in report["no_games"][7]}, {"alice", "bob", "charlie"})
        self.assertEqual({row["微信内部ID"] for row in report["no_games"][15]}, {"charlie"})

    def test_empty_legacy_daily_workbook_fills_missing_coverage_as_known_zero(self) -> None:
        (self.snapshots / "2026-09-19.json").unlink()
        self.write_daily_workbook("2026-09-19", empty=True)
        report = self.report()
        self.assertEqual(report["coverage_warnings"], [])
        self.assertEqual(next(row for row in report["users"] if row["微信内部ID"] == "charlie")["总内战场次"], 0)

    def test_legacy_day_uses_score_message_time_instead_of_previous_day_relay(self) -> None:
        (self.snapshots / "2026-09-12.json").unlink()
        self.write_daily_workbook("2026-09-12", relay_at=datetime(2026, 9, 11, 23, 30))
        self.db.execute("alter table messages add column message_key text")
        self.db.execute("insert into messages values (?,?,?,?,?,?)", (
            self.room.room_username, "alice", stamp("2026-09-12 21:23"), 1, 1, "score-1",
        ))
        report = self.report()
        alice = next(row for row in report["users"] if row["微信内部ID"] == "alice")
        self.assertEqual(alice["总内战场次"], 1)
        self.assertEqual(alice["最后内战时间"], stamp("2026-09-12 21:23"))
        self.assertEqual(report["coverage_warnings"], [])

    def test_legacy_missing_message_time_is_explicitly_day_granular(self) -> None:
        (self.snapshots / "2026-09-12.json").unlink()
        self.write_daily_workbook("2026-09-12", relay_at=datetime(2026, 9, 11, 23, 30))
        report = self.report()
        alice = next(row for row in report["users"] if row["微信内部ID"] == "alice")
        self.assertEqual(alice["总内战场次"], 1)
        self.assertEqual(alice["最后内战时间"], stamp("2026-09-12 12:00"))
        self.assertTrue(any("仅按日统计" in warning for warning in report["coverage_warnings"]))

    def test_snapshot_precedes_legacy_fallback_and_duplicate_events_are_not_recounted(self) -> None:
        records = self.analyzer()["valid_messages"]
        self.write_snapshots([self.room], records=records + records)
        self.write_daily_workbook("2026-09-12")
        self.assertEqual(next(row for row in self.report()["users"] if row["微信内部ID"] == "alice")["总内战场次"], 1)

    def test_new_group_does_not_need_snapshots_before_first_observation(self) -> None:
        self.db.execute("update group_members set first_seen_at=?", (stamp("2026-09-19 08:00"),))
        for offset in range(15):
            (self.snapshots / f"2026-09-{4 + offset:02d}.json").unlink()
        report = self.report()
        self.assertEqual(report["coverage_warnings"], [])

    def test_historical_snapshots_before_first_member_sync_still_count(self) -> None:
        self.db.execute("update group_members set first_seen_at=?", (stamp("2026-09-19 08:00"),))
        users = {row["微信内部ID"]: row for row in self.report()["users"]}
        self.assertEqual(users["alice"]["总内战场次"], 1)
        self.assertEqual(users["bob"]["总内战场次"], 1)

    def test_legacy_counts_only_accepted_cars_including_x_void_status(self) -> None:
        (self.snapshots / "2026-09-12.json").unlink()
        for status, expected in (("待确认：Bob", 0), ("已记分（X名次作废）", 1)):
            with self.subTest(status=status):
                self.write_daily_workbook("2026-09-12", status=status)
                alice = next(row for row in self.report()["users"] if row["微信内部ID"] == "alice")
                self.assertEqual(alice["总内战场次"], expected)

    def test_manual_and_scheduled_cli_only_read_stored_results(self) -> None:
        for send in (False, True):
            with self.subTest(send_to_group=send):
                output = self.snapshots / "activity.xlsx"
                arguments = ["activity", "--trust", "--date", "2026-09-20", "--output", str(output),
                             "--snapshots", str(self.snapshots), "--daily-workbooks", str(self.daily_workbooks)]
                if send:
                    arguments.append("--send-to-group")
                with (
                    patch("sys.argv", arguments), patch("sys.stdout", new_callable=StringIO) as stdout,
                    patch("wechat_group_stats.activity_stats.connect", return_value=nullcontext(self.db)),
                    patch("wechat_group_stats.activity_stats.load_room_table", return_value=[self.room]),
                    patch("wechat_group_stats.activity_stats.load_aliases", return_value=AliasTable()),
                    patch("wechat_group_stats.points.analyze_points", side_effect=AssertionError("不应重新分析积分")) as analyze,
                    patch("wechat_group_stats.linux_config.load_runtime_environment"),
                    patch("wechat_group_stats.linux_pipeline.require_live_collector", new_callable=AsyncMock) as live,
                    patch("wechat_group_stats.activity_delivery.deliver_activity", new_callable=AsyncMock) as deliver,
                ):
                    main()
                    analyze.assert_not_called()
                    self.assertIn("不重新分析积分", stdout.getvalue())
                    self.assertEqual(live.await_count, int(send))
                    self.assertEqual(deliver.await_count, int(send))
                with closing(load_workbook(output, read_only=True)) as book:
                    self.assertEqual(tuple(book.sheetnames), SHEETS)
        self.assertIn("不重新分析积分", parser().format_help())

    def test_separate_completed_game_day_does_not_require_today_snapshot(self) -> None:
        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-21 00:00:01"),
            game_end_timestamp=stamp("2026-09-21 00:00:00"),
            aliases=AliasTable(), snapshot_directory=self.snapshots,
            daily_workbook_directory=self.daily_workbooks,
        )
        self.assertEqual(report["coverage_warnings"], [])
        self.assertEqual(report["game_end"], stamp("2026-09-21 00:00:00"))
        self.assertEqual(report["game_seven_day_start"], stamp("2026-09-14 00:00:00"))
        self.assertEqual(report["seven_day_start"], stamp("2026-09-15 00:00:00"))


if __name__ == "__main__":
    unittest.main()
