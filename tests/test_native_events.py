"""Tests for the native receiver client (Unix-domain JSONL consumer)."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from wechat_group_stats.native_events import (
    NativeEventError,
    NativeEventStream,
    event_key,
    format_event,
    parse_event,
)

HAS_UNIX_SOCKETS = hasattr(socket, "AF_UNIX")


def make_event(**overrides):
    event = {
        "msgId": "8455310457552188859",
        "msgType": 1,
        "roomId": "49288330907@chatroom",
        "senderId": "wxid_5gq5vlubo4hp22",
        "content": "需要车~",
        "timestamp": 1789093894,
        "receivedAt": 1789093895.25,
        "timestampSource": "message",
    }
    event.update(overrides)
    return event


class ParseEventTest(unittest.TestCase):
    def test_accepts_complete_event(self):
        event = parse_event(json.dumps(make_event()))
        self.assertEqual(event["msgId"], "8455310457552188859")

    def test_rejects_invalid_json(self):
        with self.assertRaises(NativeEventError):
            parse_event("{not json")

    def test_rejects_missing_field(self):
        payload = make_event()
        del payload["roomId"]
        with self.assertRaises(NativeEventError):
            parse_event(json.dumps(payload))

    def test_rejects_empty_msg_id(self):
        with self.assertRaises(NativeEventError):
            parse_event(json.dumps(make_event(msgId="")))

    def test_rejects_non_object(self):
        with self.assertRaises(NativeEventError):
            parse_event("[1, 2, 3]")


class EventKeyTest(unittest.TestCase):
    def test_key_ignores_extra_fields(self):
        self.assertEqual(event_key(make_event()), event_key(make_event(receivedAt=1.0)))

    def test_key_changes_with_content(self):
        self.assertNotEqual(event_key(make_event()), event_key(make_event(content="别的")))


class FormatEventTest(unittest.TestCase):
    def test_json_style_round_trips(self):
        rendered = format_event(make_event(), style="json")
        self.assertEqual(json.loads(rendered)["roomId"], "49288330907@chatroom")

    def test_line_style_contains_identity(self):
        rendered = format_event(make_event())
        self.assertIn("49288330907@chatroom", rendered)
        self.assertIn("需要车~", rendered)


@unittest.skipUnless(HAS_UNIX_SOCKETS, "Unix-domain sockets unavailable")
class StreamTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.socket_path = str(Path(self.directory.name) / "events.sock")
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.socket_path)
        self.server.listen(4)
        self.stop = threading.Event()
        self.payloads: list[bytes] = []

    def tearDown(self):
        self.stop.set()
        try:
            self.server.close()
        finally:
            self.directory.cleanup()

    def _serve_once(self, payloads, keep_open=0.2):
        payloads = list(payloads)

        def run():
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection:
                for payload in payloads:
                    connection.sendall(payload + b"\n")
                    time.sleep(0.01)
                time.sleep(keep_open)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def test_reads_events_and_stops_at_limit(self):
        self._serve_once([json.dumps(make_event()).encode("utf-8"),
                          json.dumps(make_event(msgId="2", content="第二")).encode("utf-8")])
        stream = NativeEventStream(self.socket_path)
        try:
            events = list(stream.listen(limit=2, seconds=5))
        finally:
            stream.close()
        self.assertEqual([event["msgId"] for event in events], ["8455310457552188859", "2"])

    def test_filters_rooms_and_deduplicates(self):
        payloads = [json.dumps(make_event()).encode("utf-8"),
                    json.dumps(make_event()).encode("utf-8"),
                    json.dumps(make_event(roomId="48872334474@chatroom")).encode("utf-8")]
        self._serve_once(payloads)
        stream = NativeEventStream(self.socket_path)
        try:
            events = list(stream.listen(limit=1, seconds=5,
                                        rooms=("49288330907@chatroom",), deduplicate=True))
        finally:
            stream.close()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["roomId"], "49288330907@chatroom")

    def test_reports_bad_line_without_dying(self):
        self._serve_once([b"{broken", json.dumps(make_event()).encode("utf-8")])
        problems: list[str] = []
        stream = NativeEventStream(self.socket_path, on_error=problems.append)
        try:
            events = list(stream.listen(limit=1, seconds=5))
        finally:
            stream.close()
        self.assertEqual(len(events), 1)
        self.assertTrue(problems)

    def test_connect_failure_when_missing(self):
        stream = NativeEventStream(str(Path(self.directory.name) / "missing.sock"))
        with self.assertRaises(NativeEventError):
            stream.connect()


class CliTest(unittest.TestCase):
    @unittest.skipUnless(HAS_UNIX_SOCKETS, "Unix-domain sockets unavailable")
    def test_check_reports_unavailable(self):
        from wechat_group_stats.native_events import main

        code = main(["check", "--socket", "/nonexistent/wechat.sock", "--quiet"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
