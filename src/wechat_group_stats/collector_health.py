"""Fail closed when a live bot is reading but the scoring mirror is behind."""
from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence


def assert_fresh_workers(status: dict, connection: sqlite3.Connection, now: float) -> None:
    if not (status.get('bot') or {}).get('running') or not (status.get('database') or {}).get('available'):
        raise RuntimeError('实时微信服务不可用；暂停发布')
    poll = (status.get('database') or {}).get('last_message_poll_at', 0)
    heartbeat = connection.execute(
        "select value from collector_meta where key='collector_heartbeat_at'"
    ).fetchone()
    try:
        age = now - float(heartbeat[0]) if heartbeat else float('inf')
        poll_age = now - float(poll)
    except (TypeError, ValueError):
        raise RuntimeError('采集心跳格式异常；暂停发布') from None
    if not (-5 <= age <= 30) or not (-5 <= poll_age <= 30):
        raise RuntimeError('采集/消息轮询心跳过期；暂停发布，避免上传旧数据')
    if (status.get('database') or {}).get('consecutive_poll_errors', 0):
        raise RuntimeError('微信数据库轮询存在错误；暂停发布')


async def verify_collector_mirror(call: Any, status: dict, database: Path,
                                  rooms: Sequence[str], *, wait_seconds: float = 30) -> None:
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        assert_fresh_workers(status, connection, time.time())
        # Outgoing RPA messages first arrive through WeChat's live callback
        # with server_id=0 and are mirrored under a local key.  The source DB
        # assigns their server ID later, but no second callback is guaranteed.
        # They are already represented in our mirror and cannot affect score
        # ingestion, so do not make the source/server-ID probe wait forever on
        # the service account's own messages.
        self_senders = {
            str(row[0])
            for row in connection.execute(
                "select distinct sender_username from messages "
                "where is_self_sent=1 and sender_username != ''"
            )
        }
        probes: list[tuple[str, str]] = []
        for room in rooms:
            response = await call('search_text_messages', {'contact_name': room, 'limit': 20})
            if response.get('status') != 'ok' or (response.get('contact') or {}).get('username') != room:
                raise RuntimeError(f'无法核对群 {room} 原始消息；暂停发布')
            for msg in response.get('messages', []):
                if str(msg.get('sender_username') or '') in self_senders:
                    continue
                server_id = str(msg.get('server_id') or '')
                if not server_id or server_id == '0':
                    raise RuntimeError(f'群 {room} 原始消息缺少服务端ID；暂停发布')
                probes.append((room, server_id))
        deadline = time.monotonic() + wait_seconds
        while True:
            missing = [(room, key) for room, key in probes if not connection.execute(
                'select 1 from messages where room_username=? and server_id=? limit 1',
                (room, key)).fetchone()]
            if not missing:
                latest_status = await call('get_runtime_status', {})
                assert_fresh_workers(latest_status, connection, time.time())
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(f'采集尚未追平微信原始消息（抽查缺少 {len(missing)} 条）；暂停发布')
            await asyncio.sleep(1)
