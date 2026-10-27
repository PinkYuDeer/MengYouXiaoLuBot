from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

from wechat_group_stats.recall_sync import request_recall_reconcile


class RecallSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.database = Path(self.temp.name) / "stats.db"
        self.requests = Path(self.temp.name) / "recall_reconcile_requests.db"
        with closing(sqlite3.connect(self.requests)) as connection:
            connection.executescript(
                """
                create table recall_reconcile_requests (
                    request_id text primary key,
                    room_username text not null,
                    start_at integer not null,
                    end_at integer not null,
                    requested_at integer not null,
                    status text not null default 'pending',
                    completed_at integer,
                    checked_count integer not null default 0,
                    changed_count integer not null default 0,
                    error text not null default ''
                );
                """
            )
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                """
                create table collector_meta (
                    key text primary key, value text not null, updated_at integer not null
                )
                """
            )
            connection.execute(
                "insert into collector_meta values ('collector_heartbeat_at', ?, ?)",
                (str(int(time.time())), int(time.time())),
            )
            connection.execute(
                "insert into collector_meta values ('collector_database_ready', '1', ?)",
                (int(time.time()),),
            )
            connection.commit()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_waits_for_live_collector_result(self) -> None:
        def complete() -> None:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with closing(sqlite3.connect(self.requests)) as connection:
                    row = connection.execute(
                        "select request_id from recall_reconcile_requests where status='pending'"
                    ).fetchone()
                    if row:
                        connection.execute(
                            """
                            update recall_reconcile_requests set
                                status='completed', completed_at=?, checked_count=7, changed_count=1
                            where request_id=?
                            """,
                            (int(time.time()), row[0]),
                        )
                        connection.commit()
                        return
                time.sleep(0.02)

        worker = threading.Thread(target=complete)
        worker.start()
        result = request_recall_reconcile(
            self.database, "room@chatroom", 100, 200, timeout_seconds=3
        )
        worker.join()

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.checked_count, 7)
        self.assertEqual(result.changed_count, 1)

    def test_skips_stale_collector_without_waiting(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "update collector_meta set value=? where key='collector_heartbeat_at'",
                (str(int(time.time()) - 60),),
            )
            connection.commit()
        started = time.monotonic()
        result = request_recall_reconcile(
            self.database, "room@chatroom", 100, 200, timeout_seconds=3
        )
        self.assertEqual(result.status, "unavailable")
        self.assertLess(time.monotonic() - started, 1)

    def test_collector_database_is_never_written_by_the_host(self) -> None:
        before = self.database.read_bytes()
        request_recall_reconcile(
            self.database, "room@chatroom", 100, 200, timeout_seconds=0.3
        )
        self.assertEqual(self.database.read_bytes(), before)
        with closing(sqlite3.connect(self.requests)) as connection:
            self.assertEqual(
                connection.execute(
                    "select count(*) from recall_reconcile_requests"
                ).fetchone()[0],
                1,
            )

    def test_collector_without_request_queue_is_reported_as_not_upgraded(self) -> None:
        self.requests.unlink()
        result = request_recall_reconcile(
            self.database, "room@chatroom", 100, 200, timeout_seconds=3
        )
        self.assertEqual(result.status, "unavailable")
        self.assertIn("尚未升级", result.detail)
