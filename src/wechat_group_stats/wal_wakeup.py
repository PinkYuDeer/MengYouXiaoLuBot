"""Linux inotify wakeups for SQLite WAL-backed readers.

The notification is deliberately only a hint.  Callers keep a bounded polling
fallback and continue to read SQLite as the source of truth.
"""
from __future__ import annotations

import ctypes
import os
import re
import select
import struct
import sys
import time
from pathlib import Path
from typing import Callable, Iterable


IN_MODIFY = 0x00000002
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
WATCH_MASK = (
    IN_MODIFY | IN_MOVED_TO | IN_CREATE | IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF
)
_EVENT_HEADER = struct.Struct("iIII")
_MESSAGE_DATABASE = re.compile(r"^message_\d+\.db(?:-wal|-shm)?$")


def wechat_message_wal_event(name: str, mask: int) -> bool:
    """Accept durable DB/WAL changes and SHM generation changes.

    Ordinary SHM writes are coordination noise and must not spin the polling
    loop.  Creation, replacement or deletion can change the wal-index inode,
    so those events wake the reader and let its generation check reconnect.
    """
    if mask & IN_Q_OVERFLOW:
        return True
    if not _MESSAGE_DATABASE.fullmatch(name):
        return False
    if name.endswith("-shm"):
        return bool(mask & (IN_CREATE | IN_MOVED_TO | IN_DELETE))
    if name.endswith("-wal"):
        return bool(mask & (IN_MODIFY | IN_CREATE | IN_MOVED_TO | IN_DELETE))
    # The main database changes on checkpoints and is also the fallback for a
    # future WeChat build that stops using WAL journal mode.
    return bool(mask & (IN_MODIFY | IN_CREATE | IN_MOVED_TO))


def sqlite_database_wal_event(database_name: str) -> Callable[[str, int], bool]:
    """Build a matcher for one controlled SQLite database and its WAL."""
    expected = {database_name, f"{database_name}-wal"}

    def matches(name: str, mask: int) -> bool:
        if mask & IN_Q_OVERFLOW:
            return True
        if name not in expected:
            return False
        if name.endswith("-wal"):
            return bool(mask & (IN_MODIFY | IN_CREATE | IN_MOVED_TO | IN_DELETE))
        return bool(mask & (IN_MODIFY | IN_CREATE | IN_MOVED_TO))

    return matches


class InotifyDirectoryWakeup:
    """Wait for selected child-file changes in one or more directories.

    Unsupported platforms, missing directories and runtime inotify failures
    degrade to the caller's timeout instead of stopping message collection.
    """

    def __init__(self, matcher: Callable[[str, int], bool]) -> None:
        self.matcher = matcher
        self._fd = -1
        self._libc: ctypes.CDLL | None = None
        self._watch_by_path: dict[Path, int] = {}
        self._path_by_watch: dict[int, Path] = {}
        self.last_error = ""
        if not sys.platform.startswith("linux"):
            return
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            init = libc.inotify_init1
            init.argtypes = [ctypes.c_int]
            init.restype = ctypes.c_int
            descriptor = init(os.O_NONBLOCK | os.O_CLOEXEC)
            if descriptor < 0:
                raise OSError(ctypes.get_errno(), "inotify_init1")
            self._libc = libc
            self._fd = descriptor
        except (AttributeError, OSError) as error:
            self.last_error = f"{type(error).__name__}: {error}"
            self.close()

    @property
    def available(self) -> bool:
        return self._fd >= 0

    @property
    def watch_count(self) -> int:
        return len(self._watch_by_path)

    def update_directories(self, directories: Iterable[str | Path]) -> None:
        desired = {
            Path(directory).resolve()
            for directory in directories
            if Path(directory).is_dir()
        }
        for path in set(self._watch_by_path) - desired:
            self._remove_watch(path)
        if not self.available or self._libc is None:
            return
        add_watch = self._libc.inotify_add_watch
        add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        add_watch.restype = ctypes.c_int
        for path in sorted(desired - set(self._watch_by_path), key=str):
            watch = add_watch(self._fd, os.fsencode(path), WATCH_MASK)
            if watch < 0:
                error = OSError(ctypes.get_errno(), f"inotify_add_watch({path})")
                self.last_error = f"{type(error).__name__}: {error}"
                continue
            self._watch_by_path[path] = watch
            self._path_by_watch[watch] = path

    def wait(self, timeout: float) -> bool:
        duration = max(0.0, float(timeout))
        if not self.available or not self._watch_by_path:
            time.sleep(duration)
            return False
        deadline = time.monotonic() + duration
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                readable, _, _ = select.select([self._fd], [], [], remaining)
                if not readable:
                    return False
                payload = os.read(self._fd, 65536)
            except (BlockingIOError, InterruptedError):
                if time.monotonic() >= deadline:
                    return False
                continue
            except OSError as error:
                self.last_error = f"{type(error).__name__}: {error}"
                self.close()
                if remaining:
                    time.sleep(remaining)
                return False
            if self._parse_payload(payload):
                return True
            # Directory watches also receive SQLite reader-side -shm events.
            # Those are not durable message changes.  Keep waiting within the
            # original timeout instead of returning immediately and turning
            # harmless reader noise into a zero-delay polling loop.
            if time.monotonic() >= deadline:
                return False

    def drain(self) -> bool:
        """Consume events already queued without waiting.

        Callers use this after their short debounce window so a burst of WAL
        writes produces one mirror synchronization rather than a second
        immediate no-op wakeup.
        """
        if not self.available:
            return False
        matched = False
        while True:
            try:
                readable, _, _ = select.select([self._fd], [], [], 0)
                if not readable:
                    return matched
                payload = os.read(self._fd, 65536)
            except (BlockingIOError, InterruptedError):
                return matched
            except OSError as error:
                self.last_error = f"{type(error).__name__}: {error}"
                self.close()
                return matched
            matched = self._parse_payload(payload) or matched

    def _parse_payload(self, payload: bytes) -> bool:
        offset = 0
        matched = False
        while offset + _EVENT_HEADER.size <= len(payload):
            watch, mask, _cookie, name_length = _EVENT_HEADER.unpack_from(payload, offset)
            offset += _EVENT_HEADER.size
            raw_name = payload[offset : offset + name_length]
            offset += name_length
            name = os.fsdecode(raw_name.rstrip(b"\0"))
            if mask & IN_IGNORED:
                path = self._path_by_watch.pop(watch, None)
                if path is not None:
                    self._watch_by_path.pop(path, None)
            if self.matcher(name, mask):
                matched = True
        return matched

    def _remove_watch(self, path: Path) -> None:
        watch = self._watch_by_path.pop(path, None)
        if watch is None:
            return
        self._path_by_watch.pop(watch, None)
        if self.available and self._libc is not None:
            remove_watch = self._libc.inotify_rm_watch
            remove_watch.argtypes = [ctypes.c_int, ctypes.c_int]
            remove_watch.restype = ctypes.c_int
            remove_watch(self._fd, watch)

    def close(self) -> None:
        descriptor, self._fd = self._fd, -1
        self._watch_by_path.clear()
        self._path_by_watch.clear()
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass

    def __enter__(self) -> "InotifyDirectoryWakeup":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()
