from __future__ import annotations

import hashlib
import os
import queue
import re
import subprocess
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator

from pydantic import BaseModel, Field

from wechat_ai_bot.models import ChatRoom, Contact
from wechat_ai_bot.plugins.interface import Plugin, PluginExcuteContext
from wechat_ai_bot.rpa.action_handlers.send_file_handler import SendFileAction
from wechat_ai_bot.rpa.action_handlers.send_text_message_handler import SendTextMessageAction
from wechat_ai_bot.weixin.message_classes import MessageType
from wechat_ai_bot.weixin.message_content import message_content_text
from wechat_ai_bot.weixin.parser.util.protocbuf.roomdata_pb2 import ChatRoomData

from .backfill import get_backfill_rows
from .member_query import is_member_query
from .revoke import parse_recall, text_value
from .store import (
    CollectorStore,
    GroupSnapshot,
    MemberSnapshot,
    MessageSnapshot,
    RecallSnapshot,
)


RAW_GROUP_SENDER_RE = re.compile(r"^\s*(wxid_[A-Za-z0-9_-]+)\s*:\r?\n")
# Keep this deliberately aligned with the host-side points.MENTION_RE.  It is
# only a cheap preflight signal: false positives can cause one roster refresh,
# whereas false negatives would bring back the newcomer-scoring race.
SCORING_MENTION_RE = re.compile(
    r"@\s*(?:隐蔽之裤\s*[#＃]\s*566925|萌友小鹿机器人(?=$|[\s@,，。!！:：;；]))"
)
SCORING_ROSTER_REFRESH_ATTEMPTS = 2
SCORING_ROSTER_REFRESH_RETRY_SECONDS = 0.25
# Re-read a modest overlap after a completed full backfill. Upserts make this
# harmless, while late database writes and in-place recall rewrites remain
# visible without decoding tens of thousands of historical messages at every
# service restart.
BACKFILL_OVERLAP_SECONDS = 3600
NATIVE_RELAY_LOCAL_TYPE = 227633266737
NATIVE_RELAY_BACKFILL_META_PREFIX = "native_relay_backfill_at:"
# A failed startup backfill is retried, but not on every 0.5 s queue poll.
INITIALIZE_RETRY_SECONDS = 30


class GroupStatsCollectorConfig(BaseModel):
    enabled: bool = False
    priority: int = 3000
    database_path: str = "/config/group_stats/group_stats.db"
    target_rooms: list[str] = Field(default_factory=list)
    member_refresh_seconds: int = 300
    # None (JSON/YAML null) means every message available in the local WeChat
    # database. Zero disables startup backfill; a positive value is a cap.
    backfill_limit: int | None = None
    recall_match_window_seconds: int = 300
    recall_reconcile_seconds: int = 15
    recall_reconcile_limit: int = 200
    scoring_reconcile_seconds: int = 60
    scoring_reconcile_limit: int = 2000
    scoring_reconcile_window_seconds: int = 86400
    sender_reconcile_seconds: int = 60
    sender_reconcile_limit: int = 5000
    # Native Linux can generate and return the member-change workbook from one
    # pinned management room. Empty paths keep this feature disabled elsewhere.
    member_query_room_username: str = ""
    member_query_command: str = "@萌友小鹿机器人 查询成员"
    member_query_python: str = ""
    member_query_working_directory: str = ""
    member_query_rooms_path: str = ""
    member_query_output: str = ""


class GroupStatsCollectorPlugin(Plugin):
    name = "group-stats-collector"
    priority = 3000

    def __init__(self, bot=None):
        super().__init__(bot)
        self.priority = int(self.plugin_config.priority)
        self._queue: queue.Queue[MessageSnapshot] = queue.Queue()
        self._member_query_queue: queue.Queue[MessageSnapshot] = queue.Queue()
        self._stop = threading.Event()
        self._member_cache: dict[tuple[str, str], tuple[str, bool]] = {}
        self._cache_lock = threading.Lock()
        self._backfilled = False
        self._database_was_ready = False
        self._reported_database_ready: bool | None = None
        # Periodic snapshots and score-message preflight snapshots have
        # separate meanings.  A cached fallback can keep ordinary reporting
        # available, but only a successful live chat_room read is safe to use
        # as evidence that a score saw the roster current at that time.
        self._last_member_sync_by_room: dict[str, float] = {}
        self._last_live_member_sync_by_room: dict[str, int] = {}
        self._last_recall_reconcile = 0.0
        self._last_scoring_reconcile = 0.0
        self._last_sender_reconcile = 0.0
        self._last_heartbeat = 0.0
        self._initialize_retry_at = 0.0
        self._enrichment_cache: dict[tuple[str, str], Any] | None = None
        self._worker = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name="GroupStatsCollector",
        )
        self._worker.start()
        self._member_query_worker = threading.Thread(
            target=self._member_query_loop,
            daemon=True,
            name="GroupStatsMemberQuery",
        )
        self._member_query_worker.start()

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

    def _snapshot_message(
        self,
        message: Any,
        *,
        room_username_override: str = "",
        room_display_name_override: str = "",
    ) -> MessageSnapshot | None:
        room = getattr(message, "room", None)
        room_username = room_username_override or str(
            getattr(room, "username", "") or ""
        )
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
            room_display_name=room_display_name_override
            or str(getattr(room, "display_name", "") or room_username),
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
            is_self_sent=bool(getattr(message, "is_self", False)),
            sender_room_nickname_is_explicit=room_nickname_is_explicit,
            real_sender_id=int(getattr(message, "real_sender_id", 0) or 0),
            message_db_path=str(getattr(message, "message_db_path", "") or ""),
        )

    def _worker_loop(self) -> None:
        store: CollectorStore | None = None
        try:
            store = CollectorStore(
                self.plugin_config.database_path,
                self.plugin_config.recall_match_window_seconds,
            )
            store.set_meta("collector_started_at", int(time.time()))
        except Exception:
            self.logger.error("群统计采集线程启动失败", exc_info=True)
            if store:
                store.close()
            return
        try:
            while not self._stop.is_set():
                # This thread is the mirror's only writer. A transient source
                # read error in one maintenance pass must never end it while
                # the bot process (and therefore systemd) still looks healthy.
                if time.time() >= self._initialize_retry_at:
                    if not self._run_guarded(
                        "群统计采集初始化失败", self._initialize_if_ready, store,
                    ):
                        self._initialize_retry_at = (
                            time.time() + INITIALIZE_RETRY_SECONDS
                        )
                if time.time() - self._last_heartbeat >= 5 and self._run_guarded(
                    "群统计心跳写入失败",
                    store.set_meta,
                    "collector_heartbeat_at",
                    int(time.time()),
                ):
                    self._last_heartbeat = time.time()
                try:
                    snapshot = self._queue.get(timeout=0.5)
                except queue.Empty:
                    self._run_maintenance(store, refresh_members=True)
                    continue
                try:
                    self._refresh_scoring_room_if_stale(store, snapshot)
                    self._store_message(store, snapshot)
                    self._queue_member_query_if_needed(store, snapshot)
                except Exception:
                    self.logger.error("群统计消息持久化失败", exc_info=True)
                finally:
                    self._queue.task_done()
                self._run_maintenance(store, refresh_members=False)
        finally:
            store.close()

    def _run_guarded(self, label: str, action: Any, *args: Any) -> bool:
        """Run one recoverable worker step; log and report failure."""
        try:
            action(*args)
        except Exception:
            self.logger.error(label, exc_info=True)
            return False
        return True

    def _run_maintenance(self, store: CollectorStore, *, refresh_members: bool) -> None:
        steps = [
            ("撤回状态重查失败", self._reconcile_recalls_if_due),
            ("按日期撤回复核处理失败", self._process_recall_reconcile_requests),
            ("发送者信息重查失败", self._reconcile_senders_if_due),
        ]
        if refresh_members:
            steps.insert(0, ("群成员定时同步失败", self._refresh_members_if_due))
        for label, action in steps:
            self._run_guarded(label, action, store)

    def _is_member_query(self, snapshot: MessageSnapshot) -> bool:
        config = self.plugin_config
        return is_member_query(
            room_username=snapshot.room_username,
            local_type=snapshot.local_type,
            content=snapshot.content,
            query_room_username=config.member_query_room_username,
            query_command=config.member_query_command,
            enabled=bool(
                config.member_query_room_username
                and config.member_query_python
                and config.member_query_working_directory
                and config.member_query_rooms_path
                and config.member_query_output
            ),
        )

    def _queue_member_query_if_needed(
        self,
        store: CollectorStore,
        snapshot: MessageSnapshot,
    ) -> None:
        if not self._is_member_query(snapshot):
            return
        claim = f"member-query:{snapshot.room_username}:{snapshot.message_key}"
        if store.claim_meta_once(
            claim,
            {"status": "queued", "created_at": snapshot.created_at},
        ):
            self._member_query_queue.put(snapshot)

    def _member_query_loop(self) -> None:
        while not self._stop.is_set():
            try:
                snapshot = self._member_query_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._build_and_send_member_workbook(snapshot)
            except Exception:
                self.logger.error("成员变动工作簿生成/回传失败", exc_info=True)
                self.add_rpa_action(
                    SendTextMessageAction(
                        content="成员表生成失败，请联系管理员查看服务器日志。",
                        target=snapshot.room_display_name,
                        is_chatroom=True,
                    )
                )
            finally:
                self._member_query_queue.task_done()

    def _build_and_send_member_workbook(self, snapshot: MessageSnapshot) -> None:
        config = self.plugin_config
        python = Path(config.member_query_python)
        working_directory = Path(config.member_query_working_directory)
        rooms_path = Path(config.member_query_rooms_path)
        output = Path(config.member_query_output)
        for path, kind in (
            (python, "成员查询 Python"),
            (working_directory, "成员查询工作目录"),
            (rooms_path, "群组简称表"),
        ):
            if not path.exists():
                raise RuntimeError(f"{kind}不存在")
        output.parent.mkdir(parents=True, exist_ok=True)
        environment = os.environ.copy()
        source_path = str(working_directory / "src")
        environment["PYTHONPATH"] = os.pathsep.join(
            part for part in (source_path, environment.get("PYTHONPATH", "")) if part
        )
        subprocess.run(
            [
                str(python),
                "-m",
                "wechat_group_stats.member_changes",
                "--database",
                str(self.plugin_config.database_path),
                "--rooms",
                str(rooms_path),
                "--output",
                str(output),
            ],
            cwd=working_directory,
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=True,
        )
        if not output.is_file() or output.stat().st_size <= 0:
            raise RuntimeError("成员变动工作簿未生成")
        self.add_rpa_action(
            SendFileAction(
                file_path=str(output.resolve()),
                target=snapshot.room_display_name,
                is_chatroom=True,
            )
        )

    def _database_ready(self) -> bool:
        db = getattr(self.bot, "database_service", None)
        return bool(db and getattr(db, "is_available", False))

    def _initialize_if_ready(self, store: CollectorStore) -> None:
        database_ready = self._database_ready()
        if self._reported_database_ready is not database_ready:
            store.set_meta("collector_database_ready", 1 if database_ready else 0)
            self._reported_database_ready = database_ready
        if not database_ready:
            self._database_was_ready = False
            return
        became_ready = not self._database_was_ready
        self._database_was_ready = True
        self._refresh_members_if_due(store, force=not self._backfilled or became_ready)
        if self._backfilled:
            if became_ready:
                self._reconcile_recalls_if_due(store, force=True)
                self._reconcile_senders_if_due(store, force=True)
            return
        self._backfill(store)
        self._backfill_native_relays(store)
        self._reconcile_recalls_if_due(store, force=True)
        self._reconcile_senders_if_due(store, force=True)
        self._backfilled = True
        store.set_meta("backfill_completed_at", int(time.time()))

    def _deep_reconcile_scoring_ids(
        self,
        store: CollectorStore,
        room_username: str,
        server_ids: tuple[str, ...],
    ) -> tuple[int, int]:
        db = self.bot.database_service
        table_name = f"Msg_{hashlib.md5(room_username.encode()).hexdigest()}"
        checked = 0
        changed = 0
        for server_id in server_ids:
            checked += 1
            for db_path in db.get_db_path_by_username(room_username):
                row = db.get_message_by_server_id(server_id, db_path, room_username)
                if not row or int(row[2] or 0) != int(MessageType.System):
                    continue
                message = self.bot.message_factory_service.create_message((table_name, row))
                snapshot = (
                    self._snapshot_message(
                        message,
                        room_username_override=room_username,
                    )
                    if message
                    else None
                )
                if snapshot and self._recall_snapshot(snapshot):
                    result = self._store_message(store, snapshot)
                    changed += int(bool(result and result.get("changed") == "1"))
                break
        return checked, changed

    def _process_recall_reconcile_requests(self, store: CollectorStore) -> None:
        if not self._database_ready():
            return
        for request in store.pending_recall_reconcile_requests():
            request_id = str(request["request_id"])
            checked = 0
            changed = 0
            error = ""
            try:
                server_ids = store.valid_scoring_server_ids(
                    str(request["room_username"]),
                    created_after=int(request["start_at"]),
                    created_before=int(request["end_at"]),
                    limit=None,
                )
                checked, changed = self._deep_reconcile_scoring_ids(
                    store,
                    str(request["room_username"]),
                    server_ids,
                )
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"[:1000]
                self.logger.error("按日期撤回复核失败: request=%s", request_id, exc_info=True)
            store.finish_recall_reconcile_request(
                request_id,
                checked_count=checked,
                changed_count=changed,
                error=error,
            )
            if not error:
                self.logger.info(
                    "按日期撤回复核完成: room=%s checked=%s updated=%s",
                    request["room_username"],
                    checked,
                    changed,
                )

    def _target_room_usernames(self) -> list[str]:
        db = self.bot.database_service
        if self.plugin_config.target_rooms:
            return list(self.plugin_config.target_rooms)
        return sorted((getattr(db, "_chat_rooms", {}) or {}).keys())

    def _refresh_members_if_due(self, store: CollectorStore, force: bool = False) -> None:
        if not self._database_ready():
            return
        now = time.time()
        interval = max(1, int(self.plugin_config.member_refresh_seconds))
        for room_username in self._target_room_usernames():
            last_sync = self._last_member_sync_by_room.get(room_username, 0.0)
            if not force and now - last_sync < interval:
                continue
            try:
                if self._sync_room(store, room_username):
                    self._last_member_sync_by_room[room_username] = time.time()
            except Exception:
                self.logger.error("群成员同步失败: %s", room_username, exc_info=True)

    def _is_scoring_candidate(self, snapshot: MessageSnapshot) -> bool:
        """Return whether a text snapshot may be a points registration."""
        if int(snapshot.local_type) not in (1, 2):
            return False
        source = unicodedata.normalize(
            "NFKC", f"{snapshot.content or ''}\n{snapshot.raw_content or ''}"
        )
        return bool(SCORING_MENTION_RE.search(source))

    def _refresh_live_contact_snapshot(self, db: Any) -> None:
        """Ask native Linux to reopen contact.db before a score preflight.

        The generic upstream implementation does not expose this optional
        hook.  That is fine: its direct reads retain their existing behavior.
        On Linux, a short-lived contact read snapshot is required for a just
        joined member to be visible promptly.
        """
        refresh = getattr(db, "refresh_contact_snapshot", None)
        if not callable(refresh):
            return
        try:
            refresh()
        except Exception:
            self.logger.warning("报分前联系人库刷新失败", exc_info=True)

    def _refresh_scoring_room_if_stale(
        self,
        store: CollectorStore,
        snapshot: MessageSnapshot,
    ) -> bool:
        """Synchronize this score's room before persisting a candidate.

        A regular periodic sync may use the upstream startup cache as an
        availability fallback.  That cache must never satisfy this gate: a
        newly joined player only becomes scoreable after a *live* room roster
        has been committed to the mirror.  Failure is non-fatal because the
        original message still has to be mirrored for later reconciliation.
        """
        if not self._database_ready() or not self._is_scoring_candidate(snapshot):
            return True
        room_username = snapshot.room_username
        score_created_at = int(snapshot.created_at or 0)
        last_live_sync = self._last_live_member_sync_by_room.get(room_username, 0)
        # WeChat timestamps are whole seconds.  Equality cannot prove that
        # this score was sent *after* the roster snapshot, so only a strictly
        # later completed live sync may bypass the preflight.
        if score_created_at > 0 and last_live_sync > score_created_at:
            return True

        db = self.bot.database_service
        for attempt in range(SCORING_ROSTER_REFRESH_ATTEMPTS):
            self._refresh_live_contact_snapshot(db)
            try:
                if self._sync_room(store, room_username, require_live=True):
                    synced_at = int(time.time())
                    self._last_member_sync_by_room[room_username] = synced_at
                    self._last_live_member_sync_by_room[room_username] = synced_at
                    self.logger.info(
                        "报分候选触发实时群成员同步: room=%s score_at=%s sync_at=%s",
                        room_username,
                        score_created_at,
                        synced_at,
                    )
                    return True
            except Exception:
                self.logger.warning(
                    "报分前群成员同步失败: room=%s attempt=%s/%s",
                    room_username,
                    attempt + 1,
                    SCORING_ROSTER_REFRESH_ATTEMPTS,
                    exc_info=True,
                )
            if attempt + 1 < SCORING_ROSTER_REFRESH_ATTEMPTS:
                time.sleep(SCORING_ROSTER_REFRESH_RETRY_SECONDS)
        self.logger.warning(
            "报分候选未取得实时群成员名单，仍保存消息供后续复核: room=%s score_at=%s",
            room_username,
            score_created_at,
        )
        return False

    def _sync_room(
        self,
        store: CollectorStore,
        room_username: str,
        *,
        require_live: bool = False,
    ) -> bool:
        db = self.bot.database_service
        chat_room = (
            self._live_chat_room(db, room_username)
            if require_live
            else self._current_chat_room(db, room_username)
        )
        if not chat_room:
            if require_live:
                self.logger.warning(
                    "报分前实时群成员数据不可用，拒绝使用缓存名单: room=%s",
                    room_username,
                )
            return False
        contact = self._current_contact(db, room_username)
        parsed = ChatRoomData()
        try:
            parsed.ParseFromString(chat_room.ext_buffer)
        except Exception:
            self.logger.warning(
                "群成员实时数据解析失败: room=%s",
                room_username,
                exc_info=True,
            )
            return False
        if not parsed.members:
            # A room containing the logged-in bot cannot have a genuinely empty
            # member list. Treat this as a transient database/protobuf snapshot
            # and keep the last good roster instead of recording mass leaves.
            self.logger.warning(
                "群成员实时数据为空，保留上次名单: room=%s",
                room_username,
            )
            return False
        members: list[MemberSnapshot] = []
        cache: dict[tuple[str, str], tuple[str, bool]] = {}
        for raw_member in parsed.members:
            username = str(raw_member.wxID or "")
            if not username:
                continue
            # The upstream service loads contacts once and can miss a member
            # who joined after startup. Always query the live contact row first.
            member_contact = self._live_contact(db, username)
            if member_contact is None:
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
            stale_keys = [key for key in self._member_cache if key[0] == room_username]
            for key in stale_keys:
                self._member_cache.pop(key, None)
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
        return True

    def _live_chat_room(self, db: Any, room_username: str) -> ChatRoom | None:
        """Read a room payload directly from contact.db, never from memory."""
        try:
            database_path = db._db("contact/contact.db")
            if database_path:
                rows = db.execute_query(
                    database_path,
                    "select * from chat_room where username = ? limit 1",
                    (room_username,),
                )
                if rows:
                    return ChatRoom.from_db_row(rows[0])
        except Exception:
            self.logger.warning(
                "群成员实时数据读取失败: room=%s",
                room_username,
                exc_info=True,
            )
        return None

    def _current_chat_room(self, db: Any, room_username: str) -> ChatRoom | None:
        """Prefer the live room payload, with cache only as availability fallback."""
        live = self._live_chat_room(db, room_username)
        if live is not None:
            return live
        return (getattr(db, "_chat_rooms", {}) or {}).get(room_username)

    def _live_contact(self, db: Any, username: str) -> Contact | None:
        """Read a contact directly from contact.db, never from memory."""
        if not username:
            return None
        try:
            database_path = db._db("contact/contact.db")
            if database_path:
                rows = db.execute_query(
                    database_path,
                    "select * from contact where username = ? limit 1",
                    (username,),
                )
                if rows:
                    return Contact.from_db_row(rows[0])
        except Exception:
            self.logger.warning(
                "联系人实时数据读取失败: username=%s",
                username,
                exc_info=True,
            )
        return None

    def _current_contact(self, db: Any, username: str) -> Contact | None:
        """Prefer the live contact row, with cache only as availability fallback."""
        live = self._live_contact(db, username)
        if live is not None:
            return live
        return db.get_contact_by_username(username)

    @contextmanager
    def _batch_enrichment(self) -> Iterator[None]:
        """Reuse live contact/roster reads across one bulk pass.

        Backfill and sender reconciliation enrich thousands of rows. One live
        snapshot per pass is as current as the pass itself and avoids decoding
        the full room protobuf for every message. Live messages never use it.
        """
        previous = getattr(self, "_enrichment_cache", None)
        self._enrichment_cache = {}
        try:
            yield
        finally:
            self._enrichment_cache = previous

    def _cached_enrichment(self, key: tuple[str, str], load: Any) -> Any:
        cache = getattr(self, "_enrichment_cache", None)
        if cache is None:
            return load()
        if key not in cache:
            cache[key] = load()
        return cache[key]

    def _live_room_member(self, db: Any, room_username: str, username: str) -> Any:
        """Return the sender's latest ChatRoomData member entry."""
        members = self._cached_enrichment(
            ("room", room_username),
            lambda: self._live_room_members(db, room_username),
        )
        return members.get(username) if members else None

    def _live_room_members(self, db: Any, room_username: str) -> dict[str, Any] | None:
        chat_room = self._live_chat_room(db, room_username)
        if not chat_room:
            return None
        parsed = ChatRoomData()
        try:
            parsed.ParseFromString(chat_room.ext_buffer)
        except Exception:
            self.logger.warning(
                "群成员实时数据解析失败: room=%s",
                room_username,
                exc_info=True,
            )
            return None
        members: dict[str, Any] = {}
        for member in parsed.members:
            members.setdefault(str(member.wxID or ""), member)
        return members

    def _sender_username_from_source(
        self,
        db: Any,
        snapshot: MessageSnapshot,
    ) -> str:
        """Resolve Name2Id against the message's own database."""
        if snapshot.real_sender_id and snapshot.message_db_path:
            try:
                rows = db.execute_query(
                    snapshot.message_db_path,
                    "select user_name from Name2Id where rowid = ? limit 1",
                    (snapshot.real_sender_id,),
                )
                if rows and rows[0][0]:
                    return str(rows[0][0])
            except Exception:
                self.logger.warning(
                    "消息发送者实时映射读取失败: db=%s sender_id=%s",
                    snapshot.message_db_path,
                    snapshot.real_sender_id,
                    exc_info=True,
                )
        if snapshot.sender_username:
            return snapshot.sender_username
        raw_match = RAW_GROUP_SENDER_RE.match(snapshot.raw_content)
        return raw_match.group(1) if raw_match else ""

    def _enrich_message_sender(
        self,
        store: CollectorStore,
        snapshot: MessageSnapshot,
    ) -> MessageSnapshot:
        """Resolve sender identity and names without trusting upstream caches."""
        if not self._database_ready():
            return snapshot
        db = self.bot.database_service
        sender_username = self._sender_username_from_source(db, snapshot)
        if not sender_username:
            return snapshot

        contact = self._cached_enrichment(
            ("contact", sender_username),
            lambda: self._live_contact(db, sender_username),
        )
        room_member = self._live_room_member(
            db,
            snapshot.room_username,
            sender_username,
        )
        stored_details = store.member_sender_details(
            snapshot.room_username,
            sender_username,
        )
        stored_room_nickname, stored_global_nickname = stored_details or ("", "")
        live_room_nickname = str(getattr(room_member, "displayName", "") or "")
        live_global_nickname = str(getattr(contact, "nick_name", "") or "")
        sender_global_nickname = (
            live_global_nickname
            or snapshot.sender_global_nickname
            or stored_global_nickname
        )
        sender_room_nickname = (
            live_room_nickname
            or stored_room_nickname
            or str(getattr(contact, "display_name", "") or "")
            or snapshot.sender_room_nickname
            or sender_global_nickname
            or sender_username
        )
        room_contact = self._cached_enrichment(
            ("contact", snapshot.room_username),
            lambda: self._live_contact(db, snapshot.room_username),
        )
        room_display_name = (
            str(getattr(room_contact, "display_name", "") or "")
            or snapshot.room_display_name
            or snapshot.room_username
        )
        return replace(
            snapshot,
            room_display_name=room_display_name,
            sender_username=sender_username,
            sender_room_nickname=sender_room_nickname,
            sender_global_nickname=sender_global_nickname,
            sender_room_nickname_is_explicit=bool(
                live_room_nickname or stored_room_nickname
            ),
        )

    def _backfill(self, store: CollectorStore) -> None:
        db = self.bot.database_service
        configured_limit = self.plugin_config.backfill_limit
        if configured_limit == 0:
            return
        previous_full_backfill = bool(store.get_meta("backfill_completed_at", 0))
        with self._batch_enrichment():
            self._backfill_rooms(store, db, configured_limit, previous_full_backfill)

    def _backfill_rooms(
        self,
        store: CollectorStore,
        db: Any,
        configured_limit: int | None,
        previous_full_backfill: bool,
    ) -> None:
        for room_username in self._target_room_usernames():
            latest_mirrored_at = (
                store.latest_message_created_at(room_username)
                if previous_full_backfill and (configured_limit is None or configured_limit < 0)
                else 0
            )
            created_after = (
                max(0, latest_mirrored_at - BACKFILL_OVERLAP_SECONDS)
                if latest_mirrored_at
                else None
            )
            rows = get_backfill_rows(
                db,
                room_username,
                configured_limit,
                created_after=created_after,
            )
            self.logger.info(
                "群统计历史读取完成: room=%s mode=%s since=%s count=%s",
                room_username,
                (
                    "incremental"
                    if created_after is not None
                    else "all" if configured_limit is None or configured_limit < 0
                    else configured_limit
                ),
                created_after or 0,
                len(rows),
            )
            rows.reverse()
            table_name = f"Msg_{hashlib.md5(room_username.encode()).hexdigest()}"
            for index, row in enumerate(rows, start=1):
                message = self.bot.message_factory_service.create_message((table_name, row))
                snapshot = (
                    self._snapshot_message(
                        message,
                        room_username_override=room_username,
                    )
                    if message
                    else None
                )
                if snapshot:
                    self._store_message(store, snapshot)
                if index % 1000 == 0:
                    self.logger.info(
                        "群统计历史回填进度: room=%s %s/%s",
                        room_username,
                        index,
                        len(rows),
                    )
            self.logger.info("群统计历史回填完成: room=%s count=%s", room_username, len(rows))

    def _backfill_native_relays(self, store: CollectorStore) -> None:
        """Recover relay app messages ignored by older upstream factories."""
        db = self.bot.database_service
        getter = getattr(db, "get_messages_by_username_types", None)
        if not callable(getter):
            return
        for room_username in self._target_room_usernames():
            meta_key = f"{NATIVE_RELAY_BACKFILL_META_PREFIX}{room_username}"
            watermark = int(store.get_meta(meta_key, 0) or 0)
            created_after = max(0, watermark - BACKFILL_OVERLAP_SECONDS) if watermark else None
            try:
                rows = getter(
                    room_username,
                    (NATIVE_RELAY_LOCAL_TYPE,),
                    start_timestamp=created_after,
                    order="asc",
                    limit=None,
                )
                table_name = f"Msg_{hashlib.md5(room_username.encode()).hexdigest()}"
                stored = 0
                newest = watermark
                for row in rows:
                    newest = max(newest, int(row[5] or 0))
                    message = self.bot.message_factory_service.create_message((table_name, row))
                    snapshot = (
                        self._snapshot_message(message, room_username_override=room_username)
                        if message
                        else None
                    )
                    if snapshot and snapshot.content.startswith("#接龙"):
                        self._store_message(store, snapshot)
                        stored += 1
                # Mark a completed empty scan too, otherwise an empty room
                # repeats the full native-table scan on every restart.
                store.set_meta(meta_key, max(newest, int(time.time())))
                self.logger.info(
                    "原生接龙历史回填完成: room=%s since=%s found=%s stored=%s",
                    room_username,
                    created_after or 0,
                    len(rows),
                    stored,
                )
            except Exception:
                # Keep the old watermark so the room is retried next startup.
                self.logger.error("原生接龙历史回填失败: %s", room_username, exc_info=True)

    def _recall_snapshot(self, snapshot: MessageSnapshot) -> RecallSnapshot | None:
        if snapshot.local_type != MessageType.System:
            return None
        parsed = parse_recall(snapshot.raw_content) or parse_recall(snapshot.content)
        if not parsed:
            return None
        return RecallSnapshot(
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

    def _store_message(
        self,
        store: CollectorStore,
        snapshot: MessageSnapshot,
    ) -> dict[str, str] | None:
        snapshot = self._enrich_message_sender(store, snapshot)
        recall = self._recall_snapshot(snapshot)
        existing = store.message_state(snapshot.room_username, snapshot.message_key)
        in_place_rewrite = bool(
            recall
            and existing
            and int(existing["local_type"]) != int(MessageType.System)
        )
        # Linux WeChat rewrites the original row to local_type=10000 on recall.
        # Preserve the original text in our mirror and invalidate it exactly;
        # overwriting first would erase the message and force a weaker heuristic.
        if not in_place_rewrite:
            store.upsert_message(snapshot)
        if not recall:
            return None
        result = store.record_recall(
            recall,
            exact_message_key=snapshot.message_key if in_place_rewrite else "",
        )
        if result.get("changed") == "1":
            self.logger.info(
                "检测到撤回: room=%s actor=%s matched=%s method=%s confidence=%s",
                snapshot.room_username,
                recall.actor_display_name,
                result.get("matched_message_key", ""),
                result.get("match_method", ""),
                result.get("match_confidence", ""),
            )
        return result

    def _reload_source_sender(
        self,
        store: CollectorStore,
        snapshot: MessageSnapshot,
    ) -> MessageSnapshot | None:
        """Reload one source row, but copy back sender fields only."""
        if not snapshot.server_id or snapshot.server_id == "0":
            return None
        db = self.bot.database_service
        table_name = f"Msg_{hashlib.md5(snapshot.room_username.encode()).hexdigest()}"
        for db_path in db.get_db_path_by_username(snapshot.room_username):
            row = db.get_message_by_server_id(
                snapshot.server_id,
                db_path,
                snapshot.room_username,
            )
            if not row:
                continue
            message = self.bot.message_factory_service.create_message((table_name, row))
            source_snapshot = (
                self._snapshot_message(
                    message,
                    room_username_override=snapshot.room_username,
                    room_display_name_override=snapshot.room_display_name,
                )
                if message
                else None
            )
            if not source_snapshot:
                continue
            enriched = self._enrich_message_sender(store, source_snapshot)
            if not enriched.sender_username:
                continue
            # A source row may have been rewritten to a recall system message.
            # Keep the mirror's original type and text; this pass repairs only
            # identity fields and therefore cannot resurrect or erase content.
            return replace(
                snapshot,
                room_display_name=enriched.room_display_name,
                sender_username=enriched.sender_username,
                sender_room_nickname=enriched.sender_room_nickname,
                sender_global_nickname=enriched.sender_global_nickname,
                sender_room_nickname_is_explicit=(
                    enriched.sender_room_nickname_is_explicit
                ),
            )
        return None

    def _reconcile_senders_if_due(
        self,
        store: CollectorStore,
        *,
        force: bool = False,
    ) -> None:
        """Repair old rows collected while the upstream contact cache was stale."""
        if not self._database_ready():
            return
        now = time.time()
        if not force and now - self._last_sender_reconcile < max(
            1,
            int(self.plugin_config.sender_reconcile_seconds),
        ):
            return
        self._last_sender_reconcile = now
        try:
            snapshots = store.incomplete_sender_snapshots(
                limit=max(1, int(self.plugin_config.sender_reconcile_limit))
            )
        except Exception:
            self.logger.error("发送者信息重查读取失败", exc_info=True)
            return
        repaired = 0
        with self._batch_enrichment():
            for snapshot in snapshots:
                try:
                    enriched = self._enrich_message_sender(store, snapshot)
                    if not (enriched.sender_username and enriched.sender_room_nickname):
                        enriched = self._reload_source_sender(store, snapshot) or enriched
                    if not (enriched.sender_username and enriched.sender_room_nickname):
                        continue
                    if (
                        enriched.sender_username == snapshot.sender_username
                        and enriched.sender_room_nickname == snapshot.sender_room_nickname
                        and enriched.sender_global_nickname == snapshot.sender_global_nickname
                    ):
                        continue
                    store.upsert_message(enriched)
                    repaired += 1
                except Exception:
                    self.logger.error(
                        "单条发送者信息重查失败: room=%s message=%s",
                        snapshot.room_username,
                        snapshot.message_key,
                        exc_info=True,
                    )
        if snapshots:
            unresolved = len(snapshots) - repaired
            self.logger.info(
                "发送者信息重查完成: scanned=%s repaired=%s unresolved=%s",
                len(snapshots),
                repaired,
                unresolved,
            )
            store.set_meta(
                "sender_reconcile_last_result",
                {
                    "scanned": len(snapshots),
                    "repaired": repaired,
                    "unresolved": unresolved,
                    "completed_at": int(time.time()),
                },
            )

    def _reconcile_recalls_if_due(
        self,
        store: CollectorStore,
        *,
        force: bool = False,
    ) -> None:
        if not self._database_ready():
            return
        now = time.time()
        recall_due = force or now - self._last_recall_reconcile >= max(
            1,
            int(self.plugin_config.recall_reconcile_seconds),
        )
        scoring_due = force or now - self._last_scoring_reconcile >= max(
            1,
            int(self.plugin_config.scoring_reconcile_seconds),
        )
        if not recall_due and not scoring_due:
            return
        if recall_due:
            self._last_recall_reconcile = now
        if scoring_due:
            self._last_scoring_reconcile = now
        db = self.bot.database_service
        changed = 0
        for room_username in self._target_room_usernames():
            table_name = f"Msg_{hashlib.md5(room_username.encode()).hexdigest()}"
            if recall_due:
                recent_rows = db.get_messages_by_username(
                    room_username,
                    count=max(1, int(self.plugin_config.recall_reconcile_limit)),
                    order="desc",
                )
                for row in recent_rows:
                    if len(row) < 3 or int(row[2] or 0) != int(MessageType.System):
                        continue
                    message = self.bot.message_factory_service.create_message((table_name, row))
                    snapshot = (
                        self._snapshot_message(
                            message,
                            room_username_override=room_username,
                        )
                        if message
                        else None
                    )
                    if snapshot and self._recall_snapshot(snapshot):
                        result = self._store_message(store, snapshot)
                        changed += int(bool(result and result.get("changed") == "1"))

            # A reconnect may expose an old score row that WeChat rewrote while
            # this bot was offline. Check tracked scoring IDs directly so the
            # result does not depend on that row still being in the recent tail.
            if scoring_due:
                tracked_ids = store.valid_scoring_server_ids(
                    room_username,
                    created_after=(
                        None
                        if force
                        else int(now) - max(
                            1,
                            int(self.plugin_config.scoring_reconcile_window_seconds),
                        )
                    ),
                    limit=(
                        None
                        if force
                        else max(1, int(self.plugin_config.scoring_reconcile_limit))
                    ),
                )
                _, score_changed = self._deep_reconcile_scoring_ids(
                    store,
                    room_username,
                    tracked_ids,
                )
                changed += score_changed
        if changed:
            self.logger.info("撤回状态重查完成: updated=%s", changed)
