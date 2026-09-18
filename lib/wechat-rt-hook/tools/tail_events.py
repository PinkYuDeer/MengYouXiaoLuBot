#!/usr/bin/env python3
"""Pretty-print realtime WeChat events from the receiver's Unix socket.

Used during the live test: watch events land with a local timestamp, duplicate/miss counters and
inter-arrival statistics.

    python3 tools/tail_events.py --socket /tmp/wechat-rt.sock
    python3 tools/tail_events.py --socket /tmp/wechat-rt.sock --jsonl /tmp/rt.jsonl

Ctrl-C exits with a summary (count, duplicates-by-msgId, p50/p99 inter-arrival, gaps > 5 s).
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import time


def fmt_local(ms: int) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ms / 1000.0)) + ".%03d" % (ms % 1000)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default="/tmp/wechat-rt.sock")
    ap.add_argument("--jsonl", default=None, help="also append raw events here")
    ap.add_argument("--content-width", type=int, default=60)
    args = ap.parse_args()

    seen = {}
    deltas = []          # inter-arrival deltas in ms (NOT absolute timestamps)
    last_ts = None
    dup = 0
    total = 0
    jsonl = open(args.jsonl, "a", encoding="utf-8") if args.jsonl else None

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(args.socket)
    except OSError as exc:
        print(f"cannot connect to {args.socket}: {exc}", file=sys.stderr)
        print("start the receiver first, e.g.:\n  python3 -m receiver --process wechat "
              "--agent agent/wechat_rt_agent.js --config config/versions.json "
              f"--socket {args.socket} --jsonl /tmp/wechat-rt.jsonl", file=sys.stderr)
        return 2

    print(f"# listening on {args.socket} (Ctrl-C for summary)")
    buf = bytearray()
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                print("# socket closed by receiver", file=sys.stderr)
                break
            buf.extend(chunk)
            while b"\n" in buf:
                line, _, rest = buf.partition(b"\n")
                buf[:] = rest
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line.decode("utf-8"))
                except ValueError:
                    continue
                total += 1
                now = time.time() * 1000
                if last_ts is not None:
                    deltas.append(now - last_ts)
                last_ts = now
                key = ev.get("msgId") or f"{ev.get('roomId')}|{ev.get('senderId')}|{ev.get('content')}"
                if key in seen:
                    dup += 1
                    tag = "DUP"
                else:
                    seen[key] = now
                    tag = "NEW"
                content = ev.get("content") or ""
                if len(content) > args.content_width:
                    content = content[: args.content_width] + "..."
                content = content.replace("\n", "\\n")
                who = f"{ev.get('roomId') or '(private)'} <- {ev.get('senderId')}"
                print(f"[{fmt_local(int(now))}] {tag} #{total:<4} msgId={ev.get('msgId'):<12} "
                      f"type={ev.get('msgType'):<4} {who:<52} {content}")
                if jsonl:
                    jsonl.write(line.decode("utf-8").rstrip("\n") + "\n")
                    jsonl.flush()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
        if jsonl:
            jsonl.close()

    print(f"\n# summary: total={total} unique={len(seen)} duplicates={dup}")
    if deltas:
        arr = sorted(deltas)
        print(f"# inter-arrival ms: n={len(arr)} p50={arr[len(arr)//2]:.1f} "
              f"p99={arr[min(len(arr) - 1, int(len(arr) * 0.99))]:.1f} max={arr[-1]:.1f}")
        gaps = [t for t in deltas if t > 5000]
        if gaps:
            print(f"# gaps > 5s: {len(gaps)} (max {max(gaps):.0f} ms)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
