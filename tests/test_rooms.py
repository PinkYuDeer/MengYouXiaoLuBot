from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wechat_group_stats.rooms import (
    RoomRow,
    derive_short_name,
    load_room_table,
    resolve_room,
    sync_room_table,
    write_room_table,
)


class RoomTableTest(unittest.TestCase):
    def test_zero_and_six_are_distinct_default_scoring_sources(self):
        from wechat_group_stats.online_points import _select_rooms

        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("create table groups (room_username text, display_name text)")
        rows = (
            RoomRow("萌友小酒馆0群-内幕群丨关注值班表", "0", "45374759787@chatroom"),
            RoomRow("炉石萌友小酒馆2群", "2", "49288330907@chatroom"),
            RoomRow("炉石萌友小酒馆4群", "4", "48872334474@chatroom"),
            RoomRow("炉石萌友小酒馆6群|京津冀分群", "6", "45702448107@chatroom"),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rooms.csv"
            write_room_table(path, rows)
            for alias in ["0", "0群", "内幕群"]:
                self.assertEqual(resolve_room(connection, path, alias)[0], rows[0].room_username)
            self.assertEqual(resolve_room(connection, path, "6")[0], rows[3].room_username)
            self.assertEqual([r.short_name for r in _select_rooms(load_room_table(path), [])], ["0", "2", "4", "6"])
        connection.close()

    def test_derive_short_name_reads_group_number(self):
        self.assertEqual(derive_short_name("炉石萌友小酒馆2群|内战专区"), "2")
        self.assertEqual(derive_short_name("炉石萌友小酒馆4群|萌友杯专用群"), "4")
        self.assertEqual(derive_short_name("随便一个群"), "")

    def test_resolve_accepts_shorthand_and_refreshes_display_name(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("create table groups (room_username text, display_name text)")
        connection.execute(
            "insert into groups values (?, ?)",
            ("49288330907@chatroom", "炉石萌友小酒馆2群|内战专区🚗"),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "群组简称表.csv"
            write_room_table(
                path,
                (RoomRow("旧群名", "2", "49288330907@chatroom"),),
            )
            room, rows = resolve_room(connection, path, "2")
            self.assertEqual(room, "49288330907@chatroom")
            self.assertEqual(rows[0].display_name, "炉石萌友小酒馆2群|内战专区🚗")
            self.assertEqual(rows[0].label, "2群")
            reloaded = load_room_table(path)
            self.assertEqual(reloaded[0].display_name, "炉石萌友小酒馆2群|内战专区🚗")
            self.assertEqual(resolve_room(connection, path, "2群")[0], room)

    def test_sync_registers_new_collected_rooms(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("create table groups (room_username text, display_name text)")
        connection.executemany(
            "insert into groups values (?, ?)",
            [
                ("49288330907@chatroom", "炉石萌友小酒馆2群|内战专区"),
                ("48872334474@chatroom", "炉石萌友小酒馆4群|萌友杯专用群"),
            ],
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "群组简称表.csv"
            rows = sync_room_table(connection, path)
            self.assertEqual([row.short_name for row in rows], ["2", "4"])
            self.assertEqual(resolve_room(connection, path, "4")[0], "48872334474@chatroom")
        connection.close()

    def test_sync_does_not_promote_announcement_only_room_to_scoring(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("create table groups (room_username text, display_name text)")
        announcement_room = "43761658135@chatroom"
        connection.executemany(
            "insert into groups values (?, ?)",
            [
                ("49288330907@chatroom", "炉石萌友小酒馆2群|内战专区"),
                (announcement_room, "炉石萌友小酒馆3群|双打"),
            ],
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "群组简称表.csv"
            rows = sync_room_table(
                connection,
                path,
                excluded_room_usernames={announcement_room},
            )
            self.assertEqual([row.short_name for row in rows], ["2"])
            self.assertNotIn(announcement_room, path.read_text(encoding="utf-8-sig"))
        connection.close()

    def test_numeric_shorthand_does_not_substring_match_ten(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("create table groups (room_username text, display_name text)")
        connection.execute(
            "insert into groups values (?, ?)",
            ("ten@chatroom", "炉石萌友小酒馆10群"),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "群组简称表.csv"
            write_room_table(path, (RoomRow("炉石萌友小酒馆10群", "10", "ten@chatroom"),))
            with self.assertRaisesRegex(ValueError, "无法识别群简称 1群"):
                resolve_room(connection, path, "1群")
        connection.close()

    def test_ambiguous_display_name_lists_all_candidates(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("create table groups (room_username text, display_name text)")
        rows = (
            RoomRow("炉石萌友甲", "a", "a@chatroom"),
            RoomRow("炉石萌友乙", "b", "b@chatroom"),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "群组简称表.csv"
            write_room_table(path, rows)
            with self.assertRaisesRegex(ValueError, "匹配多个候选.*炉石萌友甲.*炉石萌友乙"):
                resolve_room(connection, path, "炉石萌友")
        connection.close()

    def test_exact_display_name_wins_before_substring_fallback(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("create table groups (room_username text, display_name text)")
        rows = (
            RoomRow("炉石萌友", "a", "a@chatroom"),
            RoomRow("炉石萌友比赛群", "b", "b@chatroom"),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "群组简称表.csv"
            write_room_table(path, rows)
            self.assertEqual(resolve_room(connection, path, "炉石萌友")[0], "a@chatroom")
        connection.close()

    def test_read_only_room_resolution_can_warn_and_continue_when_csv_is_locked(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("create table groups (room_username text, display_name text)")
        connection.execute(
            "insert into groups values (?, ?)",
            ("room@chatroom", "新群名2群"),
        )
        errors: list[OSError] = []
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "群组简称表.csv"
            write_room_table(path, (RoomRow("旧群名", "2", "room@chatroom"),))
            with patch(
                "wechat_group_stats.rooms.write_room_table",
                side_effect=PermissionError("locked by Excel"),
            ):
                room, rows = resolve_room(
                    connection,
                    path,
                    "2",
                    on_write_error=errors.append,
                )
        self.assertEqual(room, "room@chatroom")
        self.assertEqual(rows[0].display_name, "新群名2群")
        self.assertEqual(len(errors), 1)
        connection.close()
