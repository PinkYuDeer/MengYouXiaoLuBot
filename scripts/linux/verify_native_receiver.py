"""Compare native receiver events with collector-DB rows for one window.

Usage:
    python scripts/linux/verify_native_receiver.py \
        --events .runtime/native-events.jsonl \
        --database data/wechat-ai/group_stats/group_stats.db \
        --start 1789096650 --end 1789097050 [--json .runtime/verify.json]

The collector DB is opened read-only.  Every receiver event is matched
either by exact server id (``msgId`` == ``message_key``) or, when the id is
derived, by room + content prefix + timestamp proximity.  The report gives
per-event latencies (event -> DB visibility), duplicate events, events that
never appeared in the DB, and DB rows in the same window that produced no
event.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path


def load_events(path: Path) -> list[dict]:
    events = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    return events


def content_head(value: str) -> str:
    text = re.sub(r"^\[[^\]]*\]\s*", "", (value or "").strip())
    return text.split("\n", 1)[0][:40]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--start", required=True, type=float)
    parser.add_argument("--end", required=True, type=float)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()

    events = [event for event in load_events(args.events)
              if args.start - 5 <= float(event.get("receivedAt") or 0) <= args.end + 5]
    connection = sqlite3.connect(f"file:{args.database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        "select message_key, room_username, sender_username, sender_room_nickname,"
        " content, created_at, collected_at from messages where created_at between ? and ?"
        " order by created_at",
        (args.start, args.end),
    ).fetchall()

    by_key = {str(row["message_key"]).removeprefix("msg-"): row for row in rows}
    unused = set(by_key)
    matches = []
    missing = []
    duplicates = 0
    seen = set()
    for event in events:
        event_key = str(event.get("msgId") or "").removeprefix("msg-")
        identity = event_key or "{}\0{}\0{}".format(
            event.get("roomId"), content_head(event.get("content") or ""),
            int(event.get("timestamp") or 0),
        )
        if identity in seen:
            duplicates += 1
            continue
        seen.add(identity)
        row = by_key.get(event_key)
        if row is None:
            head = content_head(event.get("content") or "")
            stamp = int(event.get("timestamp") or 0)
            candidates = [
                candidate for candidate in rows
                if abs(int(candidate["created_at"]) - stamp) <= 180
                and head
                and content_head(candidate["content"] or "").startswith(head[:12])
            ]
            if candidates:
                candidates.sort(key=lambda item: abs(int(item["created_at"]) - stamp))
                row = candidates[0]
        if row is None:
            missing.append(event)
            continue
        unused.discard(str(row["message_key"]))
        matches.append({
            "msgId": event.get("msgId"),
            "msgIdSource": event.get("msgIdSource"),
            "key": row["message_key"],
            "room": row["room_username"],
            "created_at": row["created_at"],
            "collected_at": row["collected_at"],
            "event_received_at": event.get("receivedAt"),
            "event_to_db": float(row["collected_at"] or 0) - float(event.get("receivedAt") or 0),
            "server_to_event": float(event.get("receivedAt") or 0) - float(row["created_at"] or 0),
            "server_to_db": float(row["collected_at"] or 0) - float(row["created_at"] or 0),
            "content": content_head(row["content"] or ""),
        })

    matched_keys = {str(item["key"]) for item in matches}
    unmatched_rows = [
        {"key": row["message_key"], "room": row["room_username"],
         "created_at": row["created_at"], "collected_at": row["collected_at"],
         "content": content_head(row["content"] or "")}
        for row in rows if str(row["message_key"]) not in matched_keys
    ]
    report = {
        "window": [args.start, args.end],
        "events": len(events),
        "matched": len(matches),
        "duplicate_events": duplicates,
        "events_without_db_row": len(missing),
        "db_rows_without_event": len(unmatched_rows) - len([
            row for row in unmatched_rows
            if str(row["key"]).startswith("local:")
        ]),
        "matches": matches,
        "missing_events": [
            {"msgId": event.get("msgId"), "roomId": event.get("roomId"),
             "content": content_head(event.get("content") or ""),
             "receivedAt": event.get("receivedAt")}
            for event in missing
        ],
        "db_rows_without_event": [row for row in unmatched_rows
                                  if not str(row["key"]).startswith("local:")],
    }
    if matches:
        event_to_db = sorted(item["event_to_db"] for item in matches)
        server_to_event = sorted(item["server_to_event"] for item in matches)
        report["latency"] = {
            "event_to_db_median": event_to_db[len(event_to_db) // 2],
            "event_to_db_min": event_to_db[0],
            "event_to_db_max": event_to_db[-1],
            "server_to_event_median": server_to_event[len(server_to_event) // 2],
            "server_to_event_min": server_to_event[0],
            "server_to_event_max": server_to_event[-1],
        }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json:
        args.json.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
