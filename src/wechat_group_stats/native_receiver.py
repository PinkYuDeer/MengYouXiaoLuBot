"""Low-latency, read-only inbound-message receiver for Linux WeChat.

This module deliberately has no dependency on the collector, publisher, or
systemd services.  It attaches to an explicitly selected WeChat
process, asks a version-specific Frida agent to observe an already-parsed
incoming message, and publishes a small JSONL event stream on a Unix-domain
socket.

The version-specific part lives in a JSON profile and in the Frida agent, not
in this Python host.  Keeping the host generic makes it possible to validate
the target binary and exercise most behaviour on a development machine where
Frida is not installed.

The receiver is intentionally opt-in: importing this module or running any
of the existing points commands never attaches to WeChat.
"""
from __future__ import annotations

import argparse
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import errno
import importlib
import json
import logging
import os
from pathlib import Path
import queue
import re
import signal
import socket
import stat
import struct
import sys
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence


LOGGER = logging.getLogger(__name__)

PROFILE_SCHEMA_VERSION = 1
MAX_EVENT_STRING_LENGTH = 256 * 1024
DEFAULT_QUEUE_SIZE = 2_048
DEFAULT_DEDUP_TTL_SECONDS = 10 * 60
DEFAULT_DEDUP_MAX_ENTRIES = 20_000


class NativeReceiverError(RuntimeError):
    """Base class for a receiver failure that is safe to show to an operator."""


class ProfileError(NativeReceiverError):
    """A version profile is malformed or unsuitable for this receiver."""


class TargetDiscoveryError(NativeReceiverError):
    """There is no single safe main-WeChat process to attach to."""


class BuildIdMismatchError(NativeReceiverError):
    """The selected process does not run the binary approved by its profile."""


class FridaUnavailableError(NativeReceiverError):
    """Frida is only imported when an operator actually starts the receiver."""


class FridaAttachError(NativeReceiverError):
    """The optional Frida runtime could not attach/load the agent."""


def _require_mapping(value: Any, *, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ProfileError(f"{field_name} must be an object")
    return value


def _require_string(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(f"{field_name} must be a non-empty string")
    return value.strip()


def _parse_nonnegative_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool):
        raise ProfileError(f"{field_name} must be a non-negative integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = int(value.strip(), 0)
        except ValueError as error:
            raise ProfileError(f"{field_name} must be a non-negative integer or 0x value") from error
    else:
        raise ProfileError(f"{field_name} must be a non-negative integer")
    if parsed < 0:
        raise ProfileError(f"{field_name} must be non-negative")
    return parsed


def _normalize_build_id(value: Any, *, field_name: str) -> str:
    build_id = _require_string(value, field_name=field_name).lower()
    if build_id.startswith("0x"):
        build_id = build_id[2:]
    if not re.fullmatch(r"[0-9a-f]{8,}", build_id):
        raise ProfileError(f"{field_name} must be a hexadecimal ELF GNU build-id")
    return build_id


@dataclass(frozen=True)
class ReceiverProfile:
    """All version-specific values needed by one Frida receiver profile.

    The host only interprets ``target``.  ``hook`` and ``layout`` are passed
    verbatim to the Frida agent, where the fixed RVA and message-object
    offsets are used.  This is deliberate: no version-specific offset is
    allowed to leak into the host implementation.
    """

    identifier: str
    version: str
    process_names: tuple[str, ...]
    module_path: Path
    expected_build_id: str
    test_client: bool
    required_cmdline_substring: str | None
    hook: Mapping[str, Any]
    layout: Mapping[str, Any]
    agent_path: Path | None = None
    source_path: Path | None = field(default=None, compare=False)

    @classmethod
    def from_mapping(
        cls, mapping: Mapping[str, Any], *, source_path: Path | None = None,
    ) -> "ReceiverProfile":
        schema = mapping.get("schema_version", PROFILE_SCHEMA_VERSION)
        if schema != PROFILE_SCHEMA_VERSION:
            raise ProfileError(
                f"Unsupported receiver profile schema_version {schema!r}; "
                f"expected {PROFILE_SCHEMA_VERSION}"
            )

        target = _require_mapping(mapping.get("target"), field_name="target")
        raw_names = target.get("process_names", ("wechat",))
        if not isinstance(raw_names, Sequence) or isinstance(raw_names, (str, bytes)):
            raise ProfileError("target.process_names must be a non-empty array of process names")
        names = tuple(_require_string(name, field_name="target.process_names item") for name in raw_names)
        if not names:
            raise ProfileError("target.process_names must not be empty")

        module_value = _require_string(target.get("module_path"), field_name="target.module_path")
        module_path = Path(module_value)
        if not module_path.is_absolute():
            raise ProfileError("target.module_path must be an absolute path")
        raw_marker = target.get("required_cmdline_substring")
        required_cmdline_substring: str | None
        if raw_marker is None or raw_marker == "":
            required_cmdline_substring = None
        else:
            required_cmdline_substring = _require_string(
                raw_marker, field_name="target.required_cmdline_substring",
            )

        hook = _require_mapping(mapping.get("hook"), field_name="hook")
        if "rva" not in hook:
            raise ProfileError("hook.rva is required")
        _parse_nonnegative_int(hook["rva"], field_name="hook.rva")
        layout = _require_mapping(mapping.get("layout", {}), field_name="layout")

        agent_path: Path | None = None
        raw_agent = mapping.get("agent")
        if raw_agent is not None:
            agent_value = _require_string(raw_agent, field_name="agent")
            candidate = Path(agent_value)
            if not candidate.is_absolute() and source_path is not None:
                candidate = source_path.parent / candidate
            agent_path = candidate

        return cls(
            identifier=_require_string(mapping.get("id"), field_name="id"),
            version=_require_string(mapping.get("version"), field_name="version"),
            process_names=names,
            module_path=module_path,
            expected_build_id=_normalize_build_id(
                target.get("build_id"), field_name="target.build_id",
            ),
            test_client=target.get("test_client") is True,
            required_cmdline_substring=required_cmdline_substring,
            hook=dict(hook),
            layout=dict(layout),
            agent_path=agent_path,
            source_path=source_path,
        )

    @classmethod
    def load(cls, path: str | Path) -> "ReceiverProfile":
        source_path = Path(path).expanduser().resolve()
        try:
            raw = json.loads(source_path.read_text(encoding="utf-8"))
        except OSError as error:
            raise ProfileError(f"Unable to read receiver profile {source_path}: {error}") from error
        except json.JSONDecodeError as error:
            raise ProfileError(f"Invalid JSON receiver profile {source_path}: {error}") from error
        return cls.from_mapping(_require_mapping(raw, field_name="profile"), source_path=source_path)

    def agent_config(self) -> dict[str, Any]:
        """Return a JSON-serializable, version-specific Frida agent config."""
        return {
            "profileId": self.identifier,
            "version": self.version,
            "modulePath": str(self.module_path),
            "expectedBuildId": self.expected_build_id,
            "testClient": self.test_client,
            "hook": dict(self.hook),
            "layout": dict(self.layout),
        }


@dataclass(frozen=True)
class ProcessInfo:
    """A small immutable view of a candidate Linux process."""

    pid: int
    ppid: int
    name: str
    executable: Path
    cmdline: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReceiverTarget:
    """A process selected for a profile, before (and after) build-id validation."""

    process: ProcessInfo
    build_id: str | None = None

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def executable(self) -> Path:
        return self.process.executable


def _read_proc_status_value(path: Path, key: str) -> str | None:
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            prefix = f"{key}:"
            if line.startswith(prefix):
                return line[len(prefix):].strip()
    except OSError:
        return None
    return None


def iter_linux_processes(proc_root: str | Path = "/proc") -> Iterable[ProcessInfo]:
    """Yield readable process metadata without ever raising for a racing PID."""
    root = Path(proc_root)
    try:
        entries = tuple(root.iterdir())
    except OSError as error:
        raise TargetDiscoveryError(f"Cannot enumerate {root}: {error}") from error

    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            pid = int(entry.name)
            name = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
            raw_ppid = _read_proc_status_value(entry / "status", "PPid")
            ppid = int(raw_ppid) if raw_ppid and raw_ppid.isdigit() else 0
            executable = (entry / "exe").resolve(strict=True)
            raw_cmdline = (entry / "cmdline").read_bytes().split(b"\0")
            cmdline = tuple(
                item.decode("utf-8", errors="replace") for item in raw_cmdline if item
            )
        except (OSError, ValueError):
            # Processes can disappear, and sandboxed processes can hide one of
            # these files.  Neither is an error for the discovery pass.
            continue
        yield ProcessInfo(pid, ppid, name, executable, cmdline)


def _canonical_path(path: Path) -> Path:
    try:
        return path.resolve(strict=True)
    except OSError:
        return path.resolve()


def select_main_wechat_process(
    profile: ReceiverProfile, processes: Iterable[ProcessInfo],
) -> ReceiverTarget:
    """Select exactly one main process that matches the profile.

    A WMPF renderer may also contain ``WeChatAppEx`` in its command line.  We
    intentionally select only the executable stated by the profile (normally
    ``/opt/wechat/wechat``), rather than guessing among WMPF child processes.
    Requiring one candidate makes attaching to the production client by
    accident substantially harder.
    """
    expected_executable = _canonical_path(profile.module_path)
    name_set = set(profile.process_names)
    candidates = [
        item for item in processes
        if (
            item.name in name_set
            and _canonical_path(item.executable) == expected_executable
            and (
                profile.required_cmdline_substring is None
                or profile.required_cmdline_substring in "\0".join(item.cmdline)
            )
        )
    ]
    if not candidates:
        raise TargetDiscoveryError(
            "No matching main WeChat process found for "
            f"{expected_executable} (names: {', '.join(profile.process_names)})"
        )
    if len(candidates) != 1:
        pids = ", ".join(str(item.pid) for item in sorted(candidates, key=lambda item: item.pid))
        raise TargetDiscoveryError(
            f"Refusing to attach: expected exactly one main WeChat process, found {len(candidates)} ({pids})"
        )
    return ReceiverTarget(candidates[0])


def discover_main_wechat_process(
    profile: ReceiverProfile, *, proc_root: str | Path = "/proc",
) -> ReceiverTarget:
    """Discover the main client process in one isolated Linux test client."""
    return select_main_wechat_process(profile, iter_linux_processes(proc_root))


def _read_exact(stream: Any, length: int) -> bytes:
    value = stream.read(length)
    if len(value) != length:
        raise BuildIdMismatchError("Truncated ELF while reading GNU build-id")
    return value


def _gnu_build_id_from_note_data(data: bytes, byte_order: str) -> str | None:
    offset = 0
    while offset + 12 <= len(data):
        namesz, descsz, note_type = struct.unpack_from(f"{byte_order}III", data, offset)
        offset += 12
        name_end = offset + namesz
        padded_name_end = (name_end + 3) & ~3
        desc_end = padded_name_end + descsz
        padded_desc_end = (desc_end + 3) & ~3
        if padded_desc_end > len(data):
            return None
        name = data[offset:name_end]
        descriptor = data[padded_name_end:desc_end]
        if name.rstrip(b"\0") == b"GNU" and note_type == 3 and descriptor:
            return descriptor.hex()
        offset = padded_desc_end
    return None


def read_elf_build_id(path: str | Path) -> str:
    """Read a GNU build-id from an ELF program-note segment without ``readelf``.

    Using a small parser rather than shelling out keeps the receiver portable
    to minimal CentOS installations and avoids trusting text command output.
    """
    source = Path(path)
    try:
        with source.open("rb") as stream:
            identity = _read_exact(stream, 16)
            if identity[:4] != b"\x7fELF":
                raise BuildIdMismatchError(f"{source} is not an ELF executable")
            elf_class = identity[4]
            endian = identity[5]
            if elf_class not in (1, 2) or endian not in (1, 2):
                raise BuildIdMismatchError(f"Unsupported ELF format in {source}")
            byte_order = "<" if endian == 1 else ">"
            header_format = "HHIQQQIHHHHHH" if elf_class == 2 else "HHIIIIIHHHHHH"
            header = struct.unpack(
                f"{byte_order}{header_format}", _read_exact(stream, struct.calcsize(header_format)),
            )
            # ELF32 and ELF64 store these positions at the same index in the
            # header layout: program-header offset, entry size, entry count.
            program_offset = header[4]
            program_entry_size = header[8]
            program_count = header[9]
            if not program_offset or not program_entry_size or not program_count:
                raise BuildIdMismatchError(f"No program headers found in {source}")

            program_format = "IIQQQQQQ" if elf_class == 2 else "IIIIIIII"
            minimum_program_size = struct.calcsize(f"{byte_order}{program_format}")
            if program_entry_size < minimum_program_size:
                raise BuildIdMismatchError(f"Invalid program-header entry size in {source}")
            for index in range(program_count):
                stream.seek(program_offset + index * program_entry_size)
                program = struct.unpack(
                    f"{byte_order}{program_format}", _read_exact(stream, minimum_program_size),
                )
                # PT_NOTE is 4.  File offset/filesz differ by ELF word size.
                if program[0] != 4:
                    continue
                note_offset, note_size = (program[2], program[5]) if elf_class == 2 else (program[1], program[4])
                if note_size <= 0:
                    continue
                # A malformed file should not make this process allocate an
                # arbitrary amount of memory merely to inspect a build-id.
                if note_size > 16 * 1024 * 1024:
                    raise BuildIdMismatchError(f"Unreasonably large ELF note segment in {source}")
                stream.seek(note_offset)
                build_id = _gnu_build_id_from_note_data(_read_exact(stream, note_size), byte_order)
                if build_id:
                    return build_id
    except OSError as error:
        raise BuildIdMismatchError(f"Unable to inspect ELF build-id for {source}: {error}") from error
    raise BuildIdMismatchError(f"No GNU build-id found in {source}")


def validate_target_build_id(
    profile: ReceiverProfile, target: ReceiverTarget,
    *, build_id_reader: Callable[[str | Path], str] = read_elf_build_id,
) -> ReceiverTarget:
    """Fail closed unless a process runs precisely the profiled ELF build."""
    actual = _normalize_build_id(build_id_reader(target.executable), field_name="ELF build-id")
    if actual != profile.expected_build_id:
        raise BuildIdMismatchError(
            "Receiver profile build-id mismatch for "
            f"PID {target.pid}: expected {profile.expected_build_id}, got {actual}. "
            "Do not attach; create a profile for this exact WeChat build."
        )
    return ReceiverTarget(target.process, actual)


class TTLMessageDeduper:
    """Thread-safe bounded TTL/LRU deduplication keyed by a stable message ID."""

    def __init__(self, *, ttl_seconds: float = DEFAULT_DEDUP_TTL_SECONDS,
                 max_entries: int = DEFAULT_DEDUP_MAX_ENTRIES) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_entries <= 0:
            raise ValueError("max_entries must be positive")
        self._ttl_seconds = float(ttl_seconds)
        self._max_entries = int(max_entries)
        self._entries: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def _expire_locked(self, now: float) -> None:
        while self._entries:
            message_id, expires_at = next(iter(self._entries.items()))
            if expires_at > now:
                break
            self._entries.popitem(last=False)

    def add_if_new(self, message_id: str, *, now: float | None = None) -> bool:
        """Return ``True`` only for the first observation within the TTL."""
        if not isinstance(message_id, str) or not message_id:
            raise ValueError("message_id must be a non-empty string")
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            self._expire_locked(current)
            if message_id in self._entries:
                return False
            self._entries[message_id] = current + self._ttl_seconds
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            return True

    def __len__(self) -> int:
        with self._lock:
            self._expire_locked(time.monotonic())
            return len(self._entries)


class BoundedEventQueue:
    """A non-blocking producer queue that keeps the newest receiver events."""

    def __init__(self, maxsize: int = DEFAULT_QUEUE_SIZE) -> None:
        if maxsize <= 0:
            raise ValueError("maxsize must be positive")
        self._maxsize = int(maxsize)
        self._events: deque[dict[str, Any]] = deque()
        self._condition = threading.Condition()
        self.dropped = 0

    @property
    def maxsize(self) -> int:
        return self._maxsize

    def put_nowait(self, event: Mapping[str, Any]) -> None:
        """Never block the Frida callback; discard the oldest event when full."""
        with self._condition:
            if len(self._events) >= self._maxsize:
                self._events.popleft()
                self.dropped += 1
            self._events.append(dict(event))
            self._condition.notify()

    def get(self, timeout: float | None = None) -> dict[str, Any]:
        with self._condition:
            if not self._events:
                if not self._condition.wait(timeout):
                    raise queue.Empty
            if not self._events:
                raise queue.Empty
            return self._events.popleft()

    def __len__(self) -> int:
        with self._condition:
            return len(self._events)


class EventOutput(Protocol):
    def publish(self, event: Mapping[str, Any]) -> None:
        """Receive a normalized JSON-safe event without blocking Frida callbacks."""


def _safe_string(value: Any, *, field_name: str, allow_empty: bool = True) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        value = str(value)
    if not value and not allow_empty:
        raise ValueError(f"{field_name} must be non-empty")
    if len(value) > MAX_EVENT_STRING_LENGTH:
        value = value[:MAX_EVENT_STRING_LENGTH]
    return value


def _safe_msg_type(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("msgType must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise ValueError("msgType must be an integer") from error


def _safe_timestamp(value: Any, *, now: Callable[[], float]) -> int:
    if value is None or value == "":
        return int(now())
    if isinstance(value, bool):
        raise ValueError("timestamp must be numeric")
    try:
        timestamp = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError("timestamp must be numeric") from error
    if not timestamp >= 0 or timestamp == float("inf"):
        raise ValueError("timestamp must be a finite non-negative number")
    return int(timestamp)


def normalize_event(payload: Mapping[str, Any], *, now: Callable[[], float] = time.time) -> dict[str, Any]:
    """Normalize an untrusted agent payload into the public JSONL schema.

    The agent is allowed to omit hard-to-parse ``content`` while a new WeChat
    layout is being brought up.  A stable ``msgId`` remains mandatory because
    it is what lets downstream code re-read the full record from SQLite.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("receiver payload must be an object")
    return {
        "msgId": _safe_string(payload.get("msgId"), field_name="msgId", allow_empty=False),
        "msgType": _safe_msg_type(payload.get("msgType")),
        "roomId": _safe_string(payload.get("roomId"), field_name="roomId"),
        "senderId": _safe_string(payload.get("senderId"), field_name="senderId"),
        "content": _safe_string(payload.get("content"), field_name="content"),
        "timestamp": _safe_timestamp(payload.get("timestamp"), now=now),
        "receivedAt": float(now()),
        "timestampSource": _safe_string(payload.get("timestampSource", "message"), field_name="timestampSource"),
    }


class UnixJsonlBroadcaster:
    """Publish normalized event objects to local Unix-domain JSONL clients.

    Slow or broken clients are discarded.  Each ``publish`` call is quick and
    safe to use from the dispatch thread; the Frida callback itself feeds the
    bounded queue instead.
    """

    def __init__(self, path: str | Path, *, client_send_timeout: float = 0.05) -> None:
        if not hasattr(socket, "AF_UNIX"):
            raise NativeReceiverError("Unix-domain sockets are unavailable on this platform")
        self.path = Path(path)
        self._client_send_timeout = float(client_send_timeout)
        self._listener: socket.socket | None = None
        self._clients: set[socket.socket] = set()
        self._clients_lock = threading.Lock()
        self._accept_thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._socket_identity: tuple[int, int] | None = None

    def start(self) -> None:
        if self._listener is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            existing = self.path.lstat()
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if not stat.S_ISSOCK(existing.st_mode):
                raise NativeReceiverError(f"Refusing to replace non-socket path {self.path}")
            # Do not disrupt another (possibly production) listener merely
            # because it chose the same path.  An inactive UDS is a stale
            # inode and can be safely removed before bind.
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(0.1)
                probe.connect(os.fspath(self.path))
            except OSError as error:
                if error.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                    raise NativeReceiverError(
                        f"Refusing to replace an inaccessible socket {self.path}: {error}"
                    ) from error
            else:
                raise NativeReceiverError(f"Refusing to replace active socket {self.path}")
            finally:
                probe.close()
            self.path.unlink()

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(os.fspath(self.path))
            bound = self.path.lstat()
            self._socket_identity = (bound.st_dev, bound.st_ino)
            os.chmod(self.path, 0o600)
            listener.listen(16)
            listener.settimeout(0.2)
        except Exception:
            listener.close()
            self._unlink_owned_socket()
            raise
        self._listener = listener
        self._stopping.clear()
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="wechat-native-receiver-uds", daemon=True,
        )
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        while not self._stopping.is_set():
            listener = self._listener
            if listener is None:
                return
            try:
                client, _ = listener.accept()
                client.settimeout(self._client_send_timeout)
            except TimeoutError:
                continue
            except OSError:
                if not self._stopping.is_set():
                    LOGGER.warning("Native receiver UDS accept failed", exc_info=True)
                return
            with self._clients_lock:
                if len(self._clients) >= 16:
                    client.close()
                else:
                    self._clients.add(client)

    def _drop_client(self, client: socket.socket) -> None:
        with self._clients_lock:
            self._clients.discard(client)
        try:
            client.close()
        except OSError:
            pass

    def publish(self, event: Mapping[str, Any]) -> None:
        try:
            line = json.dumps(dict(event), ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        except (TypeError, ValueError):
            LOGGER.exception("Dropping non-serializable native receiver event")
            return
        with self._clients_lock:
            clients = tuple(self._clients)
        for client in clients:
            try:
                client.sendall(line)
            except (OSError, TimeoutError):
                self._drop_client(client)

    def stop(self) -> None:
        self._stopping.set()
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        thread, self._accept_thread = self._accept_thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)
        with self._clients_lock:
            clients = tuple(self._clients)
            self._clients.clear()
        for client in clients:
            try:
                client.close()
            except OSError:
                pass
        self._unlink_owned_socket()

    def _unlink_owned_socket(self) -> None:
        identity, self._socket_identity = self._socket_identity, None
        if identity is None:
            return
        try:
            existing = self.path.lstat()
            if stat.S_ISSOCK(existing.st_mode) and (existing.st_dev, existing.st_ino) == identity:
                self.path.unlink()
        except FileNotFoundError:
            pass

    def __enter__(self) -> "UnixJsonlBroadcaster":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.stop()


class FridaReceiverHost:
    """Generic host bridge between one Frida script and a UDS event stream."""

    def __init__(
        self,
        profile: ReceiverProfile,
        *,
        output: EventOutput,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        dedup_ttl_seconds: float = DEFAULT_DEDUP_TTL_SECONDS,
        dedup_max_entries: int = DEFAULT_DEDUP_MAX_ENTRIES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.profile = profile
        self.output = output
        self.events = BoundedEventQueue(queue_size)
        self.deduper = TTLMessageDeduper(
            ttl_seconds=dedup_ttl_seconds, max_entries=dedup_max_entries,
        )
        self._clock = clock
        self._stopping = threading.Event()
        self._dispatcher: threading.Thread | None = None
        self._session: Any = None
        self._script: Any = None
        self.received = 0
        self.published = 0
        self.duplicates = 0
        self.malformed = 0
        self.agent_errors = 0
        self.output_errors = 0
        self.ready = threading.Event()
        self.failed = threading.Event()

    @staticmethod
    def _event_payload_from_frida(message: Mapping[str, Any]) -> Mapping[str, Any] | None:
        if message.get("type") != "send":
            return None
        payload = message.get("payload")
        if not isinstance(payload, Mapping):
            return None
        # Both forms are intentionally accepted so the first agent can simply
        # ``send(event)`` and later agents can use ``send({kind:'event', ...})``.
        if isinstance(payload.get("event"), Mapping):
            return payload["event"]
        if payload.get("kind") in (None, "event") or "msgId" in payload:
            return payload
        return None

    def on_frida_message(self, message: Mapping[str, Any], data: Any = None) -> None:
        """Frida callback: never raise back into the injected script/process."""
        try:
            if not isinstance(message, Mapping):
                self.malformed += 1
                return
            if message.get("type") == "error":
                self.agent_errors += 1
                self.failed.set()
                description = _safe_string(message.get("description"), field_name="description")
                LOGGER.warning("Native receiver Frida agent error: %s", description)
                return
            control = message.get("payload")
            if message.get("type") == "send" and isinstance(control, Mapping):
                if control.get("kind") in ("ready", "status", "error"):
                    if control["kind"] == "error":
                        self.agent_errors += 1
                        self.failed.set()
                        LOGGER.warning("Native receiver agent: %s", control)
                    else:
                        if control["kind"] == "ready":
                            self.ready.set()
                        LOGGER.info("Native receiver agent: %s", control)
                    return
            payload = self._event_payload_from_frida(message)
            if payload is None:
                return
            event = normalize_event(payload, now=self._clock)
            self.received += 1
            if not self.deduper.add_if_new(event["msgId"]):
                self.duplicates += 1
                return
            self.events.put_nowait(event)
        except Exception:
            self.malformed += 1
            # A callback exception must not escape into Frida's dispatcher.
            LOGGER.exception("Dropping malformed native receiver event")

    def _dispatch_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                event = self.events.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.output.publish(event)
                self.published += 1
            except Exception:
                self.output_errors += 1
                LOGGER.exception("Native receiver output failed; dropping event")

    def _start_dispatcher(self) -> None:
        if self._dispatcher is not None:
            return
        self._stopping.clear()
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop, name="wechat-native-receiver-dispatch", daemon=True,
        )
        self._dispatcher.start()

    def _load_agent_source(self, agent_path: str | Path | None) -> str:
        selected = Path(agent_path) if agent_path is not None else self.profile.agent_path
        if selected is None:
            raise FridaAttachError("No Frida agent supplied; use --agent or profile.agent")
        try:
            source = selected.read_text(encoding="utf-8")
        except OSError as error:
            raise FridaAttachError(f"Unable to read Frida agent {selected}: {error}") from error
        # The profile is injected as data, never string-concatenated into the
        # agent's executable code.
        return f"globalThis.__WECHAT_RECEIVER_PROFILE__ = {json.dumps(self.profile.agent_config(), ensure_ascii=False)};\n{source}"

    @staticmethod
    def _load_frida() -> Any:
        try:
            return importlib.import_module("frida")
        except ImportError as error:
            raise FridaUnavailableError(
                "Frida is not installed. Install it in the receiver environment "
                "(for example: uv pip install frida)."
            ) from error

    def start(
        self, target: ReceiverTarget, *, agent_path: str | Path | None = None,
        frida_module: Any | None = None,
    ) -> None:
        """Attach after caller has already selected and build-id-validated a target."""
        if self._session is not None:
            return
        frida = frida_module if frida_module is not None else self._load_frida()
        source = self._load_agent_source(agent_path)
        try:
            device = frida.get_local_device()
            session = device.attach(target.pid)
            self._session = session
            session.on("detached", lambda *_: self.failed.set())
            script = session.create_script(source)
            script.on("message", self.on_frida_message)
            # Retain both handles before ``load``: a partially loaded script
            # still needs best-effort cleanup if Frida reports an exception.
            self._session = session
            self._script = script
            self._start_dispatcher()
            script.load()
            deadline = time.monotonic() + 5
            while not self.ready.is_set() and not self.failed.is_set() and time.monotonic() < deadline:
                self.ready.wait(0.05)
            if self.failed.is_set() or not self.ready.is_set():
                raise FridaAttachError("Agent did not confirm a successfully installed hook")
        except Exception as error:
            self.stop()
            raise FridaAttachError(f"Unable to attach receiver to PID {target.pid}: {error}") from error

    def stop(self) -> None:
        self._stopping.set()
        script, self._script = self._script, None
        if script is not None:
            try:
                script.unload()
            except Exception:
                LOGGER.debug("Unable to unload native receiver Frida script", exc_info=True)
        session, self._session = self._session, None
        if session is not None:
            try:
                session.detach()
            except Exception:
                LOGGER.debug("Unable to detach native receiver Frida session", exc_info=True)
        dispatcher, self._dispatcher = self._dispatcher, None
        if dispatcher is not None and dispatcher is not threading.current_thread():
            dispatcher.join(timeout=1)

    def status(self) -> dict[str, int]:
        return {
            "received": self.received,
            "published": self.published,
            "duplicates": self.duplicates,
            "malformed": self.malformed,
            "agentErrors": self.agent_errors,
            "outputErrors": self.output_errors,
            "queueDepth": len(self.events),
            "queueDropped": self.events.dropped,
        }


class _FanoutOutput:
    """Small composition helper for UDS plus optional stdout JSONL output."""

    def __init__(self, outputs: Sequence[EventOutput]) -> None:
        self._outputs = tuple(outputs)

    def publish(self, event: Mapping[str, Any]) -> None:
        for output in self._outputs:
            output.publish(event)


class StdoutJsonlOutput:
    """Operator-friendly optional mirror; errors never stop the UDS receiver."""

    def publish(self, event: Mapping[str, Any]) -> None:
        try:
            print(json.dumps(dict(event), ensure_ascii=False, separators=(",", ":")), flush=True)
        except (BrokenPipeError, OSError):
            # A caller may pipe a local test command into ``head``.  The hook
            # must continue serving UDS consumers in that case.
            LOGGER.debug("Native receiver stdout consumer closed", exc_info=True)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only Frida receiver for an explicitly selected Linux WeChat client")
    parser.add_argument("--profile", required=True, type=Path, help="Version-specific receiver JSON profile")
    parser.add_argument("--agent", type=Path, help="Frida JS agent; overrides profile.agent")
    parser.add_argument("--socket", type=Path, default=Path("/tmp/wechat-native-receiver.sock"),
                        help="Unix-domain socket for JSONL events")
    parser.add_argument("--pid", type=int, help="Explicit WeChat PID; required for attach, build-id validated")
    parser.add_argument("--check", action="store_true", help="Validate target/profile only; do not import Frida or attach")
    parser.add_argument("--stdout", action="store_true", help="Also mirror event JSONL to stdout")
    parser.add_argument("--queue-size", type=int, default=DEFAULT_QUEUE_SIZE)
    parser.add_argument("--dedup-ttl", type=float, default=DEFAULT_DEDUP_TTL_SECONDS)
    parser.add_argument("--duration", type=float, default=0, help="Stop after this many seconds; 0 runs until interrupted")
    return parser


def _target_for_explicit_pid(profile: ReceiverProfile, pid: int) -> ReceiverTarget:
    process = next((item for item in iter_linux_processes() if item.pid == pid), None)
    if process is None:
        raise TargetDiscoveryError(f"PID {pid} is not readable")
    return select_main_wechat_process(profile, (process,))


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.check and (args.pid is None or args.pid <= 0):
        parser.error("--pid with a positive process ID is required to attach")
    if args.queue_size <= 0 or not 0 < args.dedup_ttl < float("inf"):
        parser.error("--queue-size and --dedup-ttl must be positive and finite")
    if not 0 <= args.duration < float("inf"):
        parser.error("--duration must be finite and non-negative")
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    profile = ReceiverProfile.load(args.profile)
    target = _target_for_explicit_pid(profile, args.pid) if args.pid else discover_main_wechat_process(profile)
    target = validate_target_build_id(profile, target)
    print(
        f"Validated receiver target PID {target.pid}: {target.executable} "
        f"(build-id {target.build_id}, profile {profile.identifier})",
        flush=True, file=sys.stderr,
    )
    if args.check:
        return 0

    broadcaster = UnixJsonlBroadcaster(args.socket)
    broadcaster.start()
    output: EventOutput = broadcaster
    if args.stdout:
        output = _FanoutOutput((broadcaster, StdoutJsonlOutput()))
    host = FridaReceiverHost(
        profile, output=output, queue_size=args.queue_size, dedup_ttl_seconds=args.dedup_ttl,
    )
    terminated = threading.Event()
    previous_sigterm = signal.signal(signal.SIGTERM, lambda *_: terminated.set())
    try:
        host.start(target, agent_path=args.agent)
        print(f"Receiver attached; JSONL UDS: {args.socket}", flush=True, file=sys.stderr)
        deadline = time.monotonic() + args.duration if args.duration else float("inf")
        while not terminated.is_set() and time.monotonic() < deadline:
            if host.failed.is_set():
                return 1
            terminated.wait(min(0.2, max(0, deadline - time.monotonic())))
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        host.stop()
        broadcaster.stop()
        signal.signal(signal.SIGTERM, previous_sigterm)
        LOGGER.info("Receiver stopped: %s", host.status())


if __name__ == "__main__":  # pragma: no cover - CLI convenience.
    raise SystemExit(main())
