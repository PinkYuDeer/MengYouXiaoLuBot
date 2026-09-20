"""Private, WAL-aware snapshots of live SQLite/SQLCipher databases.

The source files are read with ordinary ``open(2)`` calls only.  In
particular, this module never asks SQLite to open a live WeChat database, so
it cannot attach to or initialise WeChat's ``-shm`` file.  A SQLite reader may
open the returned private path; that reader owns an unrelated private
``-shm`` file.

Filesystem notifications are only wake-up hints.  ``PrivateWalMirror.sync``
coalesces them naturally by comparing file generations and publishes data
only through the last checksum-valid WAL commit frame.  Normal commits copy
only new WAL bytes.  A full database copy is reserved for initialisation,
WAL reset/rotation, or replacement of the main database inode.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import struct
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


_WAL_HEADER_SIZE = 32
_WAL_FRAME_HEADER_SIZE = 24
_WAL_MAGIC_NATIVE = 0x377F0682
_WAL_MAGIC_SWAPPED = 0x377F0683


class MirrorUnavailable(RuntimeError):
    """The source did not expose a self-consistent snapshot yet."""


@dataclass(frozen=True)
class FileFingerprint:
    device: int
    inode: int
    size: int
    mtime_ns: int

    @property
    def identity(self) -> tuple[int, int]:
        return self.device, self.inode


@dataclass(frozen=True)
class WalRead:
    fingerprint: FileFingerprint
    header: bytes
    page_size: int
    committed_size: int
    checksum: tuple[int, int]
    payload: bytes
    has_uncommitted_tail: bool


@dataclass
class MirrorEntry:
    source: Path
    mirror: Path
    database_fingerprint: FileFingerprint
    wal_fingerprint: FileFingerprint | None
    wal_header: bytes
    committed_size: int
    checksum: tuple[int, int]
    accepted_signature: tuple[FileFingerprint, FileFingerprint | None]


@dataclass(frozen=True)
class MirrorSyncResult:
    path: Path
    changed: bool
    rebuilt: bool
    bytes_copied: int


def _fingerprint(path: Path) -> FileFingerprint | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return FileFingerprint(
        int(stat.st_dev), int(stat.st_ino), int(stat.st_size), int(stat.st_mtime_ns)
    )


def _checksum_words(
    payload: bytes,
    seed: tuple[int, int],
    byteorder: str,
) -> tuple[int, int]:
    if len(payload) % 8:
        raise ValueError("WAL checksum input is not an even number of words")
    s1, s2 = seed
    words = struct.unpack(f"{byteorder}{len(payload) // 4}I", payload)
    for index in range(0, len(words), 2):
        s1 = (s1 + words[index] + s2) & 0xFFFFFFFF
        s2 = (s2 + words[index + 1] + s1) & 0xFFFFFFFF
    return s1, s2


def _parse_wal_header(header: bytes) -> tuple[int, str, tuple[int, int]]:
    if len(header) != _WAL_HEADER_SIZE:
        raise MirrorUnavailable("WAL header is incomplete")
    magic = int.from_bytes(header[:4], "big")
    if magic == _WAL_MAGIC_NATIVE:
        # WeChat is supported on x86_64 Linux; its native checksum words are
        # little-endian even though WAL header fields are network byte order.
        byteorder = "<"
    elif magic == _WAL_MAGIC_SWAPPED:
        byteorder = ">"
    else:
        raise MirrorUnavailable(f"unsupported WAL magic 0x{magic:08x}")
    page_size = int.from_bytes(header[8:12], "big")
    if page_size == 1:
        page_size = 65536
    if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
        raise MirrorUnavailable(f"invalid WAL page size {page_size}")
    expected = tuple(struct.unpack(">II", header[24:32]))
    actual = _checksum_words(header[:24], (0, 0), byteorder)
    if actual != expected:
        raise MirrorUnavailable("WAL header checksum is incomplete or invalid")
    return page_size, byteorder, expected


def _read_at(descriptor: int, size: int, offset: int) -> bytes:
    """Portable positional read (``os.pread`` is absent on Windows)."""
    pread = getattr(os, "pread", None)
    if pread is not None:
        return pread(descriptor, size, offset)
    os.lseek(descriptor, offset, os.SEEK_SET)
    return os.read(descriptor, size)


def _read_committed_wal(
    path: Path,
    *,
    expected_header: bytes | None = None,
    start_offset: int = _WAL_HEADER_SIZE,
    seed: tuple[int, int] | None = None,
) -> WalRead | None:
    """Read checksum-valid frames through the newest complete commit.

    ``None`` means there is no WAL.  A short/newly-created WAL raises
    ``MirrorUnavailable`` so the caller retains its previous published
    snapshot and retries on the next event.
    """
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0),
        )
    except FileNotFoundError:
        return None
    try:
        before_stat = os.fstat(descriptor)
        before = FileFingerprint(
            int(before_stat.st_dev),
            int(before_stat.st_ino),
            int(before_stat.st_size),
            int(before_stat.st_mtime_ns),
        )
        if before.size == 0:
            return None
        if before.size < _WAL_HEADER_SIZE:
            raise MirrorUnavailable("WAL exists but its header is not complete")
        header = _read_at(descriptor, _WAL_HEADER_SIZE, 0)
        if expected_header is not None and header != expected_header:
            raise MirrorUnavailable("WAL generation changed")
        page_size, byteorder, header_checksum = _parse_wal_header(header)
        if start_offset < _WAL_HEADER_SIZE:
            start_offset = _WAL_HEADER_SIZE
        if (start_offset - _WAL_HEADER_SIZE) % (_WAL_FRAME_HEADER_SIZE + page_size):
            raise MirrorUnavailable("saved WAL offset is not frame-aligned")
        rolling = seed if seed is not None else header_checksum
        offset = start_offset
        frame_size = _WAL_FRAME_HEADER_SIZE + page_size
        chunks: list[bytes] = []
        payload_size = 0
        committed_payload_size = 0
        committed_size = start_offset
        committed_checksum = rolling
        saw_valid_frame = False
        while offset + frame_size <= before.size:
            frame = _read_at(descriptor, frame_size, offset)
            if len(frame) != frame_size:
                break
            if frame[8:16] != header[16:24]:
                break
            calculated = _checksum_words(frame[:8], rolling, byteorder)
            calculated = _checksum_words(frame[_WAL_FRAME_HEADER_SIZE:], calculated, byteorder)
            stored = tuple(struct.unpack(">II", frame[16:24]))
            if calculated != stored:
                break
            saw_valid_frame = True
            rolling = calculated
            chunks.append(frame)
            payload_size += len(frame)
            offset += frame_size
            if int.from_bytes(frame[4:8], "big"):
                committed_size = offset
                committed_payload_size = payload_size
                committed_checksum = rolling

        after_stat = os.fstat(descriptor)
        after_header = _read_at(descriptor, _WAL_HEADER_SIZE, 0)
        if (
            (int(after_stat.st_dev), int(after_stat.st_ino)) != before.identity
            or after_header != header
        ):
            raise MirrorUnavailable("WAL changed generation while it was being copied")
        after = FileFingerprint(
            int(after_stat.st_dev),
            int(after_stat.st_ino),
            int(after_stat.st_size),
            int(after_stat.st_mtime_ns),
        )
        payload = b"".join(chunks)
        payload = payload[:committed_payload_size]
        valid_end = offset if saw_valid_frame else start_offset
        return WalRead(
            fingerprint=after,
            header=header,
            page_size=page_size,
            committed_size=committed_size,
            checksum=committed_checksum,
            payload=payload,
            has_uncommitted_tail=after.size > committed_size or valid_end > committed_size,
        )
    finally:
        os.close(descriptor)


def _copy_file(source: Path, destination: Path) -> int:
    copied = 0
    with source.open("rb", buffering=0) as reader, destination.open("wb", buffering=0) as writer:
        while True:
            chunk = reader.read(1024 * 1024)
            if not chunk:
                break
            writer.write(chunk)
            copied += len(chunk)
        writer.flush()
    return copied


class PrivateWalMirror:
    """Maintain private readable generations for live SQLite databases."""

    def __init__(self, root: str | Path, *, retries: int = 3) -> None:
        self.root = Path(root)
        self.retries = max(1, int(retries))
        self._entries: dict[Path, MirrorEntry] = {}
        self._lock = threading.RLock()
        self.sync_count = 0
        self.rebuild_count = 0
        self.incremental_count = 0
        self.bytes_copied = 0
        self.last_sync_at = 0.0
        self.last_error = ""

    def _target(self, source: Path) -> Path:
        source = source.resolve()
        digest = hashlib.sha256(os.fsencode(source)).hexdigest()[:16]
        return self.root / f"{source.stem}-{digest}" / source.name

    @staticmethod
    def _sidecar(path: Path, suffix: str) -> Path:
        return Path(f"{path}{suffix}")

    @staticmethod
    def _remove_private_sidecars(path: Path) -> None:
        for suffix in ("-shm", "-journal"):
            sidecar = PrivateWalMirror._sidecar(path, suffix)
            try:
                sidecar.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _generation(path: Path) -> tuple[FileFingerprint, bytes] | None:
        fingerprint = _fingerprint(path)
        if fingerprint is None:
            return None
        if fingerprint.size == 0:
            return None
        if fingerprint.size < _WAL_HEADER_SIZE:
            raise MirrorUnavailable("WAL generation header is incomplete")
        with path.open("rb", buffering=0) as handle:
            header = handle.read(_WAL_HEADER_SIZE)
        _parse_wal_header(header)
        return fingerprint, header

    def sync(
        self,
        source: str | Path,
        *,
        before_change: Callable[[], None] | None = None,
    ) -> MirrorSyncResult:
        """Make committed source data available at a private database path."""
        source = Path(source).resolve()
        with self._lock:
            entry = self._entries.get(source)
            try:
                result = self._sync_existing(entry, source, before_change)
            except MirrorUnavailable as error:
                self.last_error = str(error)
                if entry is not None and entry.mirror.is_file():
                    return MirrorSyncResult(entry.mirror, False, False, 0)
                raise
            self.sync_count += 1
            self.last_sync_at = time.time()
            self.last_error = ""
            self.bytes_copied += result.bytes_copied
            return result

    def _sync_existing(
        self,
        entry: MirrorEntry | None,
        source: Path,
        before_change: Callable[[], None] | None,
    ) -> MirrorSyncResult:
        database = _fingerprint(source)
        if database is None:
            raise MirrorUnavailable(f"source database does not exist: {source}")
        wal_path = self._sidecar(source, "-wal")
        wal = _fingerprint(wal_path)
        if entry is None or entry.database_fingerprint.identity != database.identity:
            return self._rebuild(source, before_change)
        if (database, wal) == entry.accepted_signature:
            return MirrorSyncResult(entry.mirror, False, False, 0)

        if wal is None:
            if entry.wal_header:
                return self._rebuild(source, before_change)
            # A rollback-journal/main-file commit has no WAL generation to
            # replay, so a changed main file requires a new private generation.
            if database != entry.database_fingerprint:
                return self._rebuild(source, before_change)
            entry.accepted_signature = (database, None)
            return MirrorSyncResult(entry.mirror, False, False, 0)

        if entry.wal_fingerprint is None:
            return self._rebuild(source, before_change)
        try:
            generation = self._generation(wal_path)
        except MirrorUnavailable:
            raise
        if generation is None:
            return self._rebuild(source, before_change)
        wal_now, header = generation
        if (
            wal_now.identity != entry.wal_fingerprint.identity
            or header != entry.wal_header
            or wal_now.size < entry.committed_size
        ):
            return self._rebuild(source, before_change)

        update = _read_committed_wal(
            wal_path,
            expected_header=entry.wal_header,
            start_offset=entry.committed_size,
            seed=entry.checksum,
        )
        if update is None:
            return self._rebuild(source, before_change)
        if update.committed_size == entry.committed_size:
            # Do not memoize an uncommitted/partially written tail: the bounded
            # event retries must inspect it again even if timestamp granularity
            # is coarse on a particular filesystem.
            if not update.has_uncommitted_tail:
                entry.accepted_signature = (database, update.fingerprint)
                entry.database_fingerprint = database
                entry.wal_fingerprint = update.fingerprint
            return MirrorSyncResult(entry.mirror, False, False, 0)

        if before_change is not None:
            before_change()
        self._remove_private_sidecars(entry.mirror)
        private_wal = self._sidecar(entry.mirror, "-wal")
        if not private_wal.is_file():
            return self._rebuild(source, before_change=None)
        with private_wal.open("r+b", buffering=0) as handle:
            existing_header = handle.read(_WAL_HEADER_SIZE)
            if existing_header != entry.wal_header:
                return self._rebuild(source, before_change=None)
            handle.seek(entry.committed_size)
            handle.write(update.payload)
            handle.truncate(update.committed_size)
            handle.flush()
        entry.database_fingerprint = database
        entry.wal_fingerprint = update.fingerprint
        entry.committed_size = update.committed_size
        entry.checksum = update.checksum
        if not update.has_uncommitted_tail:
            entry.accepted_signature = (database, update.fingerprint)
        self.incremental_count += 1
        return MirrorSyncResult(entry.mirror, True, False, len(update.payload))

    def _rebuild(
        self,
        source: Path,
        before_change: Callable[[], None] | None,
    ) -> MirrorSyncResult:
        target = self._target(source)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        last_error: Exception | None = None
        for _attempt in range(self.retries):
            temporary_fd, temporary_name = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".next", dir=target.parent
            )
            os.close(temporary_fd)
            temporary = Path(temporary_name)
            try:
                before_database = _fingerprint(source)
                if before_database is None:
                    raise MirrorUnavailable("source database disappeared before copy")
                before_generation = self._generation(self._sidecar(source, "-wal"))
                database_bytes = _copy_file(source, temporary)
                after_database = _fingerprint(source)
                if after_database is None or after_database.identity != before_database.identity:
                    raise MirrorUnavailable("source database was replaced while being copied")
                wal_read = _read_committed_wal(self._sidecar(source, "-wal"))
                after_generation = (
                    (wal_read.fingerprint, wal_read.header) if wal_read is not None else None
                )
                if (before_generation is None) != (after_generation is None):
                    raise MirrorUnavailable("WAL appeared or disappeared while database was copied")
                if before_generation is not None and after_generation is not None:
                    if (
                        before_generation[0].identity != after_generation[0].identity
                        or before_generation[1] != after_generation[1]
                    ):
                        raise MirrorUnavailable("WAL changed generation while database was copied")
                elif before_database != after_database:
                    raise MirrorUnavailable("non-WAL database changed while it was copied")

                if before_change is not None:
                    before_change()
                self._remove_private_sidecars(target)
                private_wal = self._sidecar(target, "-wal")
                try:
                    private_wal.unlink()
                except FileNotFoundError:
                    pass
                os.replace(temporary, target)
                wal_bytes = 0
                wal_fingerprint: FileFingerprint | None = None
                wal_header = b""
                committed_size = 0
                checksum = (0, 0)
                if wal_read is not None:
                    wal_payload = wal_read.header + wal_read.payload
                    with private_wal.open("wb", buffering=0) as handle:
                        handle.write(wal_payload)
                        handle.flush()
                    os.chmod(private_wal, 0o600)
                    wal_bytes = len(wal_payload)
                    wal_fingerprint = wal_read.fingerprint
                    wal_header = wal_read.header
                    committed_size = wal_read.committed_size
                    checksum = wal_read.checksum
                else:
                    # A zero-byte WAL after TRUNCATE is a stable no-WAL
                    # generation. Remember its stat signature so safety polls
                    # do not rebuild the same main database repeatedly.
                    empty_wal = _fingerprint(self._sidecar(source, "-wal"))
                    if empty_wal is not None and empty_wal.size == 0:
                        wal_fingerprint = empty_wal
                entry = MirrorEntry(
                    source=source,
                    mirror=target,
                    database_fingerprint=after_database,
                    wal_fingerprint=wal_fingerprint,
                    wal_header=wal_header,
                    committed_size=committed_size,
                    checksum=checksum,
                    accepted_signature=(after_database, wal_fingerprint),
                )
                # A trailing uncommitted transaction must be inspected again;
                # do not let an unchanged stat signature suppress that retry.
                if wal_read is not None and wal_read.has_uncommitted_tail:
                    entry.accepted_signature = (after_database, None)
                self._entries[source] = entry
                self.rebuild_count += 1
                return MirrorSyncResult(target, True, True, database_bytes + wal_bytes)
            except (OSError, MirrorUnavailable) as error:
                last_error = error
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass
                time.sleep(0.01)
        raise MirrorUnavailable(
            f"could not build a consistent private mirror for {source.name}: {last_error}"
        )

    def get_status(self) -> dict[str, int | float | str]:
        with self._lock:
            return {
                "private_mirror_count": len(self._entries),
                "private_mirror_sync_count": self.sync_count,
                "private_mirror_rebuild_count": self.rebuild_count,
                "private_mirror_incremental_count": self.incremental_count,
                "private_mirror_bytes_copied": self.bytes_copied,
                "private_mirror_last_sync_at": self.last_sync_at,
                "private_mirror_last_error": self.last_error,
                "private_mirror_root": str(self.root),
            }
