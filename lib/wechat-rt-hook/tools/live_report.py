#!/usr/bin/env python3
"""Summarise a live-capture JSONL: counts, types, group/private split, dedup, timeline, gaps."""
import argparse
import json
import sys
from collections import Counter


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("jsonl")
    ap.add_argument("--show", type=int, default=25, help="how many sample events to print")
    args = ap.parse_args()

    events = []
    bad = 0
    for line in open(args.jsonl, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            bad += 1

    if not events:
        print("no events")
        return 1

    ids = [e.get("msgId") for e in events]
    dup = len(ids) - len(set(ids))
    times = [e.get("recvTimeMs") for e in events if isinstance(e.get("recvTimeMs"), int)]
    times.sort()
    deltas = [b - a for a, b in zip(times, times[1:])]
    groups = [e for e in events if e.get("isGroup")]
    priv = [e for e in events if not e.get("isGroup")]

    print(f"events={len(events)} bad_lines={bad}")
    print(f"unique msgId={len(set(ids))} duplicates={dup}")
    print(f"groups={len(groups)} private={len(priv)}")
    print("msgType histogram: " + json.dumps(dict(Counter(e.get('msgType') for e in events).most_common())))
    print("source histogram : " + json.dumps(dict(Counter(e.get('source') for e in events))))
    print("timestampSource  : " + json.dumps(dict(Counter(e.get('timestampSource') for e in events))))
    empty_content = sum(1 for e in events if not e.get("content"))
    empty_sender = sum(1 for e in events if not e.get("senderId"))
    print(f"empty content={empty_content} empty senderId={empty_sender}")
    if times:
        span = (times[-1] - times[0]) / 1000.0
        print(f"capture span={span:.1f}s first={times[0]} last={times[-1]}")
    if deltas:
        d = sorted(deltas)
        print(f"inter-arrival ms: p50={d[len(d)//2]} p90={d[int(len(d)*0.9)]} p99={d[min(len(d)-1, int(len(d)*0.99))]} max={d[-1]}")
        print(f"gaps > 5000ms: {sum(1 for x in d if x > 5000)}")
    print("msgId examples: " + ", ".join(str(x) for x in ids[:5]))
    print("negative msgIds: " + str(sum(1 for x in ids if x and x.startswith('-'))))
    print()
    for e in events[: args.show]:
        c = (e.get("content") or "").replace("\n", "\\n")[:70]
        print(f"  msgId={e.get('msgId'):<12} type={e.get('msgType'):<5} group={str(e.get('isGroup')):<5} "
              f"room={(e.get('roomId') or '-'):<24} sender={e.get('senderId') or '-':<24} {c}")
    if len(events) > args.show:
        print(f"  ... ({len(events) - args.show} more)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
