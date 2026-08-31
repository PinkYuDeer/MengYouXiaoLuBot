from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from wechat_group_stats.rooms import (
    RoomRow,
    derive_short_name,
    load_room_table,
    resolve_room,
    sync_room_table,
    write_room_table,
)


class RoomTableTest(unittest.TestCase):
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
