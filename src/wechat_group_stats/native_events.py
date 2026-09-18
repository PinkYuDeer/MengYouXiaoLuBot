"""Read the native receiver's Unix-domain JSONL stream.

The Frida receiver (wechat_group_stats.native_receiver) publishes one-line
JSON events to a Unix-domain socket as soon as WeChat has parsed an incoming
message.  This module is the consumer side: it connects, validates each line,
and yields events, reconnecting quietly when the receiver restarts.

Typical use on the collection host::

    uv run wechat-native-events watch --socket /tmp/wechat-native-receiver.sock
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Callable

DEFAULT_SOCKET_PATH = "/tmp/wechat-native-receiver.sock"
REQUIRED_FIELDS = ("msgId", "msgType", "roomId", "senderId", "content", "timestamp")
MAX_LINE_BYTES = 1 << 20


class NativeEventError(RuntimeError):
    """Raised when the native event stream cannot be used."""


def parse_event(line: str) -> dict[str, Any]:
    """Parse one JSONL event, rejecting malformed payloads."""
    try:
        payload = json.loads(line)
    except json.JSONDecodeError as error:
        raise NativeEventError(f"invalid JSON event: {error}") from error
    if not isinstance(payload, Mapping):
        raise NativeEventError("event must be a JSON object")
    for field in REQUIRED_FIELDS:
        if field not in payload:
            raise NativeEventError(f"event is missing {field!r}")
    if not isinstance(payload["msgId"], str) or not payload["msgId"]:
        raise NativeEventError("msgId must be a non-empty string")
    return dict(payload)


def event_key(event: Mapping[str, Any]) -> tuple[str, ...]:
    """Identity used for duplicate detection when no server id is available."""
    return (
        str(event.get("msgId") or ""),
        str(event.get("roomId") or ""),
        str(event.get("senderId") or ""),
        str(event.get("timestamp") or ""),
        str(event.get("content") or ""),
    )


class NativeEventStream:
    """Blocking iterator over receiver events with reconnect support.

    Reconnection keeps the iteration alive when the receiver process is
    restarted (for example while a WeChat version profile is being updated).
    Socket problems are reported through the on_error callback so a
    long-running service can log them without dying.
    """

    def __init__(self, path: str | Path = DEFAULT_SOCKET_PATH, *,
                 reconnect: bool = True, reconnect_delay: float = 0.5,
                 max_reconnect_delay: float = 5.0,
                 on_error: Callable[[str], None] | None = None) -> None:
        if not hasattr(socket, "AF_UNIX"):
            raise NativeEventError("Unix-domain sockets are unavailable on this platform")
        self.path = str(path)
        self.reconnect = reconnect
        self.reconnect_delay = reconnect_delay
        self.max_reconnect_delay = max_reconnect_delay
        self.on_error = on_error
        self._socket: socket.socket | None = None
        self._buffer = b""

    # -- connection handling -------------------------------------------------
    def connect(self, timeout: float | None = None) -> None:
        self.close()
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if timeout is not None:
            connection.settimeout(timeout)
        try:
            connection.connect(self.path)
        except OSError as error:
            connection.close()
            raise NativeEventError(
                f"cannot connect to receiver at {self.path}: {error}") from error
        self._socket = connection
        self._buffer = b""

    def close(self) -> None:
        if self._socket is not None:
            try:
                self._socket.close()
            finally:
                self._socket = None

    @property
    def connected(self) -> bool:
        return self._socket is not None

    # -- iteration -----------------------------------------------------------
    def _report(self, message: str) -> None:
        if self.on_error is not None:
            self.on_error(message)

    def _next_line(self, timeout: float | None) -> str | None:
        connection = self._socket
        if connection is None:
            raise NativeEventError("not connected")
        if timeout is not None:
            connection.settimeout(timeout)
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                line = self._buffer[:newline]
                self._buffer = self._buffer[newline + 1:]
                return line.decode("utf-8", errors="replace")
            try:
                chunk = connection.recv(65536)
            except TimeoutError:
                return None
            except OSError as error:
                raise NativeEventError(f"receiver connection lost: {error}") from error
            if not chunk:
                raise NativeEventError("receiver closed the connection")
            self._buffer += chunk
            if len(self._buffer) > MAX_LINE_BYTES:
                self._buffer = b""
                raise NativeEventError("oversized event line; buffer discarded")

    def listen(self, *, limit: int | None = None, seconds: float | None = None,
               rooms: tuple[str, ...] = (),
               deduplicate: bool = False) -> Iterator[dict[str, Any]]:
        """Yield events until a limit is reached or the deadline passes."""
        deadline = None if seconds is None else time.time() + seconds
        produced = 0
        seen: set[tuple[str, ...]] = set()
        delay = self.reconnect_delay
        while True:
            if deadline is not None and time.time() >= deadline:
                return
            if limit is not None and produced >= limit:
                return
            timeout = None if deadline is None else max(0.05, min(1.0, deadline - time.time()))
            try:
                if not self.connected:
                    self.connect()
                    delay = self.reconnect_delay
                line = self._next_line(timeout)
            except NativeEventError as error:
                self.close()
                if not self.reconnect:
                    raise
                self._report(str(error))
                time.sleep(min(delay, self.max_reconnect_delay))
                delay = min(delay * 2, self.max_reconnect_delay)
                continue
            if line is None or not line.strip():
                continue
            try:
                event = parse_event(line)
            except NativeEventError as error:
                self._report(str(error))
                continue
            if rooms and str(event.get("roomId") or "") not in rooms:
                continue
            if deduplicate:
                key = event_key(event)
                if key in seen:
                    continue
                seen.add(key)
            produced += 1
            yield event


def format_event(event: Mapping[str, Any], *, style: str = "line") -> str:
    """Render one event for the CLI."""
    if style == "json":
        return json.dumps(event, ensure_ascii=False)
    stamp = time.strftime("%H:%M:%S", time.localtime(float(event.get("receivedAt") or time.time())))
    return "[{}] {} {} type={} {}".format(
        stamp, event.get("roomId") or "?", event.get("senderId") or "?",
        event.get("msgType"), str(event.get("content") or "").replace("\n", " ")[:120])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read the WeChat native event stream")
    parser.add_argument("command", choices=("watch", "check"), nargs="?", default="watch")
    parser.add_argument("--socket", default=DEFAULT_SOCKET_PATH, help="receiver socket path")
    parser.add_argument("--limit", type=int, default=None, help="stop after N events")
    parser.add_argument("--seconds", type=float, default=None, help="stop after N seconds")
    parser.add_argument("--room", action="append", default=[], help="only show this room id")
    parser.add_argument("--json", action="store_true", help="print raw JSON lines")
    parser.add_argument("--deduplicate", action="store_true", help="drop repeated events")
    parser.add_argument("--quiet", action="store_true", help="suppress status messages")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except AttributeError:  # pragma: no cover - streams without reconfigure
        pass
    args = build_parser().parse_args(argv)

    def report(message: str) -> None:
        if not args.quiet:
            print(f"receiver: {message}", file=sys.stderr)

    stream = NativeEventStream(args.socket, reconnect=args.command == "watch",
                               on_error=report)
    if args.command == "check":
        try:
            stream.connect(timeout=2.0)
        except NativeEventError as error:
            print(f"unavailable: {error}", file=sys.stderr)
            return 1
        stream.close()
        print(f"receiver reachable at {args.socket}")
        return 0
    count = 0
    try:
        for event in stream.listen(limit=args.limit, seconds=args.seconds,
                                   rooms=tuple(args.room), deduplicate=args.deduplicate):
            print(format_event(event, style="json" if args.json else "line"), flush=True)
            count += 1
    except KeyboardInterrupt:
        return 130
    except NativeEventError as error:
        print(f"native event stream failed: {error}", file=sys.stderr)
        return 2
    finally:
        stream.close()
    if args.seconds is not None:
        report(f"received {count} event(s)")
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
