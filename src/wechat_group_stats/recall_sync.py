from __future__ import annotations

import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path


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
    now = int(time.time())
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(database_path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        table = connection.execute(
            "select 1 from sqlite_master where type='table' and name='recall_reconcile_requests'"
        ).fetchone()
        if not table:
            return RecallReconcileResult("unavailable", detail="采集服务尚未升级")
        heartbeat = connection.execute(
            "select value from collector_meta where key='collector_heartbeat_at'"
        ).fetchone()
        if not heartbeat or now - int(heartbeat["value"] or 0) > 20:
            return RecallReconcileResult("unavailable", detail="采集线程当前不在线")
        database_ready = connection.execute(
            "select value from collector_meta where key='collector_database_ready'"
        ).fetchone()
        if not database_ready or str(database_ready["value"]) != "1":
            return RecallReconcileResult("unavailable", detail="微信数据库当前不可用")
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
