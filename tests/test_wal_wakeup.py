from __future__ import annotations

import tempfile
import unittest
import struct
from pathlib import Path
from unittest.mock import patch

from wechat_group_stats.linux_bot import native_message_service_class
from wechat_group_stats.wal_wakeup import (
    IN_CREATE,
    IN_DELETE,
    IN_MODIFY,
    IN_MOVED_TO,
    InotifyDirectoryWakeup,
    sqlite_database_wal_event,
    wechat_message_wal_event,
)


class WalEventMatcherTests(unittest.TestCase):
    def test_wechat_matcher_ignores_reader_generated_noise(self) -> None:
        self.assertFalse(wechat_message_wal_event("message_0.db-shm", IN_MODIFY))
        self.assertFalse(wechat_message_wal_event("message_0.db-wal", 0x00000008))
        self.assertFalse(wechat_message_wal_event("message_fts.db-wal", IN_MODIFY))
        self.assertFalse(wechat_message_wal_event("message_resource.db-wal", IN_MODIFY))

    def test_wechat_matcher_accepts_wal_writes_and_rotation(self) -> None:
        self.assertTrue(wechat_message_wal_event("message_0.db-wal", IN_MODIFY))
        self.assertTrue(wechat_message_wal_event("message_12.db-wal", IN_CREATE))
        self.assertTrue(wechat_message_wal_event("message_3.db", IN_MOVED_TO))
        self.assertTrue(wechat_message_wal_event("message_3.db-shm", IN_CREATE))
        self.assertTrue(wechat_message_wal_event("message_3.db-shm", IN_MOVED_TO))
        self.assertTrue(wechat_message_wal_event("message_3.db-shm", IN_DELETE))

    def test_collector_matcher_is_exact(self) -> None:
        matches = sqlite_database_wal_event("group_stats.db")
        self.assertTrue(matches("group_stats.db-wal", IN_MODIFY))
        self.assertTrue(matches("group_stats.db", IN_MODIFY))
        self.assertFalse(matches("other.db-wal", IN_MODIFY))
        self.assertFalse(matches("group_stats.db-shm", IN_MODIFY))

    def test_no_watch_degrades_to_timeout(self) -> None:
        wakeup = InotifyDirectoryWakeup(wechat_message_wal_event)
        try:
            wakeup.update_directories([Path("definitely-does-not-exist")])
            with patch("wechat_group_stats.wal_wakeup.time.sleep") as sleep:
                self.assertFalse(wakeup.wait(0.25))
            sleep.assert_called_once_with(0.25)
        finally:
            wakeup.close()

    def test_unmatched_shm_event_keeps_waiting_until_original_deadline(self) -> None:
        wakeup = InotifyDirectoryWakeup.__new__(InotifyDirectoryWakeup)
        wakeup.matcher = wechat_message_wal_event
        wakeup._fd = 7
        wakeup._libc = None
        watched = Path("/tmp/messages")
        wakeup._watch_by_path = {watched: 1}
        wakeup._path_by_watch = {1: watched}
        wakeup.last_error = ""
        name = b"message_0.db-shm\0"
        payload = struct.pack("iIII", 1, IN_MODIFY, 0, len(name)) + name

        with (
            patch("wechat_group_stats.wal_wakeup.time.monotonic",
                  side_effect=[0.0, 0.0, 0.1, 0.1]),
            patch("wechat_group_stats.wal_wakeup.select.select",
                  side_effect=[([7], [], []), ([], [], [])]) as select_call,
            patch("wechat_group_stats.wal_wakeup.os.read", return_value=payload),
        ):
            self.assertFalse(wakeup.wait(1.0))

        self.assertEqual(select_call.call_count, 2)
        self.assertAlmostEqual(select_call.call_args_list[1].args[3], 0.9)

    def test_drain_coalesces_every_event_already_queued(self) -> None:
        wakeup = InotifyDirectoryWakeup.__new__(InotifyDirectoryWakeup)
        wakeup.matcher = wechat_message_wal_event
        wakeup._fd = 7
        wakeup._libc = None
        watched = Path("/tmp/messages")
        wakeup._watch_by_path = {watched: 1}
        wakeup._path_by_watch = {1: watched}
        wakeup.last_error = ""

        def event(name: bytes) -> bytes:
            value = name + b"\0"
            return struct.pack("iIII", 1, IN_MODIFY, 0, len(value)) + value

        with (
            patch(
                "wechat_group_stats.wal_wakeup.select.select",
                side_effect=[([7], [], []), ([7], [], []), ([], [], [])],
            ) as select_call,
            patch(
                "wechat_group_stats.wal_wakeup.os.read",
                side_effect=[event(b"message_0.db-wal"), event(b"message_0.db-wal")],
            ) as read_call,
        ):
            self.assertTrue(wakeup.drain())

        self.assertEqual(select_call.call_count, 3)
        self.assertEqual(read_call.call_count, 2)


class NativeWalMessageServiceTests(unittest.TestCase):
    def test_uses_message_directories_and_exposes_wakeup_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "message_0.db"
            path.touch()

            class Database:
                def _message_tables(self):
                    return [(path, "Msg_room", "room")]

            class Upstream:
                def __init__(self, _queue, db, *, poll_interval):
                    self.db = db
                    self.poll_interval = poll_interval

                def get_status(self):
                    return {"poll_interval": self.poll_interval}

            class Wakeup:
                available = True
                watch_count = 1
                last_error = ""

                def __init__(self, matcher):
                    self.matcher = matcher

                def close(self):
                    pass

            service = native_message_service_class(
                Upstream, wakeup_factory=Wakeup,
            )(None, Database(), poll_interval=2.0)

            self.assertEqual(service._message_directories(), [path.parent])
            self.assertEqual(service.get_status()["mode"], "wal-inotify")
            self.assertEqual(service.get_status()["poll_interval"], 2.0)


if __name__ == "__main__":
    unittest.main()
