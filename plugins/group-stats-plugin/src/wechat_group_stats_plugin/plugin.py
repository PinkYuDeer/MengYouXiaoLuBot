from __future__ import annotations

import hashlib
import logging
import queue
import threading
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from wechat_ai_bot.models import ChatRoom
from wechat_ai_bot.plugins.interface import Plugin, PluginExcuteContext
from wechat_ai_bot.weixin.message_classes import MessageType
from wechat_ai_bot.weixin.message_content import message_content_text
from wechat_ai_bot.weixin.parser.util.protocbuf.roomdata_pb2 import ChatRoomData

from .revoke import parse_recall, text_value
from .store import (
    CollectorStore,
    GroupSnapshot,
    MemberSnapshot,
    MessageSnapshot,
    RecallSnapshot,
)


class GroupStatsCollectorConfig(BaseModel):
    enabled: bool = False
    priority: int = 3000
    database_path: str = "/config/group_stats/group_stats.db"
    target_rooms: list[str] = Field(default_factory=list)
    member_refresh_seconds: int = 300
    backfill_limit: int = 500
    recall_match_window_seconds: int = 300


class GroupStatsCollectorPlugin(Plugin):
    name = "group-stats-collector"
    priority = 3000

    def __init__(self, bot=None):
        super().__init__(bot)
        self.priority = int(self.plugin_config.priority)
        self._queue: queue.Queue[MessageSnapshot] = queue.Queue()
        self._stop = threading.Event()
        self._member_cache: dict[tuple[str, str], tuple[str, bool]] = {}
        self._cache_lock = threading.Lock()
        self._backfilled = False
        self._last_member_sync = 0.0
        self._worker = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name="GroupStatsCollector",
        )
        self._worker.start()

    @classmethod
    def get_plugin_config_schema(cls):
        return GroupStatsCollectorConfig

    def get_priority(self) -> int:
        return self.priority

    def get_plugin_name(self) -> str:
        return self.name

    def get_plugin_description(self) -> str:
        return "按群昵称实时采集群消息，并将撤回消息标记为无效"

    def _is_target_room(self, room_username: str) -> bool:
        targets = self.plugin_config.target_rooms
        return not targets or room_username in targets

    async def handle_message(self, context: PluginExcuteContext) -> None:
        message = context.get_message()
        room = getattr(message, "room", None)
        room_username = str(getattr(room, "username", "") or "")
        if not room_username or not self._is_target_room(room_username):
            return
        snapshot = self._snapshot_message(message)
        if snapshot:
            self._queue.put(snapshot)

    def _snapshot_message(self, message: Any) -> MessageSnapshot | None:
        room = getattr(message, "room", None)
        room_username = str(getattr(room, "username", "") or "")
        if not room_username:
            return None
        contact = getattr(message, "contact", None)
        sender_username = str(getattr(contact, "username", "") or "")
        sender_global_nickname = str(getattr(contact, "nick_name", "") or "")
        with self._cache_lock:
            cached_name = self._member_cache.get((room_username, sender_username))
        sender_room_nickname = cached_name[0] if cached_name else ""
        room_nickname_is_explicit = cached_name[1] if cached_name else False
        if not sender_room_nickname:
            sender_room_nickname = str(getattr(contact, "display_name", "") or sender_global_nickname)
        try:
            content = text_value(message.to_text())
        except Exception:
            content = ""
        raw_content = text_value(message_content_text(getattr(message, "message_content", "")))
        server_id = text_value(getattr(message, "server_id", ""))
        return MessageSnapshot(
            room_username=room_username,
            room_display_name=str(getattr(room, "display_name", "") or room_username),
            local_id=int(getattr(message, "local_id", 0) or 0),
            server_id=server_id,
            local_type=int(getattr(message, "local_type", MessageType.Unknown) or MessageType.Unknown),
            sort_seq=int(getattr(message, "sort_seq", 0) or 0),
            sender_username=sender_username,
            sender_room_nickname=sender_room_nickname,
            sender_global_nickname=sender_global_nickname,
            content=content,
            raw_content=raw_content,
            created_at=int(getattr(message, "create_time", 0) or 0),
            sender_room_nickname_is_explicit=room_nickname_is_explicit,
        )

    def _worker_loop(self) -> None:
        store: CollectorStore | None = None
        try:
            store = CollectorStore(
                self.plugin_config.database_path,
                self.plugin_config.recall_match_window_seconds,
            )
            store.set_meta("collector_started_at", int(time.time()))
            while not self._stop.is_set():
                self._initialize_if_ready(store)
                try:
                    snapshot = self._queue.get(timeout=0.5)
                except queue.Empty:
                    self._refresh_members_if_due(store)
                    continue
                try:
                    self._store_message(store, snapshot)
                except Exception:
                    self.logger.error("群统计消息持久化失败", exc_info=True)
                finally:
                    self._queue.task_done()
        except Exception:
            self.logger.error("群统计采集线程启动失败", exc_info=True)
        finally:
            if store:
                store.close()

    def _database_ready(self) -> bool:
        db = getattr(self.bot, "database_service", None)
        return bool(db and getattr(db, "is_available", False))

    def _initialize_if_ready(self, store: CollectorStore) -> None:
        if not self._database_ready():
            return
        self._refresh_members_if_due(store, force=not self._backfilled)
        if self._backfilled:
            return
        self._backfill(store)
        self._backfilled = True
        store.set_meta("backfill_completed_at", int(time.time()))

    def _target_room_usernames(self) -> list[str]:
        db = self.bot.database_service
        if self.plugin_config.target_rooms:
            return list(self.plugin_config.target_rooms)
        return sorted((getattr(db, "_chat_rooms", {}) or {}).keys())

    def _refresh_members_if_due(self, store: CollectorStore, force: bool = False) -> None:
        if not self._database_ready():
            return
        now = time.time()
        if not force and now - self._last_member_sync < self.plugin_config.member_refresh_seconds:
            return
        for room_username in self._target_room_usernames():
            try:
                self._sync_room(store, room_username)
            except Exception:
                self.logger.error("群成员同步失败: %s", room_username, exc_info=True)
        self._last_member_sync = now

    def _sync_room(self, store: CollectorStore, room_username: str) -> None:
        db = self.bot.database_service
        chat_room = self._current_chat_room(db, room_username)
        if not chat_room:
            return
        contact = db.get_contact_by_username(room_username)
        parsed = ChatRoomData()
        parsed.ParseFromString(chat_room.ext_buffer)
        members: list[MemberSnapshot] = []
        cache: dict[tuple[str, str], tuple[str, bool]] = {}
        for raw_member in parsed.members:
            username = str(raw_member.wxID or "")
            if not username:
                continue
            member_contact = db.get_contact_by_username(username)
            room_nickname = str(raw_member.displayName or "")
            global_nickname = str(getattr(member_contact, "nick_name", "") or "")
            display = room_nickname or str(getattr(member_contact, "display_name", "") or global_nickname or username)
            cache[(room_username, username)] = (display, bool(room_nickname))
            members.append(
                MemberSnapshot(
                    room_username=room_username,
                    member_username=username,
                    room_nickname=room_nickname,
                    global_nickname=global_nickname,
                    remark=str(getattr(member_contact, "remark", "") or ""),
                    alias=str(getattr(member_contact, "alias", "") or ""),
                    avatar_url=str(
                        getattr(member_contact, "big_head_url", "")
                        or getattr(member_contact, "small_head_url", "")
                        or ""
                    ),
                    member_state=int(raw_member.state or 0),
                )
            )
        with self._cache_lock:
            self._member_cache.update(cache)
        count = store.sync_group(
            GroupSnapshot(
                room_username=room_username,
                display_name=str(getattr(contact, "display_name", "") or room_username),
                owner_username=str(getattr(chat_room, "owner", "") or ""),
                room_capacity=int(parsed.room_capacity or 0),
                synced_at=int(time.time()),
            ),
            members,
        )
        self.logger.info("群统计成员已同步: room=%s count=%s", room_username, count)

    def _current_chat_room(self, db: Any, room_username: str) -> ChatRoom | None:
        """Read the latest room payload instead of reusing the startup cache."""
        try:
            database_path = db._db("contact/contact.db")
            if database_path:
                rows = db.execute_query(database_path, "select * from chat_room")
                for row in rows:
                    if len(row) > 1 and str(row[1] or "") == room_username:
                        return ChatRoom.from_db_row(row)
        except Exception:
            self.logger.warning(
                "群成员实时数据读取失败，回退到缓存: room=%s",
                room_username,
                exc_info=True,
            )
        return (getattr(db, "_chat_rooms", {}) or {}).get(room_username)

    def _backfill(self, store: CollectorStore) -> None:
        db = self.bot.database_service
        limit = max(0, int(self.plugin_config.backfill_limit))
        if limit == 0:
            return
        for room_username in self._target_room_usernames():
            rows = db.get_messages_by_username(room_username, count=limit, order="desc")
            rows.reverse()
            table_name = f"Msg_{hashlib.md5(room_username.encode()).hexdigest()}"
            for row in rows:
                message = self.bot.message_factory_service.create_message((table_name, row))
                snapshot = self._snapshot_message(message) if message else None
                if snapshot:
                    self._store_message(store, snapshot)
            self.logger.info("群统计历史回填完成: room=%s count=%s", room_username, len(rows))

    def _store_message(self, store: CollectorStore, snapshot: MessageSnapshot) -> None:
        store.upsert_message(snapshot)
        if snapshot.local_type != MessageType.System:
            return
        parsed = parse_recall(snapshot.raw_content) or parse_recall(snapshot.content)
        if not parsed:
            return
        result = store.record_recall(
            RecallSnapshot(
                room_username=snapshot.room_username,
                event_key=snapshot.message_key,
                event_server_id=snapshot.server_id,
                event_local_id=snapshot.local_id,
                actor_display_name=parsed.actor_display_name,
                content=parsed.content,
                target_server_ids=parsed.target_server_ids,
                raw_xml=parsed.raw_xml,
                occurred_at=snapshot.created_at,
            )
        )
        self.logger.info(
            "检测到撤回: room=%s actor=%s matched=%s method=%s confidence=%s",
            snapshot.room_username,
            parsed.actor_display_name,
            result.get("matched_message_key", ""),
            result.get("match_method", ""),
            result.get("match_confidence", ""),
        )
