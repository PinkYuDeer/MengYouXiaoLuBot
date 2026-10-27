from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


# Must match the collector plugin's store.RECALL_REQUEST_DATABASE_NAME. The
# request queue is separate so the host never writes to group_stats.db.
RECALL_REQUEST_DATABASE_NAME = "recall_reconcile_requests.db"


@dataclass(frozen=True)
class RecallReconcileResult:
    status: str
    checked_count: int = 0
    changed_count: int = 0
    detail: str = ""


def request_recall_reconcile(
    database_path: Path,
    room_username: str,
    start_at: int,
    end_at: int,
    *,
    timeout_seconds: float = 30.0,
) -> RecallReconcileResult:
    """Ask the live collector to recheck source rows for one explicit period.

    Older collectors and stopped collectors are treated as unavailable so a
    local export remains usable without waiting for the full timeout.
    """
    if not database_path.is_file():
        return RecallReconcileResult("unavailable", detail="统计数据库不存在")
    request_path = database_path.with_name(RECALL_REQUEST_DATABASE_NAME)
    if not request_path.is_file():
        return RecallReconcileResult("unavailable", detail="采集服务尚未升级")
    now = int(time.time())
    connection: sqlite3.Connection | None = None
    try:
        # The collector database is read-only from the host side.
        with closing(sqlite3.connect(
            database_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5,
        )) as collector:
            meta = dict(collector.execute(
                """
                select key, value from collector_meta
                where key in ('collector_heartbeat_at', 'collector_database_ready')
                """
            ).fetchall())
        heartbeat = meta.get("collector_heartbeat_at")
        if heartbeat is None or now - int(heartbeat or 0) > 20:
            return RecallReconcileResult("unavailable", detail="采集线程当前不在线")
        if str(meta.get("collector_database_ready")) != "1":
            return RecallReconcileResult("unavailable", detail="微信数据库当前不可用")
        connection = sqlite3.connect(request_path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        table = connection.execute(
            "select 1 from sqlite_master where type='table' and name='recall_reconcile_requests'"
        ).fetchone()
        if not table:
            return RecallReconcileResult("unavailable", detail="采集服务尚未升级")
        recent = connection.execute(
            """
            select status, checked_count, changed_count, error
            from recall_reconcile_requests
            where room_username = ? and start_at = ? and end_at = ?
              and completed_at >= ?
            order by completed_at desc limit 1
            """,
            (room_username, int(start_at), int(end_at), now - 120),
        ).fetchone()
        if recent and recent["status"] == "completed":
            return RecallReconcileResult(
                "completed",
                int(recent["checked_count"] or 0),
                int(recent["changed_count"] or 0),
                "复用两分钟内的复核结果",
            )
        request_id = uuid.uuid4().hex
        connection.execute(
            """
            insert into recall_reconcile_requests (
                request_id, room_username, start_at, end_at, requested_at, status
            ) values (?, ?, ?, ?, ?, 'pending')
            """,
            (request_id, room_username, int(start_at), int(end_at), now),
        )
        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        while time.monotonic() < deadline:
            row = connection.execute(
                """
                select status, checked_count, changed_count, error
                from recall_reconcile_requests where request_id = ?
                """,
                (request_id,),
            ).fetchone()
            if row and row["status"] in {"completed", "failed"}:
                return RecallReconcileResult(
                    str(row["status"]),
                    int(row["checked_count"] or 0),
                    int(row["changed_count"] or 0),
                    str(row["error"] or ""),
                )
            time.sleep(0.25)
        return RecallReconcileResult("timeout", detail="采集线程未在时限内完成复核")
    except (OSError, sqlite3.Error, ValueError) as exc:
        return RecallReconcileResult("unavailable", detail=f"{type(exc).__name__}: {exc}")
    finally:
        if connection is not None:
            connection.close()


def reconcile_log_line(label: str, result: RecallReconcileResult) -> str:
    if result.status == "completed":
        suffix = f"（{result.detail}）" if result.detail else ""
        return (
            f"撤回复核：{label} / 检查 {result.checked_count} 条"
            f" / 新发现撤回 {result.changed_count} 条{suffix}"
        )
    return f"撤回复核跳过：{label} / {result.detail or result.status}"
