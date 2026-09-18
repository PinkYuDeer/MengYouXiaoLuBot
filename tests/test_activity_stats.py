from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

from wechat_group_stats.activity_stats import SHEETS, build_activity_report, write_workbook
from wechat_group_stats.points import AliasTable
from wechat_group_stats.rooms import RoomRow


TZ = ZoneInfo("Asia/Shanghai")


def stamp(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=TZ).timestamp())


class ActivityStatsTest(unittest.TestCase):
    def setUp(self) -> None:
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

    def tearDown(self) -> None:
        self.db.close()

    @staticmethod
    def analyzer(*args, **kwargs):
        return {"valid_messages": [{"created_at": stamp("2026-09-12 20:00"), "participants": [
            {"room_nickname": "Alice#1001", "member_username": "alice"},
            {"room_nickname": "Bob#1002", "member_username": "bob"},
        ]}]}

    def test_counts_ranks_thresholds_and_wip(self) -> None:
        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, analyzer=self.analyzer,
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
            aliases=AliasTable(), trust=False, analyzer=self.analyzer,
        )
        self.assertFalse(any(row["群昵称"] == "Charlie#1003" for rows in report["silent"].values() for row in rows))

    def test_workbook_has_exactly_three_sheets(self) -> None:
        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, analyzer=self.analyzer,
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

        report = build_activity_report(
            self.db, [self.room, other], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, analyzer=self.analyzer,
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
            aliases=AliasTable(), trust=True, analyzer=self.analyzer,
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
        def no_games(*args, **kwargs):
            return {"car_count": 1, "valid_messages": []}

        report = build_activity_report(
            self.db, [self.room], end_timestamp=stamp("2026-09-20 23:59"),
            aliases=AliasTable(), trust=True, analyzer=no_games,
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
            aliases=AliasTable(), trust=True, analyzer=self.analyzer,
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


if __name__ == "__main__":
    unittest.main()
