"""Output sinks for normalized, already-serialized event lines.

Every sink exposes a ``publish(line: str) -> None`` method that accepts a
single JSON line (with or without a trailing newline) and a ``stop()`` method
that releases resources.  Sinks are safe to call from multiple threads.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import signal
import socket
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "JsonlSink",
    "UnixSocketSink",
    "WebSocketSink",
    "all_sinks",
    "close_all",
]

_LOG = logging.getLogger("receiver.sinks")

#: WebSocket protocol magic GUID (RFC 6455 section 1.3).
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

#: Largest frame payload we are willing to buffer from a client (1 MiB).
_WS_MAX_FRAME = 1 << 20

#: Frame opcodes we care about.
_OP_CONT = 0x0
_OP_TEXT = 0x1
_OP_BINARY = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA


def _single_line(line: Any) -> bytes:
    """Render ``line`` as one newline-terminated UTF-8 payload."""
    text = "" if line is None else str(line)
    return (text.rstrip("\r\n") + "\n").encode("utf-8")


def _ignore_sigpipe() -> None:
    """Best-effort ``SIGPIPE`` ignore so a dead peer can not kill us."""
    handler = getattr(signal, "SIGPIPE", None)
    if handler is None:  # pragma: no cover - Windows
        return
    try:
        signal.signal(handler, signal.SIG_IGN)
    except (ValueError, OSError, RuntimeError):  # not main thread / unsupported
        pass


def _makedirs_private(path: str) -> None:
    """Create ``path`` (and parents) with 0700, without widening an existing dir."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    except OSError:
        os.makedirs(path, exist_ok=True)
    try:
        # makedirs() only applies the mode to newly created leaf directories;
        # narrow the final component explicitly so a loose umask cannot leak
        # message content to other local users.
        os.chmod(path, 0o700)
    except OSError:  # pragma: no cover - exotic filesystems
        pass


class JsonlSink:
    """Append one compact JSON line per event to a file, flushing each write."""

    def __init__(self, path: str, encoding: str = "utf-8") -> None:
        """Open ``path`` in append mode, creating parent directories.

        Events carry message text, account ids and room ids, so the file is
        created 0600 inside a 0700 directory and any pre-existing wider mode is
        narrowed: a reader of the host must not be able to harvest chat data
        simply because of a permissive umask.
        """
        self.path = os.path.abspath(str(path))
        self.encoding = encoding
        parent = os.path.dirname(self.path)
        if parent:
            _makedirs_private(parent)
        self._lock = threading.Lock()
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.chmod(self.path, 0o600)
        except OSError:  # pragma: no cover - exotic filesystems
            pass
        self._fh = os.fdopen(fd, "a", encoding=encoding)
        self._closed = False

    def publish(self, line: Any) -> None:
        """Append ``line`` as a single flushed JSON line."""
        payload = _single_line(line).decode("utf-8", "replace")
        with self._lock:
            if self._closed:
                return
            self._fh.write(payload)
            self._fh.flush()

    def close(self) -> None:
        """Flush and close the underlying file (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._fh.flush()
            finally:
                self._fh.close()

    #: Alias so every sink shares the same lifecycle verb.
    stop = close

    def __enter__(self) -> "JsonlSink":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


class _UdsClient:
    """One connected Unix-socket consumer."""

    def __init__(self, conn: socket.socket) -> None:
        self.conn = conn
        self.lock = threading.Lock()
        self.alive = True

    def send(self, data: bytes) -> bool:
        """Send ``data``; mark the client dead on any socket error."""
        with self.lock:
            if not self.alive:
                return False
            try:
                self.conn.sendall(data)
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.alive = False
                return False

    def close(self) -> None:
        """Close the socket (idempotent)."""
        with self.lock:
            self.alive = False
            try:
                self.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.conn.close()
            except OSError:
                pass


class UnixSocketSink:
    """Newline-delimited JSON over a Unix domain stream socket.

    The sink owns a small server: one accept thread plus one reader thread per
    client.  Reader threads only drain (and discard) inbound bytes so that a
    client disconnect is noticed promptly.
    """

    def __init__(self, path: str, backlog: int = 16, accept_timeout: float = 0.2) -> None:
        """Remember the socket path; call :meth:`start` to bind it."""
        self.path = os.path.abspath(str(path))
        self.backlog = int(backlog)
        self.accept_timeout = float(accept_timeout)
        self._server: Optional[socket.socket] = None
        self._clients: List[_UdsClient] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._accept_thread: Optional[threading.Thread] = None
        self._reader_threads: List[threading.Thread] = []

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> "UnixSocketSink":
        """Bind the socket (removing a stale file) and start accepting."""
        if self._accept_thread is not None and self._accept_thread.is_alive():
            return self
        _ignore_sigpipe()
        self._stop_event.clear()
        parent = os.path.dirname(self.path)
        if parent:
            _makedirs_private(parent)
        if os.path.exists(self.path):
            try:
                os.unlink(self.path)
            except OSError:
                _LOG.warning("could not remove stale socket %s", self.path)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(self.path)
        try:
            # The stream carries plaintext message content; keep it owner-only
            # instead of relying on the umask.
            os.chmod(self.path, 0o600)
        except OSError:  # pragma: no cover - exotic filesystems
            pass
        server.listen(self.backlog)
        server.settimeout(self.accept_timeout)
        self._server = server
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="uds-sink-accept", daemon=True
        )
        self._accept_thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        """Close all clients, stop the server and unlink the socket file."""
        self._stop_event.set()
        server, self._server = self._server, None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        with self._lock:
            clients, self._clients = self._clients, []
        for client in clients:
            client.close()
        thread = self._accept_thread
        self._accept_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        for reader in list(self._reader_threads):
            if reader.is_alive():
                reader.join(timeout)
        self._reader_threads = []
        try:
            if os.path.exists(self.path):
                os.unlink(self.path)
        except OSError:
            pass

    def __enter__(self) -> "UnixSocketSink":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()

    # -- server internals --------------------------------------------------
    def _accept_loop(self) -> None:
        server = self._server
        if server is None:
            return
        while not self._stop_event.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client = _UdsClient(conn)
            with self._lock:
                self._clients.append(client)
            reader = threading.Thread(
                target=self._read_loop, args=(client,), name="uds-sink-client", daemon=True
            )
            self._reader_threads.append(reader)
            reader.start()

    def _read_loop(self, client: _UdsClient) -> None:
        try:
            while not self._stop_event.is_set() and client.alive:
                try:
                    chunk = client.conn.recv(4096)
                except (socket.timeout, OSError):
                    break
                if not chunk:
                    break
        finally:
            self._drop(client)

    def _drop(self, client: _UdsClient) -> None:
        with self._lock:
            if client in self._clients:
                self._clients.remove(client)
        client.close()

    # -- publisher API -----------------------------------------------------
    @property
    def client_count(self) -> int:
        """Number of currently connected consumers."""
        with self._lock:
            return len(self._clients)

    def wait_for_clients(self, count: int = 1, timeout: float = 5.0) -> bool:
        """Block until at least ``count`` clients are connected.

        :returns: ``True`` if the target was reached before ``timeout``.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.client_count >= count:
                return True
            time.sleep(0.01)
        return self.client_count >= count

    def publish(self, line: Any) -> None:
        """Broadcast one JSON line to every connected client."""
        data = _single_line(line)
        with self._lock:
            clients = list(self._clients)
        dead = [client for client in clients if not client.send(data)]
        if dead:
            with self._lock:
                for client in dead:
                    if client in self._clients:
                        self._clients.remove(client)
            for client in dead:
                client.close()


class _WsClient:
    """One WebSocket peer: buffered frame reader plus serialized writer."""

    def __init__(self, conn: socket.socket, addr: Any = None) -> None:
        self.conn = conn
        self.addr = addr
        self.alive = True
        self._send_lock = threading.Lock()
        self._buf = bytearray()

    def send_frame(self, opcode: int, payload: bytes = b"") -> bool:
        """Write a single unmasked server frame."""
        frame = _build_ws_frame(opcode, payload)
        with self._send_lock:
            if not self.alive:
                return False
            try:
                self.conn.sendall(frame)
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.alive = False
                return False

    def recv_exact(self, count: int) -> Optional[bytes]:
        """Read exactly ``count`` bytes, using the pushback buffer first."""
        while len(self._buf) < count:
            try:
                chunk = self.conn.recv(max(4096, count - len(self._buf)))
            except (socket.timeout, OSError):
                return None
            if not chunk:
                return None
            self._buf.extend(chunk)
        out = bytes(self._buf[:count])
        del self._buf[:count]
        return out

    def push_back(self, data: bytes) -> None:
        """Prepend bytes already read from the socket (post-handshake)."""
        if data:
            self._buf = bytearray(data) + self._buf

    def read_frame(self) -> Optional[Tuple[bool, int, bool, bytes]]:
        """Read one frame as ``(fin, opcode, masked, payload)`` or ``None``."""
        header = self.recv_exact(2)
        if header is None:
            return None
        first, second = header[0], header[1]
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            ext = self.recv_exact(2)
            if ext is None:
                return None
            length = struct.unpack("!H", ext)[0]
        elif length == 127:
            ext = self.recv_exact(8)
            if ext is None:
                return None
            length = struct.unpack("!Q", ext)[0]
        if length > _WS_MAX_FRAME:
            raise ValueError("websocket frame too large: %d" % length)
        if not masked:
            # Client-to-server frames MUST be masked; report it without
            # consuming the payload (the caller drops the peer anyway).
            return fin, opcode, False, b""
        mask = self.recv_exact(4)
        if mask is None:
            return None
        payload = self.recv_exact(length) if length else b""
        if payload is None:
            return None
        if mask:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return fin, opcode, masked, payload

    def close(self) -> None:
        """Close the peer socket (idempotent)."""
        self.alive = False
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.conn.close()
        except OSError:
            pass


def _build_ws_frame(opcode: int, payload: bytes = b"") -> bytes:
    """Build an unmasked server-to-client frame."""
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


def _ws_accept_key(key: str) -> str:
    """Compute ``Sec-WebSocket-Accept`` for a client key."""
    digest = hashlib.sha1((key + _WS_GUID).encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


class WebSocketSink:
    """Minimal RFC 6455 WebSocket server broadcasting JSON text frames.

    Only the pieces needed by this project are implemented: the upgrade
    handshake, server-to-client text broadcast, client close/ping handling and
    graceful rejection of malformed or unmasked client frames.  A misbehaving
    client can never take the process (or the other clients) down.
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 8765) -> None:
        """Configure the listener; call :meth:`start` to bind it."""
        self.host = host
        self.port = int(port)
        self._server: Optional[socket.socket] = None
        self._clients: List[_WsClient] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._accept_thread: Optional[threading.Thread] = None
        self._client_threads: List[threading.Thread] = []

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> "WebSocketSink":
        """Bind and listen; ``port=0`` selects an ephemeral port."""
        if self._accept_thread is not None and self._accept_thread.is_alive():
            return self
        _ignore_sigpipe()
        if self.host not in ("127.0.0.1", "::1", "localhost"):
            _LOG.warning(
                "WebSocketSink binding to %s - event payloads contain plaintext message "
                "content and account ids; keep the default loopback address unless you "
                "have secured the network path",
                self.host,
            )
        self._stop_event.clear()
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((self.host, self.port))
        server.listen(16)
        server.settimeout(0.2)
        self._server = server
        self.port = server.getsockname()[1]
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="ws-sink-accept", daemon=True
        )
        self._accept_thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        """Close the listener and every connected client."""
        self._stop_event.set()
        server, self._server = self._server, None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        with self._lock:
            clients, self._clients = self._clients, []
        for client in clients:
            client.close()
        thread = self._accept_thread
        self._accept_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        for worker in list(self._client_threads):
            if worker.is_alive():
                worker.join(timeout)
        self._client_threads = []

    def __enter__(self) -> "WebSocketSink":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()

    # -- server internals --------------------------------------------------
    def _accept_loop(self) -> None:
        server = self._server
        if server is None:
            return
        while not self._stop_event.is_set():
            try:
                conn, addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            worker = threading.Thread(
                target=self._client_loop,
                args=(conn, addr),
                name="ws-sink-client",
                daemon=True,
            )
            self._client_threads.append(worker)
            worker.start()

    def _client_loop(self, conn: socket.socket, addr: Any) -> None:
        client = _WsClient(conn, addr)
        try:
            leftover = self._handshake(client)
            if leftover is None:
                return
            client.push_back(leftover)
            with self._lock:
                self._clients.append(client)
            self._frame_loop(client)
        except Exception as exc:  # pragma: no cover - defensive
            _LOG.debug("websocket client %s failed: %s", addr, exc)
        finally:
            with self._lock:
                if client in self._clients:
                    self._clients.remove(client)
            client.close()

    def _handshake(self, client: _WsClient) -> Optional[bytes]:
        """Perform the upgrade handshake; return bytes read past the headers."""
        conn = client.conn
        conn.settimeout(10.0)
        buffer = bytearray()
        while b"\r\n\r\n" not in buffer:
            if len(buffer) > 65536:
                return None
            try:
                chunk = conn.recv(4096)
            except (socket.timeout, OSError):
                return None
            if not chunk:
                return None
            buffer.extend(chunk)
        head, _, leftover = bytes(buffer).partition(b"\r\n\r\n")
        headers: Dict[str, str] = {}
        lines = head.decode("utf-8", "replace").split("\r\n")
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        key = headers.get("sec-websocket-key", "")
        if not key:
            try:
                conn.sendall(
                    b"HTTP/1.1 400 Bad Request\r\n"
                    b"Connection: close\r\n"
                    b"Content-Length: 0\r\n\r\n"
                )
            except OSError:
                pass
            return None
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Accept: {0}\r\n\r\n".format(_ws_accept_key(key))
        )
        try:
            conn.sendall(response.encode("ascii"))
        except OSError:
            return None
        conn.settimeout(None)
        return leftover

    def _frame_loop(self, client: _WsClient) -> None:
        message_opcode: Optional[int] = None
        fragments = bytearray()
        while not self._stop_event.is_set() and client.alive:
            try:
                frame = client.read_frame()
            except ValueError as exc:
                _LOG.debug("dropping websocket client %s: %s", client.addr, exc)
                return
            except OSError:
                return
            if frame is None:
                return
            fin, opcode, masked, payload = frame
            if not masked:
                # Servers MUST reject unmasked client frames; do so quietly.
                _LOG.debug("dropping websocket client %s: unmasked frame", client.addr)
                return
            if opcode == _OP_CLOSE:
                client.send_frame(_OP_CLOSE, payload[:2])
                return
            if opcode == _OP_PING:
                client.send_frame(_OP_PONG, payload)
                continue
            if opcode == _OP_PONG:
                continue
            if opcode in (_OP_TEXT, _OP_BINARY):
                fragments = bytearray(payload)
                message_opcode = opcode
            elif opcode == _OP_CONT:
                if message_opcode is None:
                    return
                fragments.extend(payload)
            else:
                return
            if not fin:
                continue
            data = bytes(fragments)
            fragments = bytearray()
            opcode_done, message_opcode = message_opcode, None
            if opcode_done == _OP_TEXT:
                self._handle_text(client, data)

    def _handle_text(self, client: _WsClient, data: bytes) -> None:
        """Answer simple control messages; ignore everything else."""
        text = data.decode("utf-8", "replace").strip()
        if not text:
            return
        try:
            payload = json.loads(text)
        except ValueError:
            return
        if not isinstance(payload, dict):
            return
        command = str(payload.get("cmd", "")).lower()
        if command == "ping":
            client.send_frame(_OP_TEXT, b'{"type":"pong"}')
        elif command == "subscribe":
            client.send_frame(_OP_TEXT, b'{"type":"subscribed","ok":true}')

    # -- publisher API -----------------------------------------------------
    @property
    def client_count(self) -> int:
        """Number of currently connected WebSocket peers."""
        with self._lock:
            return len(self._clients)

    def wait_for_clients(self, count: int = 1, timeout: float = 5.0) -> bool:
        """Block until at least ``count`` clients completed the handshake."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.client_count >= count:
                return True
            time.sleep(0.01)
        return self.client_count >= count

    def publish(self, line: Any) -> None:
        """Broadcast ``line`` as one WebSocket text frame to every client."""
        payload = _single_line(line)
        with self._lock:
            clients = list(self._clients)
        dead = [client for client in clients if not client.send_frame(_OP_TEXT, payload)]
        if dead:
            with self._lock:
                for client in dead:
                    if client in self._clients:
                        self._clients.remove(client)


def all_sinks(
    jsonl_path: Optional[str] = None,
    socket_path: Optional[str] = None,
    ws_port: Optional[int] = None,
    ws_host: str = "127.0.0.1",
    autostart: bool = True,
) -> List[Any]:
    """Build (and optionally start) every requested sink.

    :param jsonl_path: enable a :class:`JsonlSink` writing to this file.
    :param socket_path: enable a :class:`UnixSocketSink` on this path.
    :param ws_port: enable a :class:`WebSocketSink` on this port (0 = ephemeral).
    :param ws_host: bind address for the WebSocket sink.
    :param autostart: call ``start()`` on server-style sinks.
    :returns: a list of sinks, in JSONL, UDS, WebSocket order.
    """
    sinks: List[Any] = []
    if jsonl_path:
        sinks.append(JsonlSink(jsonl_path))
    if socket_path:
        uds = UnixSocketSink(socket_path)
        if autostart:
            uds.start()
        sinks.append(uds)
    if ws_port is not None:
        ws = WebSocketSink(ws_host, ws_port)
        if autostart:
            ws.start()
        sinks.append(ws)
    return sinks


def close_all(sinks: List[Any], timeout: float = 2.0) -> None:
    """Stop/close every sink, swallowing individual failures."""
    for sink in list(sinks or []):
        for name in ("stop", "close"):
            method = getattr(sink, name, None)
            if callable(method):
                try:
                    method()
                except TypeError:
                    try:
                        method(timeout)
                    except Exception:  # pragma: no cover - defensive
                        pass
                except Exception:  # pragma: no cover - defensive
                    pass
                break
