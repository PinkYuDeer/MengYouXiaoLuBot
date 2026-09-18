from __future__ import annotations

import importlib
import json
import queue
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from wechat_group_stats.native_receiver import (
    BoundedEventQueue,
    BuildIdMismatchError,
    FridaReceiverHost,
    FridaAttachError,
    FridaUnavailableError,
    ProcessInfo,
    ProfileError,
    ReceiverProfile,
    ReceiverTarget,
    TTLMessageDeduper,
    TargetDiscoveryError,
    UnixJsonlBroadcaster,
    normalize_event,
    read_elf_build_id,
    select_main_wechat_process,
    validate_target_build_id,
)


BUILD_ID = "0123456789abcdef"


def _profile_mapping(binary: Path, **target_extra: object) -> dict[str, object]:
    target: dict[str, object] = {
        "process_names": ["wechat-test"],
        "module_path": str(binary),
        "build_id": BUILD_ID,
        "test_client": True,
    }
    target.update(target_extra)
    return {
        "schema_version": 1,
        "id": "linux-wechat-test",
        "version": "4.1.13.x-test",
        "target": target,
        "hook": {"rva": "0x4994beb"},
        "layout": {"msg_id": "0x50"},
    }


def _write_elf_with_build_id(path: Path, build_id: bytes = bytes.fromhex(BUILD_ID)) -> None:
    """Make the minimum ELF64/LE image needed by the pure build-id reader."""
    note = struct.pack("<III", 4, len(build_id), 3) + b"GNU\0" + build_id
    note += b"\0" * ((-len(note)) % 4)
    header = b"\x7fELF" + bytes((2, 1, 1)) + b"\0" * 9
    header += struct.pack(
        "<HHIQQQIHHHHHH",
        2, 62, 1, 0, 64, 0, 0, 64, 56, 1, 0, 0, 0,
    )
    program_header = struct.pack(
        "<IIQQQQQQ",
        4, 0, 0x100, 0, 0, len(note), len(note), 4,
    )
    path.write_bytes(header + program_header + b"\0" * (0x100 - len(header) - len(program_header)) + note)


class ProfileAndTargetTests(unittest.TestCase):
    def test_profile_allows_explicit_pid_target_without_test_client_flag(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "wechat-test"
            payload = _profile_mapping(binary)
            payload["target"].pop("test_client")  # type: ignore[index]
            self.assertFalse(ReceiverProfile.from_mapping(payload).test_client)

    def test_profile_resolves_agent_relative_to_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "wechat-test"
            profile_path = root / "profile.json"
            payload = _profile_mapping(binary)
            payload["agent"] = "agent.js"
            profile_path.write_text(json.dumps(payload), encoding="utf-8")
            profile = ReceiverProfile.load(profile_path)
            self.assertEqual(profile.agent_path, root / "agent.js")
            self.assertEqual(profile.agent_config()["hook"]["rva"], "0x4994beb")

    def test_main_process_selection_is_exact_and_can_require_instance_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            binary = (Path(directory) / "wechat-test").resolve()
            profile = ReceiverProfile.from_mapping(
                _profile_mapping(binary, required_cmdline_substring="--user-data-dir=/tmp/wechat-test"),
            )
            selected = select_main_wechat_process(profile, [
                ProcessInfo(2, 1, "wechat-test", binary, ("--user-data-dir=/tmp/wechat-test",)),
                ProcessInfo(3, 2, "WeChatAppEx", binary, ()),
            ])
            self.assertEqual(selected.pid, 2)
            with self.assertRaises(TargetDiscoveryError):
                select_main_wechat_process(profile, [
                    ProcessInfo(9, 1, "wechat-test", binary, ("--other",)),
                ])
            with self.assertRaisesRegex(TargetDiscoveryError, "exactly one"):
                select_main_wechat_process(profile, [
                    ProcessInfo(2, 1, "wechat-test", binary, ("--user-data-dir=/tmp/wechat-test",)),
                    ProcessInfo(4, 1, "wechat-test", binary, ("--user-data-dir=/tmp/wechat-test",)),
                ])

    def test_pure_elf_build_id_validation_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            binary = (Path(directory) / "wechat-test").resolve()
            _write_elf_with_build_id(binary)
            profile = ReceiverProfile.from_mapping(_profile_mapping(binary))
            target = ReceiverTarget(ProcessInfo(23, 1, "wechat-test", binary))
            self.assertEqual(read_elf_build_id(binary), BUILD_ID)
            self.assertEqual(validate_target_build_id(profile, target).build_id, BUILD_ID)
            incorrect = ReceiverProfile.from_mapping(_profile_mapping(binary, build_id="aabbccddeeff0011"))
            with self.assertRaises(BuildIdMismatchError):
                validate_target_build_id(incorrect, target)


class EventSafetyTests(unittest.TestCase):
    def test_deduper_expires_and_evicts_oldest(self) -> None:
        deduper = TTLMessageDeduper(ttl_seconds=10, max_entries=2)
        self.assertTrue(deduper.add_if_new("a", now=0))
        self.assertFalse(deduper.add_if_new("a", now=1))
        self.assertTrue(deduper.add_if_new("b", now=2))
        self.assertTrue(deduper.add_if_new("c", now=3))
        self.assertTrue(deduper.add_if_new("a", now=4))  # bounded LRU eviction
        self.assertFalse(deduper.add_if_new("a", now=5))
        self.assertTrue(deduper.add_if_new("a", now=20))

    def test_bounded_queue_keeps_newest_without_blocking(self) -> None:
        events = BoundedEventQueue(2)
        events.put_nowait({"id": 1})
        events.put_nowait({"id": 2})
        events.put_nowait({"id": 3})
        self.assertEqual(events.dropped, 1)
        self.assertEqual(events.get(), {"id": 2})
        self.assertEqual(events.get(), {"id": 3})
        with self.assertRaises(queue.Empty):
            events.get(timeout=0)

    def test_event_normalization_preserves_minimum_sqlite_trigger_fields(self) -> None:
        event = normalize_event({"msgId": 123, "msgType": "1", "roomId": "room@chatroom"}, now=lambda: 7)
        self.assertEqual(event, {
            "msgId": "123", "msgType": 1, "roomId": "room@chatroom",
            "senderId": "", "content": "", "timestamp": 7,
            "receivedAt": 7.0, "timestampSource": "message",
        })
        observed = normalize_event({"msgId": "124", "timestampSource": "observed"}, now=lambda: 7.25)
        self.assertEqual(observed["receivedAt"], 7.25)
        self.assertEqual(observed["timestampSource"], "observed")
        with self.assertRaises(ValueError):
            normalize_event({"msgId": ""})

    def test_host_callback_deduplicates_and_never_raises_for_malformed_agent_data(self) -> None:
        class Output:
            def __init__(self) -> None:
                self.events: list[dict[str, object]] = []
                self.ready = threading.Event()

            def publish(self, event: object) -> None:
                self.events.append(dict(event))  # type: ignore[arg-type]
                self.ready.set()

        with tempfile.TemporaryDirectory() as directory:
            profile = ReceiverProfile.from_mapping(_profile_mapping(Path(directory) / "wechat-test"))
            output = Output()
            host = FridaReceiverHost(profile, output=output, clock=lambda: 42)
            host._start_dispatcher()
            try:
                message = {"type": "send", "payload": {"msgId": "m-1", "msgType": 1, "roomId": "room"}}
                host.on_frida_message(message)
                host.on_frida_message(message)
                host.on_frida_message({"type": "send", "payload": {"msgType": 1}})
                self.assertTrue(output.ready.wait(1))
                self.assertEqual(output.events[0]["msgId"], "m-1")
                self.assertEqual(host.duplicates, 1)
                self.assertEqual(host.malformed, 1)
            finally:
                host.stop()

    def test_frida_is_optional_until_attach(self) -> None:
        with mock.patch.object(importlib, "import_module", side_effect=ImportError("not installed")):
            with self.assertRaises(FridaUnavailableError):
                FridaReceiverHost._load_frida()

    def test_initial_agent_error_detaches_and_does_not_report_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent = root / "agent.js"
            agent.write_text("// test", encoding="utf-8")
            profile = ReceiverProfile.from_mapping(_profile_mapping(root / "wechat-test"))
            host = FridaReceiverHost(profile, output=mock.Mock())
            session = mock.Mock()
            script = session.create_script.return_value
            script.load.side_effect = lambda: host.on_frida_message({
                "type": "send", "payload": {"kind": "error", "description": "wrong offset"},
            })
            frida = mock.Mock()
            frida.get_local_device.return_value.attach.return_value = session
            with self.assertRaises(FridaAttachError):
                host.start(ReceiverTarget(ProcessInfo(23, 1, "wechat-test", root / "wechat-test")),
                           agent_path=agent, frida_module=frida)
            session.detach.assert_called_once()
            script.unload.assert_called_once()

    def test_script_creation_failure_still_detaches_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            agent = root / "agent.js"
            agent.write_text("// test", encoding="utf-8")
            host = FridaReceiverHost(ReceiverProfile.from_mapping(_profile_mapping(root / "wechat-test")),
                                     output=mock.Mock())
            frida = mock.Mock()
            session = frida.get_local_device.return_value.attach.return_value
            session.create_script.side_effect = RuntimeError("syntax error")
            with self.assertRaises(FridaAttachError):
                host.start(ReceiverTarget(ProcessInfo(23, 1, "wechat-test", root / "wechat-test")),
                           agent_path=agent, frida_module=frida)
            session.detach.assert_called_once()


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "Unix-domain sockets are unavailable")
class UnixSocketTests(unittest.TestCase):
    def test_stopping_unstarted_broadcaster_does_not_remove_another_socket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "receiver.sock"
            with UnixJsonlBroadcaster(path):
                UnixJsonlBroadcaster(path).stop()
                self.assertTrue(path.exists())

    def test_jsonl_broadcasting_is_framed_and_does_not_replace_active_socket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "receiver.sock"
            broadcaster = UnixJsonlBroadcaster(path)
            broadcaster.start()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                client.connect(str(path))
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    with broadcaster._clients_lock:
                        if broadcaster._clients:
                            break
                    time.sleep(0.01)
                with broadcaster._clients_lock:
                    self.assertTrue(broadcaster._clients)
                broadcaster.publish({"msgId": "m-2", "content": "你好"})
                client.settimeout(1)
                line = client.recv(4096)
                self.assertTrue(line.endswith(b"\n"))
                self.assertEqual(json.loads(line.decode("utf-8"))["content"], "你好")
                with self.assertRaisesRegex(Exception, "active socket"):
                    UnixJsonlBroadcaster(path).start()
            finally:
                client.close()
                broadcaster.stop()
            self.assertFalse(path.exists())
