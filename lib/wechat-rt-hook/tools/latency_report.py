#!/usr/bin/env python3
"""Latency report for a live capture: recvTimeMs/1000 - timestamp (server CreateTime).

Only events with timestampSource == "msg_ctime" give a true end-to-end number. Events that fell
back to recv_time are reported separately (their latency is 0 by construction).
"""
import argparse
import json
import sys


def pct(sorted_vals, p):
    if not sorted_vals:
        return float("nan")
    return sorted_vals[min(len(sorted_vals) - 1, int(len(sorted_vals) * p / 100.0))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("jsonl")
    ap.add_argument("--bad-ms", type=float, default=1500.0,
                    help="count events slower than this as 'not sub-second'")
    args = ap.parse_args()

    lat = []
    fallback = 0
    bad_source = 0
    total = 0
    per_type = {}
    for line in open(args.jsonl, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        total += 1
        if ev.get("timestampSource") != "msg_ctime":
            fallback += 1
            continue
        ts = ev.get("timestamp")
        recv = ev.get("recvTimeMs")
        if not isinstance(ts, int) or not isinstance(recv, int):
            bad_source += 1
            continue
        ms = recv / 1000.0 - ts
        if ms < -5 or ms > 3600:
            bad_source += 1
            continue
        lat.append(ms * 1000.0)
        per_type.setdefault(ev.get("msgType"), []).append(ms * 1000.0)

    lat.sort()
    print(f"events total={total} with msg_ctime={len(lat)} fallback(recv_time)={fallback} implausible={bad_source}")
    if not lat:
        print("!! no msg_ctime events; server timestamp field not populated")
        return 1
    print("end-to-end latency ms (server CreateTime -> hook onLeave):")
    print(f"  n={len(lat)} min={lat[0]:.1f} p50={pct(lat,50):.1f} p90={pct(lat,90):.1f} "
          f"p99={pct(lat,99):.1f} max={lat[-1]:.1f} mean={sum(lat)/len(lat):.1f}")
    over = [x for x in lat if x > args.bad_ms]
    print(f"  events slower than {args.bad_ms:.0f} ms: {len(over)}")
    for mtype, vals in sorted(per_type.items(), key=lambda kv: -len(kv[1])):
        vals.sort()
        print(f"  msgType={mtype:<6} n={len(vals):<4} p50={pct(vals,50):.1f} max={vals[-1]:.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
