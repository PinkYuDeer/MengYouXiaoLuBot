from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

from wechat_group_stats.member_changes import (
    build_member_change_report,
    member_change_input_fingerprint,
    write_workbook,
)
from wechat_group_stats.rooms import RoomRow, write_room_table
from wechat_group_stats_plugin.store import CollectorStore, GroupSnapshot, MemberSnapshot


TIMEZONE = ZoneInfo("Asia/Shanghai")
ROOM = "room@chatroom"


def stamp(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=TIMEZONE).timestamp())


class MemberChangeReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = Path(self.temp.name) / "stats.db"
        self.store = CollectorStore(self.database)
        self.room = RoomRow("测试0群", "0", ROOM)
        alice = MemberSnapshot(ROOM, "wxid_alice", "Alice#1234", "Alice", "", "", "", 0)
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试0群", "owner", 500, stamp("2026-09-04 10:00:00")),
            [alice],
        )
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试0群", "owner", 500, stamp("2026-09-05 16:45:00")),
            [],
        )
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试0群", "owner", 500, stamp("2026-09-05 16:50:00")),
            [],
        )

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_report_uses_confirmed_departure_and_beijing_times(self):
        report = build_member_change_report(self.store.connection, [self.room])

        self.assertEqual(len(report["departures"]), 1)
        departure = report["departures"][0]
        self.assertEqual(departure["群昵称"], "Alice#1234")
        self.assertEqual(departure["首次缺失"], stamp("2026-09-05 16:45:00"))
        self.assertEqual(departure["确认时间"], stamp("2026-09-05 16:50:00"))
        self.assertEqual(report["summary"][0]["退群"], 1)

    def test_workbook_contains_only_requested_sheets_and_local_wall_clock(self):
        report = build_member_change_report(self.store.connection, [self.room])
        output = Path(self.temp.name) / "members.xlsx"
        write_workbook(report, output)

        workbook = load_workbook(output, read_only=True, data_only=False)
        try:
            self.assertEqual(workbook.sheetnames, ["按日汇总", "退群名单"])
            self.assertEqual(workbook["退群名单"]["I5"].value, datetime(2026, 9, 5, 16, 45))
            self.assertEqual(workbook["退群名单"]["J5"].value, datetime(2026, 9, 5, 16, 50))
            self.assertEqual(workbook["退群名单"]["K5"].value, datetime(2026, 9, 5, 16, 50))
        finally:
            workbook.close()

    def test_legacy_database_without_event_table_remains_exportable(self):
        legacy = sqlite3.connect(":memory:")
        legacy.row_factory = sqlite3.Row
        legacy.executescript(
            """
            create table groups (
                room_username text primary key, display_name text,
                owner_username text, room_capacity integer,
                member_count integer, synced_at integer
            );
            create table group_members (
                room_username text, member_username text, room_nickname text,
                global_nickname text, active integer, first_seen_at integer,
                last_seen_at integer
            );
            """
        )
        legacy.execute(
            "insert into groups values (?, ?, '', 500, 0, ?)",
            (ROOM, "测试0群", stamp("2026-09-05 16:50:00")),
        )
        legacy.execute(
            "insert into group_members values (?, ?, ?, ?, 0, ?, ?)",
            (
                ROOM,
                "wxid_old",
                "Old#1234",
                "Old",
                stamp("2026-09-01 12:00:00"),
                stamp("2026-09-04 12:00:00"),
            ),
        )
        legacy.execute(
            "insert into group_members values (?, ?, ?, ?, 1, ?, ?)",
            (
                ROOM,
                "wxid_new",
                "New#5678",
                "New",
                stamp("2026-09-02 12:00:00"),
                stamp("2026-09-05 16:00:00"),
            ),
        )

        report = build_member_change_report(legacy, [self.room])

        self.assertEqual(len(report["departures"]), 1)
        self.assertEqual(report["departures"][0]["记录来源"], "历史成员快照")
        self.assertEqual(report["summary"][0]["退群"], 1)
        joined = next(row for row in report["summary"] if row["日期"].isoformat() == "2026-09-02")
        self.assertEqual(joined["进群"], 1)
        legacy.close()

    def test_fingerprint_tracks_displayed_sync_time_but_ignores_active_liveness(self):
        first = member_change_input_fingerprint(self.store.connection, [self.room])
        self.store.connection.execute(
            "update groups set synced_at=? where room_username=?",
            (stamp("2026-09-06 12:00:00"), ROOM),
        )
        after_sync = member_change_input_fingerprint(self.store.connection, [self.room])
        self.assertNotEqual(first, after_sync)
        # An active member's last_seen_at is collector liveness only; it never
        # appears in the change/departure sheets.
        self.store.connection.execute(
            "insert into group_members (room_username, member_username, room_nickname, global_nickname, "
            "active, first_seen_at, last_seen_at) values (?, ?, ?, ?, 1, ?, ?)",
            (ROOM, "wxid_live", "Live#1234", "Live", stamp("2026-09-04 10:00:00"), stamp("2026-09-06 12:00:00")),
        )
        second = member_change_input_fingerprint(self.store.connection, [self.room])
        # Adding a member is report state, so it must invalidate; compare the
        # liveness update separately from its membership insertion.
        self.assertNotEqual(after_sync, second)
        third = member_change_input_fingerprint(self.store.connection, [self.room])
        self.store.connection.execute(
            "update group_members set last_seen_at=? where room_username=? and member_username=?",
            (stamp("2026-09-06 13:00:00"), ROOM, "wxid_live"),
        )
        self.assertEqual(third, member_change_input_fingerprint(self.store.connection, [self.room]))
        self.store.connection.execute(
            "update group_members set room_nickname=? where room_username=? and member_username=?",
            ("Live-renamed#1234", ROOM, "wxid_live"),
        )
        self.assertNotEqual(third, member_change_input_fingerprint(self.store.connection, [self.room]))

    def test_linux_export_rebuilds_when_displayed_sync_time_changes(self):
        from wechat_group_stats import linux_pipeline

        room_table = Path(self.temp.name) / "rooms.csv"
        write_room_table(room_table, (self.room,))
        output = Path(self.temp.name) / "成员变动.xlsx"
        runs = []

        def fake_run(command, **kwargs):
            runs.append(command)
            output.write_bytes(b"member workbook")

        with patch.object(linux_pipeline.subprocess, "run", side_effect=fake_run):
            linux_pipeline.export_member_changes_workbook(
                rooms=["0"], output=output, database=self.database, room_table=room_table,
            )
            self.store.connection.execute(
                "update groups set synced_at=? where room_username=?",
                (stamp("2026-09-06 12:00:00"), ROOM),
            )
            self.store.connection.commit()
            linux_pipeline.export_member_changes_workbook(
                rooms=["0"], output=output, database=self.database, room_table=room_table,
            )
            self.store.connection.execute(
                "update group_members set room_nickname=? where room_username=? and member_username=?",
                ("Alice-renamed#1234", ROOM, "wxid_alice"),
            )
            self.store.connection.commit()
            linux_pipeline.export_member_changes_workbook(
                rooms=["0"], output=output, database=self.database, room_table=room_table,
            )

        self.assertEqual(len(runs), 3)


if __name__ == "__main__":
    unittest.main()
