#!/usr/bin/env python3
"""Synthetic WeChat message generator and end-to-end latency verifier.

Modes
-----
``--emit`` (default)
    Connect to a Unix domain socket (or ``--stdout``) and write ``--count``
    realistic raw event JSON lines.
``--latency-probe``
    Emit events, observe the normalized events coming back from the receiver's
    sink and print end-to-end latency percentiles.  Without ``--stdout`` the
    whole receiver pipeline runs in-process; with ``--stdout`` the lines go to
    stdout (for ``python3 -m receiver --stdin``) and an optional
    ``--observe-socket`` is used to read the published events back.
``--verify``
    Run the complete receiver pipeline in-process (``Pipeline`` +
    ``UnixSocketSink``) with 200 mixed events including 30 duplicates and
    assert every invariant.  Exits non-zero on failure.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import socket
import sys
import tempfile
import threading
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from receiver.pipeline import Pipeline  # noqa: E402
from receiver.sinks import UnixSocketSink  # noqa: E402

DEFAULT_SOCKET = "/tmp/wechat-rt-mock.sock"

SENDERS = [
    "wxid_alice",
    "wxid_bob",
    "wxid_carol",
    "wxid_dave",
    "wxid_erin",
    "wxid_frank",
]

ROOMS = [
    "10876543210@chatroom",
    "20987654321@chatroom",
    "33123456789@chatroom",
]

TEXTS = [
    "在吗？",
    "收到，我看一下",
    "server deploy finished, uptime 3d",
    "晚饭吃什么",
    "the build is green again",
    "文件已发送，请查收",
    "let's sync tomorrow at 10",
    "ok",
    "这个方案我同意",
    "ping",
    "发票已开好",
    "meeting moved to 15:30",
]


# ---------------------------------------------------------------------------
# event generation
# ---------------------------------------------------------------------------
def make_event(
    index: int,
    is_group: bool,
    rng: random.Random,
    run_id: str,
    emit_ts_ms: Optional[int] = None,
    source: str = "mock-agent",
) -> Dict[str, Any]:
    """Build one realistic raw event dict (agent-shaped, un-normalized)."""
    now_ms = int(time.time() * 1000)
    sender = rng.choice(SENDERS)
    text = rng.choice(TEXTS)
    event: Dict[str, Any] = {
        "event": "message",
        "msgId": "mock-%s-%06d" % (run_id, index),
        "msgType": 1,
        "roomId": rng.choice(ROOMS) if is_group else "",
        "senderId": sender,
        "content": text,
        "timestamp": now_ms // 1000,
        "timestampSource": "msg_ctime",
        "recvTimeMs": now_ms,
        "source": source,
        "seq": index,
        "_emitTs": int(emit_ts_ms if emit_ts_ms is not None else now_ms),
    }
    if is_group and rng.random() < 0.5:
        # Group messages often arrive with the sender embedded in the body and
        # an empty senderId; the receiver is responsible for splitting it out.
        event["senderId"] = ""
        event["content"] = "%s:\n%s" % (sender, text)
    return event


def generate_events(
    count: int,
    mode: str = "mixed",
    seed: Optional[int] = None,
    run_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Generate ``count`` raw events (``mode``: mixed, group or private)."""
    rng = random.Random(seed)
    run_id = run_id or ("%08x" % random.getrandbits(32))
    events = []
    for index in range(count):
        if mode == "group":
            is_group = True
        elif mode == "private":
            is_group = False
        else:
            is_group = rng.random() < 0.5
        events.append(make_event(index, is_group, rng, run_id))
    return events


# ---------------------------------------------------------------------------
# statistics helpers
# ---------------------------------------------------------------------------
def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolation percentile (pct in 0..100)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return float(ordered[low])
    return float(ordered[low] + (ordered[high] - ordered[low]) * (rank - low))


def latency_report(latencies: Sequence[float]) -> str:
    """Format a one-line latency summary in milliseconds."""
    if not latencies:
        return "latency(ms): n=0 (no samples)"
    return (
        "latency(ms): n={0} min={1:.2f} p50={2:.2f} p90={3:.2f} p99={4:.2f} "
        "max={5:.2f} mean={6:.2f}".format(
            len(latencies),
            min(latencies),
            percentile(latencies, 50),
            percentile(latencies, 90),
            percentile(latencies, 99),
            max(latencies),
            sum(latencies) / float(len(latencies)),
        )
    )


# ---------------------------------------------------------------------------
# socket observer
# ---------------------------------------------------------------------------
class SocketObserver:
    """Connect to a Unix socket sink and record every published JSON line."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.records: List[Tuple[str, float, Optional[Dict[str, Any]]]] = []
        self.lines = 0
        self.bad_json = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def connect(self, timeout: float = 5.0) -> bool:
        """Connect to the sink, retrying until ``timeout`` expires."""
        deadline = time.time() + timeout
        last_error: Optional[Exception] = None
        while time.time() < deadline:
            sock: Optional[socket.socket] = None
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(self.path)
                self._sock = sock
                return True
            except OSError as exc:
                last_error = exc
                if sock is not None:
                    sock.close()
                time.sleep(0.05)
        raise RuntimeError("could not connect to %s: %s" % (self.path, last_error))

    def start(self, timeout: float = 5.0) -> "SocketObserver":
        """Connect and start the background reader thread."""
        self.connect(timeout)
        self._thread = threading.Thread(target=self._read_loop, name="observer", daemon=True)
        self._thread.start()
        return self

    def _read_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        buffer = bytearray()
        while not self._stop.is_set():
            try:
                chunk = sock.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            buffer.extend(chunk)
            while b"\n" in buffer:
                line, _, rest = bytes(buffer).partition(b"\n")
                buffer = bytearray(rest)
                self._record(line)
        if buffer.strip():
            self._record(bytes(buffer))

    def _record(self, line: bytes) -> None:
        text = line.decode("utf-8", "replace").strip()
        if not text:
            return
        parsed: Optional[Dict[str, Any]] = None
        try:
            candidate = json.loads(text)
            if isinstance(candidate, dict):
                parsed = candidate
        except ValueError:
            with self._lock:
                self.bad_json += 1
        msg_id = str(parsed.get("msgId")) if isinstance(parsed, dict) else ""
        with self._lock:
            self.lines += 1
            self.records.append((msg_id, time.time() * 1000.0, parsed))

    @property
    def count(self) -> int:
        """Number of lines observed."""
        with self._lock:
            return len(self.records)

    def snapshot(self) -> List[Tuple[str, float, Optional[Dict[str, Any]]]]:
        """Copy of the recorded ``(msgId, recv_ms, event)`` tuples."""
        with self._lock:
            return list(self.records)

    def msg_id_counts(self) -> Dict[str, int]:
        """Map of ``msgId -> number of times it was observed``."""
        counts: Dict[str, int] = {}
        for msg_id, _ts, _event in self.snapshot():
            counts[msg_id] = counts.get(msg_id, 0) + 1
        return counts

    def wait_for(self, expected: int, timeout: float = 10.0) -> bool:
        """Wait until at least ``expected`` lines have been observed."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.count >= expected:
                return True
            time.sleep(0.01)
        return self.count >= expected

    def latencies_ms(self) -> List[float]:
        """End-to-end latency per observed event, using ``extra._emitTs``."""
        values: List[float] = []
        for _msg_id, recv_ms, event in self.snapshot():
            if not isinstance(event, dict):
                continue
            extra = event.get("extra")
            emit_ts = extra.get("_emitTs") if isinstance(extra, dict) else None
            if isinstance(emit_ts, (int, float)):
                values.append(recv_ms - float(emit_ts))
        return values

    def stop(self) -> None:
        """Stop the reader thread and close the socket."""
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(2.0)


# ---------------------------------------------------------------------------
# emit helpers
# ---------------------------------------------------------------------------
def emit_lines(events: Sequence[Dict[str, Any]], stdout: bool, socket_path: str, rate: float) -> int:
    """Write raw events to stdout or to a Unix domain socket.

    ``_emitTs`` is (re)stamped immediately before each event hits the wire so
    the observer measures real transport latency, not generation time.
    """
    delay = (1.0 / rate) if rate and rate > 0 else 0.0
    if stdout:
        out = sys.stdout
        for event in events:
            event["_emitTs"] = int(time.time() * 1000)
            out.write(json.dumps(event, ensure_ascii=False) + "\n")
            out.flush()
            if delay:
                time.sleep(delay)
        return len(events)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(socket_path)
    except OSError as exc:
        raise RuntimeError("could not connect to %s: %s" % (socket_path, exc)) from exc
    try:
        for event in events:
            event["_emitTs"] = int(time.time() * 1000)
            sock.sendall((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
            if delay:
                time.sleep(delay)
    finally:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()
    return len(events)


def emit_via_pipeline(
    pipeline: Pipeline, events: Sequence[Dict[str, Any]], rate: float
) -> None:
    """Submit events into an in-process pipeline, optionally throttled."""
    delay = (1.0 / rate) if rate and rate > 0 else 0.0
    for event in events:
        event["_emitTs"] = int(time.time() * 1000)
        pipeline.submit(event)
        if delay:
            time.sleep(delay)


# ---------------------------------------------------------------------------
# modes
# ---------------------------------------------------------------------------
def run_emit(args: argparse.Namespace) -> int:
    """Default mode: emit synthetic events, no feedback channel."""
    mode = "group" if args.group else ("private" if args.private else "mixed")
    events = generate_events(args.count, mode, args.seed)
    try:
        written = emit_lines(events, args.stdout, args.socket, args.rate)
    except RuntimeError as exc:
        print("mock_agent: %s" % exc, file=sys.stderr)
        return 1
    where = "stdout" if args.stdout else args.socket
    print("mock_agent: emitted %d events to %s" % (written, where), file=sys.stderr)
    return 0


def run_latency_probe(args: argparse.Namespace) -> int:
    """Emit events and report the end-to-end latency observed downstream."""
    mode = "group" if args.group else ("private" if args.private else "mixed")
    events = generate_events(args.count, mode, args.seed)
    # In --stdout mode stdout is the data channel: keep our own reporting out
    # of it so the downstream receiver only ever sees JSON event lines.
    report = sys.stderr if args.stdout else sys.stdout

    sink: Optional[UnixSocketSink] = None
    observer: Optional[SocketObserver] = None
    tmpdir: Optional[tempfile.TemporaryDirectory] = None
    pipeline: Optional[Pipeline] = None
    socket_path = args.socket
    try:
        if args.stdout:
            if not args.observe_socket:
                print(
                    "mock_agent: --stdout without --observe-socket cannot measure "
                    "end-to-end latency (use --verify or --observe-socket)",
                    file=sys.stderr,
                )
                return emit_or_fail(events, args)
            observer = SocketObserver(args.observe_socket).start(args.timeout)
            time.sleep(0.25)  # let the external receiver accept the connection
            emit_lines(events, True, args.socket, args.rate)
        else:
            tmpdir = tempfile.TemporaryDirectory(prefix="wxrt-probe-")
            socket_path = args.socket or os.path.join(tmpdir.name, "events.sock")
            sink = UnixSocketSink(socket_path)
            sink.start()
            observer = SocketObserver(socket_path).start(args.timeout)
            if not sink.wait_for_clients(1, args.timeout):
                print("mock_agent: no client connected to %s" % socket_path, file=sys.stderr)
                return 1
            pipeline = Pipeline([sink])
            emit_via_pipeline(pipeline, events, args.rate)

        if observer is None:  # pragma: no cover - defensive
            return 1
        observed = observer.count
        observer.wait_for(len(events), args.timeout)
        observed = observer.count
        latencies = observer.latencies_ms()
        print(
            "mock_agent: emitted=%d observed=%d bad_json=%d"
            % (len(events), observed, observer.bad_json),
            file=report,
        )
        print(latency_report(latencies), file=report)
        if pipeline is not None:
            stats = pipeline.stats()
            print(
                "mock_agent: published=%d duplicates=%d errors=%d"
                % (stats["published"], stats["duplicates"], stats["errors"]),
                file=report,
            )
        return 0 if observed > 0 else 1
    except RuntimeError as exc:
        print("mock_agent: %s" % exc, file=sys.stderr)
        return 1
    finally:
        if observer is not None:
            observer.stop()
        if sink is not None:
            sink.stop()
        if tmpdir is not None:
            tmpdir.cleanup()


def emit_or_fail(events: Sequence[Dict[str, Any]], args: argparse.Namespace) -> int:
    """Best-effort emission used when no feedback channel is available."""
    emit_lines(events, True, args.socket, args.rate)
    return 0


def run_verify(args: argparse.Namespace) -> int:
    """Run the whole pipeline in-process against 200 mixed events / 30 dups."""
    total = 200
    dup_count = 30
    unique_count = total - dup_count
    failures: List[str] = []

    events = generate_events(unique_count, "mixed", args.seed, run_id="verify")
    duplicates = [dict(events[i]) for i in random.Random(1234).sample(range(unique_count), dup_count)]

    tmpdir = tempfile.TemporaryDirectory(prefix="wxrt-verify-")
    socket_path = os.path.join(tmpdir.name, "events.sock")
    sink = UnixSocketSink(socket_path)
    observer = SocketObserver(socket_path)
    pipeline = Pipeline([sink])
    try:
        sink.start()
        observer.start(args.timeout)
        if not sink.wait_for_clients(1, args.timeout):
            print("VERIFY FAILED: observer never connected", file=sys.stderr)
            return 1

        emit_via_pipeline(pipeline, events, args.rate)
        emit_via_pipeline(pipeline, duplicates, args.rate)

        observer.wait_for(unique_count, args.timeout)
        stats = pipeline.stats()
        counts = observer.msg_id_counts()
        observed_ids = set(counts)
        expected_ids = {event["msgId"] for event in events}

        if stats["published"] != unique_count:
            failures.append("published=%d expected=%d" % (stats["published"], unique_count))
        if stats["duplicates"] != dup_count:
            failures.append("duplicates=%d expected=%d" % (stats["duplicates"], dup_count))
        if stats["errors"] != 0:
            failures.append("errors=%d expected=0" % stats["errors"])
        if observer.bad_json:
            failures.append("bad_json=%d expected=0" % observer.bad_json)
        if observer.count != unique_count:
            failures.append("observed=%d expected=%d" % (observer.count, unique_count))
        missing = expected_ids - observed_ids
        if missing:
            failures.append("missing %d unique events (e.g. %s)" % (len(missing), sorted(missing)[:3]))
        forwarded_dups = {mid: n for mid, n in counts.items() if n > 1}
        if forwarded_dups:
            failures.append("duplicates forwarded: %d" % len(forwarded_dups))
        unexpected = observed_ids - expected_ids
        if unexpected:
            failures.append("unexpected events: %d" % len(unexpected))

        latencies = observer.latencies_ms()
        if not latencies:
            failures.append("no latency samples")

        print("mock_agent verify: submitted=%d unique=%d duplicates=%d observed=%d"
              % (total, unique_count, dup_count, observer.count))
        print(latency_report(latencies))
        if failures:
            for failure in failures:
                print("VERIFY FAILED: %s" % failure, file=sys.stderr)
            return 1
        print(
            "VERIFY OK: %d unique events received, 0 duplicates forwarded, "
            "%d lines parsed" % (len(observed_ids), observer.lines)
        )
        return 0
    finally:
        observer.stop()
        sink.stop()
        tmpdir.cleanup()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    """Build the mock agent argument parser."""
    parser = argparse.ArgumentParser(
        prog="mock_agent.py",
        description="Emit synthetic WeChat events and verify the receiver pipeline.",
    )
    parser.add_argument("--socket", default=DEFAULT_SOCKET, help="Unix socket path")
    parser.add_argument("--stdout", action="store_true", help="write events to stdout instead")
    parser.add_argument(
        "--observe-socket",
        default=None,
        help="read published events back from this socket (with --stdout)",
    )
    parser.add_argument("--count", type=int, default=50, help="number of events (default 50)")
    parser.add_argument(
        "--rate", type=float, default=0.0, help="events per second (0 = unthrottled)"
    )
    flavor = parser.add_mutually_exclusive_group()
    flavor.add_argument("--group", action="store_true", help="emit only group events")
    flavor.add_argument("--private", action="store_true", help="emit only private events")
    parser.add_argument(
        "--latency-probe",
        action="store_true",
        help="emit and print end-to-end latency percentiles",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="run the full in-process pipeline verification (200 events / 30 dups)",
    )
    parser.add_argument("--timeout", type=float, default=10.0, help="wait timeout in seconds")
    parser.add_argument("--seed", type=int, default=None, help="RNG seed for reproducibility")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Program entry point."""
    args = build_parser().parse_args(argv)
    if args.count < 0:
        print("mock_agent: --count must be >= 0", file=sys.stderr)
        return 2
    if args.verify:
        return run_verify(args)
    if args.latency_probe:
        return run_latency_probe(args)
    return run_emit(args)


if __name__ == "__main__":
    sys.exit(main())
