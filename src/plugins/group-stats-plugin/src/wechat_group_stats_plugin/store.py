from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable


# Host processes queue date-range recall checks here. Keeping this small
# request queue in its own file leaves group_stats.db with a single writer:
# this collector. The host copy of this name lives in recall_sync.py.
RECALL_REQUEST_DATABASE_NAME = "recall_reconcile_requests.db"


@dataclass(frozen=True)
class GroupSnapshot:
    room_username: str
    display_name: str
    owner_username: str
    room_capacity: int
    synced_at: int


@dataclass(frozen=True)
class MemberSnapshot:
    room_username: str
    member_username: str
    room_nickname: str
    global_nickname: str
    remark: str
    alias: str
    avatar_url: str
    member_state: int


@dataclass(frozen=True)
class MessageSnapshot:
    room_username: str
    room_display_name: str
    local_id: int
    server_id: str
    local_type: int
    sort_seq: int
    sender_username: str
    sender_room_nickname: str
    sender_global_nickname: str
    content: str
    raw_content: str
    created_at: int
    sender_room_nickname_is_explicit: bool = False
    # Transient source metadata used by the collector to resolve a sender
    # directly from the live WeChat databases. It is intentionally not stored
    # in the mirror schema: Name2Id row IDs are local to one message database.
    real_sender_id: int = 0
    message_db_path: str = ""
    # Outbound bot messages are mirrored too. Keeping this bit lets host-side
    # delivery verification distinguish a real RPA send from matching text
    # written by an ordinary group member.  It stays last to preserve the
    # positional construction used by older collector tests and integrations.
    is_self_sent: bool = False

    @property
    def message_key(self) -> str:
        return self.server_id if self.server_id and self.server_id != "0" else f"local:{self.local_id}"


@dataclass(frozen=True)
class RecallSnapshot:
    room_username: str
    event_key: str
    event_server_id: str
    event_local_id: int
    actor_display_name: str
    content: str
    target_server_ids: tuple[str, ...]
    raw_xml: str
    occurred_at: int


class CollectorStore:
    MEMBER_LEAVE_CONFIRMATIONS = 2

    def __init__(self, path: str | Path, recall_match_window_seconds: int = 300):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.recall_match_window_seconds = max(1, int(recall_match_window_seconds))
        self.connection = sqlite3.connect(self.path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("pragma journal_mode = wal")
        self.connection.execute("pragma synchronous = normal")
        self.request_connection = sqlite3.connect(
            self.path.with_name(RECALL_REQUEST_DATABASE_NAME), timeout=30,
        )
        self.request_connection.row_factory = sqlite3.Row
        self.request_connection.execute("pragma journal_mode = wal")
        self._create_schema()

    def close(self) -> None:
        self.request_connection.close()
        self.connection.close()

    def _create_schema(self) -> None:
        self.connection.executescript(
            """
            create table if not exists groups (
                room_username text primary key,
                display_name text not null,
                owner_username text not null default '',
                room_capacity integer not null default 0,
                member_count integer not null default 0,
                synced_at integer not null
            );

            create table if not exists group_members (
                room_username text not null,
                member_username text not null,
                room_nickname text not null default '',
                global_nickname text not null default '',
                remark text not null default '',
                alias text not null default '',
                avatar_url text not null default '',
                member_state integer not null default 0,
                active integer not null default 1,
                first_seen_at integer not null,
                last_seen_at integer not null,
                missing_since_at integer,
                missing_sync_count integer not null default 0,
                left_at integer,
                primary key (room_username, member_username)
            );
            create index if not exists idx_group_members_room_name
                on group_members(room_username, room_nickname);

            create table if not exists member_events (
                event_key text primary key,
                room_username text not null,
                member_username text not null,
                event_type text not null,
                room_nickname text not null default '',
                global_nickname text not null default '',
                previous_room_nickname text not null default '',
                previous_global_nickname text not null default '',
                last_seen_at integer,
                occurred_at integer not null,
                detected_at integer not null,
                source text not null default 'roster_diff'
            );
            create index if not exists idx_member_events_room_time
                on member_events(room_username, occurred_at);
            create index if not exists idx_member_events_member_time
                on member_events(room_username, member_username, occurred_at);

            create table if not exists messages (
                room_username text not null,
                message_key text not null,
                room_display_name text not null default '',
                local_id integer not null default 0,
                server_id text not null default '',
                local_type integer not null,
                sort_seq integer not null default 0,
                sender_username text not null default '',
                sender_room_nickname text not null default '',
                sender_global_nickname text not null default '',
                sender_room_nickname_is_explicit integer not null default 0,
                is_self_sent integer not null default 0,
                content text not null default '',
                raw_content text not null default '',
                created_at integer not null,
                collected_at integer not null,
                is_valid integer not null default 1,
                invalid_reason text not null default '',
                recalled_at integer,
                recall_event_key text not null default '',
                recall_actor_display_name text not null default '',
                recall_match_method text not null default '',
                primary key (room_username, message_key)
            );
            create index if not exists idx_messages_valid_time
                on messages(room_username, is_valid, created_at);
            create index if not exists idx_messages_sender_time
                on messages(room_username, sender_username, created_at);
            create index if not exists idx_messages_room_name_time
                on messages(room_username, sender_room_nickname, created_at);

            create table if not exists recall_events (
                room_username text not null,
                event_key text not null,
                event_server_id text not null default '',
                event_local_id integer not null default 0,
                actor_display_name text not null default '',
                content text not null default '',
                target_server_ids_json text not null default '[]',
                raw_xml text not null default '',
                occurred_at integer not null,
                collected_at integer not null,
                matched_message_key text not null default '',
                match_method text not null default '',
                match_confidence text not null default 'unmatched',
                primary key (room_username, event_key)
            );
            create index if not exists idx_recall_events_time
                on recall_events(room_username, occurred_at);

            create table if not exists collector_meta (
                key text primary key,
                value text not null,
                updated_at integer not null
            );
            """
        )
        self.request_connection.executescript(
            """
            create table if not exists recall_reconcile_requests (
                request_id text primary key,
                room_username text not null,
                start_at integer not null,
                end_at integer not null,
                requested_at integer not null,
                status text not null default 'pending',
                completed_at integer,
                checked_count integer not null default 0,
                changed_count integer not null default 0,
                error text not null default ''
            );
            create index if not exists idx_recall_reconcile_requests_status
                on recall_reconcile_requests(status, requested_at);
            """
        )
        self._ensure_column(
            "messages",
            "sender_room_nickname_is_explicit",
            "integer not null default 0",
        )
        self._ensure_column("messages", "is_self_sent", "integer not null default 0")
        self._ensure_column("group_members", "missing_since_at", "integer")
        self._ensure_column(
            "group_members",
            "missing_sync_count",
            "integer not null default 0",
        )
        self._ensure_column("group_members", "left_at", "integer")
        # Databases created by older collector versions already retain inactive
        # members. Seed one stable legacy event for each so the first report can
        # include existing departures without replaying them on every startup.
        self.connection.execute(
            """
            update group_members
            set left_at = coalesce(left_at, last_seen_at)
            where active = 0
            """
        )
        self.connection.execute(
            """
            insert or ignore into member_events (
                event_key, room_username, member_username, event_type,
                room_nickname, global_nickname, last_seen_at,
                occurred_at, detected_at, source
            )
            select
                'legacy-left:' || room_username || ':' || member_username,
                room_username, member_username, 'left', room_nickname,
                global_nickname, last_seen_at, last_seen_at,
                cast(strftime('%s', 'now') as integer), 'legacy_snapshot'
            from group_members
            where active = 0
              and not exists (
                  select 1 from member_events existing
                  where existing.room_username = group_members.room_username
                    and existing.member_username = group_members.member_username
                    and existing.event_type = 'left'
              )
            """
        )
        # The original schema retained each member's first_seen_at even though
        # it had no event table. Members first observed after a room's initial
        # snapshot can therefore be recovered as historical joins. The initial
        # snapshot itself remains a baseline because the true join dates are
        # unknowable.
        self.connection.execute(
            """
            insert or ignore into member_events (
                event_key, room_username, member_username, event_type,
                room_nickname, global_nickname, occurred_at, detected_at,
                source
            )
            select
                'legacy-joined:' || m.room_username || ':' || m.member_username,
                m.room_username, m.member_username, 'joined',
                m.room_nickname, m.global_nickname, m.first_seen_at,
                cast(strftime('%s', 'now') as integer), 'legacy_snapshot'
            from group_members m
            join (
                select room_username, min(first_seen_at) as baseline_at
                from group_members
                group by room_username
            ) baseline on baseline.room_username = m.room_username
            where m.first_seen_at > baseline.baseline_at
              and not exists (
                  select 1 from member_events existing
                  where existing.room_username = m.room_username
                    and existing.member_username = m.member_username
                    and existing.event_type = 'joined'
              )
            """
        )
        self.connection.commit()

    def _ensure_column(self, table: str, column: str, declaration: str) -> None:
        columns = {
            row["name"]
            for row in self.connection.execute(f"pragma table_info({table})")
        }
        if column not in columns:
            self.connection.execute(f"alter table {table} add column {column} {declaration}")

    def sync_group(self, group: GroupSnapshot, members: Iterable[MemberSnapshot]) -> int:
        members = list(members)
        now = group.synced_at
        with self.connection:
            had_group = self.connection.execute(
                "select 1 from groups where room_username = ?",
                (group.room_username,),
            ).fetchone() is not None
            previous = {
                str(row["member_username"]): row
                for row in self.connection.execute(
                    "select * from group_members where room_username = ?",
                    (group.room_username,),
                )
            }
            incoming = {member.member_username: member for member in members}
            self.connection.execute(
                """
                insert into groups (
                    room_username, display_name, owner_username, room_capacity, member_count, synced_at
                ) values (?, ?, ?, ?, ?, ?)
                on conflict(room_username) do update set
                    display_name=excluded.display_name,
                    owner_username=excluded.owner_username,
                    room_capacity=excluded.room_capacity,
                    member_count=excluded.member_count,
                    synced_at=excluded.synced_at
                """,
                (
                    group.room_username,
                    group.display_name,
                    group.owner_username,
                    group.room_capacity,
                    len(members),
                    now,
                ),
            )

            for member in members:
                old = previous.get(member.member_username)
                if old is None and had_group:
                    self._record_member_event(
                        group.room_username,
                        member,
                        "joined",
                        occurred_at=now,
                        detected_at=now,
                    )
                elif old is not None and not int(old["active"]):
                    self._record_member_event(
                        group.room_username,
                        member,
                        "rejoined",
                        occurred_at=now,
                        detected_at=now,
                        previous_room_nickname=str(old["room_nickname"] or ""),
                        previous_global_nickname=str(old["global_nickname"] or ""),
                        last_seen_at=int(old["last_seen_at"]),
                    )
                elif old is not None and self._member_name_changed(old, member):
                    self._record_member_event(
                        group.room_username,
                        member,
                        "renamed",
                        occurred_at=now,
                        detected_at=now,
                        previous_room_nickname=str(old["room_nickname"] or ""),
                        previous_global_nickname=str(old["global_nickname"] or ""),
                        last_seen_at=int(old["last_seen_at"]),
                    )

            self.connection.executemany(
                """
                insert into group_members (
                    room_username, member_username, room_nickname, global_nickname,
                    remark, alias, avatar_url, member_state, active, first_seen_at,
                    last_seen_at, missing_since_at, missing_sync_count, left_at
                ) values (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, null, 0, null)
                on conflict(room_username, member_username) do update set
                    room_nickname=excluded.room_nickname,
                    global_nickname=excluded.global_nickname,
                    remark=excluded.remark,
                    alias=excluded.alias,
                    avatar_url=excluded.avatar_url,
                    member_state=excluded.member_state,
                    active=1,
                    last_seen_at=excluded.last_seen_at,
                    missing_since_at=null,
                    missing_sync_count=0,
                    left_at=null
                """,
                [
                    (
                        member.room_username,
                        member.member_username,
                        member.room_nickname,
                        member.global_nickname,
                        member.remark,
                        member.alias,
                        member.avatar_url,
                        member.member_state,
                        now,
                        now,
                    )
                    for member in members
                ],
            )
            for member_username, old in previous.items():
                if member_username in incoming or not int(old["active"]):
                    continue
                missing_since_at = int(old["missing_since_at"] or now)
                missing_sync_count = int(old["missing_sync_count"] or 0) + 1
                if missing_sync_count < self.MEMBER_LEAVE_CONFIRMATIONS:
                    self.connection.execute(
                        """
                        update group_members
                        set missing_since_at = ?, missing_sync_count = ?
                        where room_username = ? and member_username = ?
                        """,
                        (
                            missing_since_at,
                            missing_sync_count,
                            group.room_username,
                            member_username,
                        ),
                    )
                    continue
                self.connection.execute(
                    """
                    update group_members
                    set active = 0, missing_since_at = ?,
                        missing_sync_count = ?, left_at = ?
                    where room_username = ? and member_username = ?
                    """,
                    (
                        missing_since_at,
                        missing_sync_count,
                        missing_since_at,
                        group.room_username,
                        member_username,
                    ),
                )
                self._record_member_event(
                    group.room_username,
                    MemberSnapshot(
                        room_username=group.room_username,
                        member_username=member_username,
                        room_nickname=str(old["room_nickname"] or ""),
                        global_nickname=str(old["global_nickname"] or ""),
                        remark=str(old["remark"] or ""),
                        alias=str(old["alias"] or ""),
                        avatar_url=str(old["avatar_url"] or ""),
                        member_state=int(old["member_state"] or 0),
                    ),
                    "left",
                    occurred_at=missing_since_at,
                    detected_at=now,
                    last_seen_at=int(old["last_seen_at"]),
                )
            # A new member can send before WeChat's room protobuf is visible
            # to the collector. Those messages initially use a global-name
            # fallback. Once an explicit room nickname appears, upgrade the
            # already mirrored rows without rewriting names captured explicitly
            # at send time.
            self.connection.executemany(
                """
                update messages set
                    sender_room_nickname = ?,
                    sender_global_nickname = case
                        when ? != '' then ? else sender_global_nickname
                    end,
                    sender_room_nickname_is_explicit = 1
                where room_username = ? and sender_username = ?
                  and sender_room_nickname_is_explicit = 0
                  and ? != ''
                """,
                [
                    (
                        member.room_nickname,
                        member.global_nickname,
                        member.global_nickname,
                        member.room_username,
                        member.member_username,
                        member.room_nickname,
                    )
                    for member in members
                ],
            )
        return len(members)

    @staticmethod
    def _member_name_changed(old: sqlite3.Row, member: MemberSnapshot) -> bool:
        old_room = str(old["room_nickname"] or "").strip()
        new_room = member.room_nickname.strip()
        old_global = str(old["global_nickname"] or "").strip()
        new_global = member.global_nickname.strip()
        # Empty -> populated usually means the live contact row became
        # available, not that the member actually renamed themselves.
        room_changed = bool(old_room and new_room and old_room != new_room)
        global_changed = bool(old_global and new_global and old_global != new_global)
        return room_changed or global_changed

    def _record_member_event(
        self,
        room_username: str,
        member: MemberSnapshot,
        event_type: str,
        *,
        occurred_at: int,
        detected_at: int,
        previous_room_nickname: str = "",
        previous_global_nickname: str = "",
        last_seen_at: int | None = None,
        source: str = "roster_diff",
    ) -> None:
        event_key = (
            f"{source}:{event_type}:{room_username}:"
            f"{member.member_username}:{detected_at}"
        )
        self.connection.execute(
            """
            insert or ignore into member_events (
                event_key, room_username, member_username, event_type,
                room_nickname, global_nickname, previous_room_nickname,
                previous_global_nickname, last_seen_at, occurred_at,
                detected_at, source
            ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_key,
                room_username,
                member.member_username,
                event_type,
                member.room_nickname,
                member.global_nickname,
                previous_room_nickname,
                previous_global_nickname,
                last_seen_at,
                occurred_at,
                detected_at,
                source,
            ),
        )

    def upsert_message(self, message: MessageSnapshot) -> None:
        with self.connection:
            self.connection.execute(
                """
                insert into messages (
                    room_username, message_key, room_display_name, local_id, server_id,
                    local_type, sort_seq, sender_username, sender_room_nickname,
                    sender_global_nickname, sender_room_nickname_is_explicit,
                    is_self_sent, content, raw_content, created_at, collected_at
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                on conflict(room_username, message_key) do update set
                    room_display_name=excluded.room_display_name,
                    local_id=excluded.local_id,
                    server_id=excluded.server_id,
                    local_type=excluded.local_type,
                    sort_seq=excluded.sort_seq,
                    sender_username=case
                        when excluded.sender_username != '' then excluded.sender_username
                        else messages.sender_username
                    end,
                    sender_room_nickname=case
                        when excluded.sender_room_nickname != '' then excluded.sender_room_nickname
                        else messages.sender_room_nickname
                    end,
                    sender_global_nickname=case
                        when excluded.sender_global_nickname != '' then excluded.sender_global_nickname
                        else messages.sender_global_nickname
                    end,
                    sender_room_nickname_is_explicit=case
                        when excluded.sender_room_nickname != ''
                            then excluded.sender_room_nickname_is_explicit
                        else messages.sender_room_nickname_is_explicit
                    end,
                    is_self_sent=excluded.is_self_sent,
                    content=excluded.content,
                    raw_content=excluded.raw_content,
                    created_at=excluded.created_at
                """,
                (
                    message.room_username,
                    message.message_key,
                    message.room_display_name,
                    message.local_id,
                    message.server_id,
                    message.local_type,
                    message.sort_seq,
                    message.sender_username,
                    message.sender_room_nickname,
                    message.sender_global_nickname,
                    int(message.sender_room_nickname_is_explicit),
                    int(message.is_self_sent),
                    message.content,
                    message.raw_content,
                    message.created_at,
                    int(time.time()),
                ),
            )

    def incomplete_sender_snapshots(self, *, limit: int = 2000) -> list[MessageSnapshot]:
        """Return mirrored messages whose sender identity still needs repair."""
        rows = self.connection.execute(
            """
            select room_username, room_display_name, local_id, server_id,
                   local_type, sort_seq, sender_username, sender_room_nickname,
                   sender_global_nickname, sender_room_nickname_is_explicit,
                   is_self_sent, content, raw_content, created_at
            from messages
            where local_type != 10000
              and (sender_username = '' or sender_room_nickname = '')
            order by created_at desc, sort_seq desc
            limit ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [
            MessageSnapshot(
                room_username=str(row["room_username"]),
                room_display_name=str(row["room_display_name"] or ""),
                local_id=int(row["local_id"] or 0),
                server_id=str(row["server_id"] or ""),
                local_type=int(row["local_type"] or 0),
                sort_seq=int(row["sort_seq"] or 0),
                sender_username=str(row["sender_username"] or ""),
                sender_room_nickname=str(row["sender_room_nickname"] or ""),
                sender_global_nickname=str(row["sender_global_nickname"] or ""),
                sender_room_nickname_is_explicit=bool(
                    row["sender_room_nickname_is_explicit"]
                ),
                is_self_sent=bool(row["is_self_sent"]),
                content=str(row["content"] or ""),
                raw_content=str(row["raw_content"] or ""),
                created_at=int(row["created_at"] or 0),
            )
            for row in rows
        ]

    def member_sender_details(
        self,
        room_username: str,
        member_username: str,
    ) -> tuple[str, str] | None:
        """Return the latest known explicit room nickname and global nickname."""
        row = self.connection.execute(
            """
            select room_nickname, global_nickname
            from group_members
            where room_username = ? and member_username = ?
            order by active desc, last_seen_at desc
            limit 1
            """,
            (room_username, member_username),
        ).fetchone()
        if not row:
            return None
        return str(row["room_nickname"] or ""), str(row["global_nickname"] or "")

    def message_state(self, room_username: str, message_key: str) -> sqlite3.Row | None:
        return self.connection.execute(
            """
            select message_key, server_id, local_type, is_valid, invalid_reason
            from messages where room_username = ? and message_key = ?
            """,
            (room_username, message_key),
        ).fetchone()

    def latest_message_created_at(self, room_username: str) -> int:
        row = self.connection.execute(
            "select coalesce(max(created_at), 0) from messages where room_username = ?",
            (room_username,),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def valid_scoring_server_ids(
        self,
        room_username: str,
        *,
        marker: str | None = None,
        created_after: int | None = None,
        created_before: int | None = None,
        limit: int | None = 2000,
    ) -> tuple[str, ...]:
        """Return score-message IDs that need deep recall reconciliation.

        Linux WeChat can rewrite an existing message row into a recall system
        row without allocating a new local_id.  These IDs let the collector
        check old scoring messages directly after a reconnect instead of
        rescanning the room's entire history.
        """
        markers = (marker,) if marker is not None else ("566925", "萌友小鹿机器人")
        marker_clause = " or ".join("content like ? or raw_content like ?" for _ in markers)
        marker_values = tuple(value for name in markers for value in (f"%{name}%", f"%{name}%"))
        period_clause = ""
        period_values: tuple[int, ...] = ()
        if created_after is not None:
            period_clause += " and created_at >= ?"
            period_values += (int(created_after),)
        if created_before is not None:
            period_clause += " and created_at < ?"
            period_values += (int(created_before),)
        limit_clause = ""
        limit_values: tuple[int, ...] = ()
        if limit is not None:
            limit_clause = " limit ?"
            limit_values = (max(1, int(limit)),)
        rows = self.connection.execute(
            f"""
            select server_id from messages
            where room_username = ? and is_valid = 1 and local_type in (1, 2)
              and server_id != '' and server_id != '0'
              and ({marker_clause})
              {period_clause}
            order by created_at desc{limit_clause}
            """,
            (room_username, *marker_values, *period_values, *limit_values),
        ).fetchall()
        return tuple(str(row["server_id"]) for row in rows)

    def pending_recall_reconcile_requests(self, limit: int = 20) -> tuple[sqlite3.Row, ...]:
        rows = self.request_connection.execute(
            """
            select request_id, room_username, start_at, end_at
            from recall_reconcile_requests
            where status = 'pending'
            order by requested_at, request_id
            limit ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return tuple(rows)

    def finish_recall_reconcile_request(
        self,
        request_id: str,
        *,
        checked_count: int,
        changed_count: int,
        error: str = "",
    ) -> None:
        with self.request_connection:
            self.request_connection.execute(
                """
                update recall_reconcile_requests set
                    status = ?, completed_at = ?, checked_count = ?,
                    changed_count = ?, error = ?
                where request_id = ?
                """,
                (
                    "failed" if error else "completed",
                    int(time.time()),
                    max(0, int(checked_count)),
                    max(0, int(changed_count)),
                    error,
                    request_id,
                ),
            )

    def record_recall(
        self,
        recall: RecallSnapshot,
        *,
        exact_message_key: str = "",
        exact_match_method: str = "in_place_rewrite",
    ) -> dict[str, str]:
        existing = self.connection.execute(
            "select matched_message_key, match_method, match_confidence from recall_events "
            "where room_username = ? and event_key = ?",
            (recall.room_username, recall.event_key),
        ).fetchone()
        if existing and existing["matched_message_key"]:
            return {**dict(existing), "changed": "0"}

        matched_key = ""
        match_method = ""
        confidence = "unmatched"

        if exact_message_key:
            row = self.connection.execute(
                """
                select message_key from messages
                where room_username = ? and message_key = ?
                limit 1
                """,
                (recall.room_username, exact_message_key),
            ).fetchone()
            if row:
                matched_key = str(row["message_key"])
                match_method = exact_match_method
                confidence = "exact"

        for server_id in (() if matched_key else recall.target_server_ids):
            row = self.connection.execute(
                """
                select message_key from messages
                where room_username = ? and server_id = ? and local_type != 10000 and is_valid = 1
                order by created_at desc limit 1
                """,
                (recall.room_username, server_id),
            ).fetchone()
            if row:
                matched_key = row["message_key"]
                match_method = "server_id"
                confidence = "exact"
                break

        if not matched_key and recall.actor_display_name:
            member_rows = self.connection.execute(
                """
                select member_username from group_members
                where room_username = ? and active = 1 and (
                    room_nickname = ? or global_nickname = ? or remark = ?
                )
                """,
                (
                    recall.room_username,
                    recall.actor_display_name,
                    recall.actor_display_name,
                    recall.actor_display_name,
                ),
            ).fetchall()
            usernames = sorted({row["member_username"] for row in member_rows})
            lower_bound = recall.occurred_at - self.recall_match_window_seconds
            if len(usernames) == 1:
                row = self.connection.execute(
                    """
                    select message_key from messages
                    where room_username = ? and sender_username = ? and local_type != 10000
                      and is_valid = 1 and created_at between ? and ?
                    order by created_at desc, sort_seq desc limit 1
                    """,
                    (recall.room_username, usernames[0], lower_bound, recall.occurred_at),
                ).fetchone()
                if row:
                    matched_key = row["message_key"]
                    match_method = "unique_actor_latest"
                    confidence = "heuristic"
            if not matched_key:
                rows = self.connection.execute(
                    """
                    select message_key from messages
                    where room_username = ? and sender_room_nickname = ? and local_type != 10000
                      and is_valid = 1 and created_at between ? and ?
                    order by created_at desc, sort_seq desc limit 2
                    """,
                    (recall.room_username, recall.actor_display_name, lower_bound, recall.occurred_at),
                ).fetchall()
                if len(rows) == 1:
                    matched_key = rows[0]["message_key"]
                    match_method = "room_nickname_only_candidate"
                    confidence = "heuristic"

        with self.connection:
            if matched_key:
                self.connection.execute(
                    """
                    update messages set
                        is_valid = 0,
                        invalid_reason = 'recalled',
                        recalled_at = ?,
                        recall_event_key = ?,
                        recall_actor_display_name = ?,
                        recall_match_method = ?
                    where room_username = ? and message_key = ?
                    """,
                    (
                        recall.occurred_at,
                        recall.event_key,
                        recall.actor_display_name,
                        match_method,
                        recall.room_username,
                        matched_key,
                    ),
                )
            # Host readers follow recall_events by rowid. An event first stored
            # unmatched has already been passed by that cursor, so a later
            # match must move it to a fresh, strictly greater rowid.
            rowid = None
            if existing is not None and matched_key:
                rowid = int(self.connection.execute(
                    "select coalesce(max(rowid), 0) + 1 from recall_events"
                ).fetchone()[0])
                self.connection.execute(
                    "delete from recall_events where room_username = ? and event_key = ?",
                    (recall.room_username, recall.event_key),
                )
            self.connection.execute(
                """
                insert into recall_events (
                    rowid, room_username, event_key, event_server_id, event_local_id,
                    actor_display_name, content, target_server_ids_json, raw_xml,
                    occurred_at, collected_at, matched_message_key, match_method,
                    match_confidence
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                on conflict(room_username, event_key) do update set
                    event_server_id=excluded.event_server_id,
                    event_local_id=excluded.event_local_id,
                    actor_display_name=excluded.actor_display_name,
                    content=excluded.content,
                    target_server_ids_json=excluded.target_server_ids_json,
                    raw_xml=excluded.raw_xml,
                    occurred_at=excluded.occurred_at,
                    collected_at=excluded.collected_at,
                    matched_message_key=excluded.matched_message_key,
                    match_method=excluded.match_method,
                    match_confidence=excluded.match_confidence
                """,
                (
                    rowid,
                    recall.room_username,
                    recall.event_key,
                    recall.event_server_id,
                    recall.event_local_id,
                    recall.actor_display_name,
                    recall.content,
                    json.dumps(recall.target_server_ids, ensure_ascii=False),
                    recall.raw_xml,
                    recall.occurred_at,
                    int(time.time()),
                    matched_key,
                    match_method,
                    confidence,
                ),
            )
        return {
            "matched_message_key": matched_key,
            "match_method": match_method,
            "match_confidence": confidence,
            "changed": "1" if not existing or matched_key else "0",
        }

    def set_meta(self, key: str, value: object) -> None:
        with self.connection:
            self.connection.execute(
                """
                insert into collector_meta(key, value, updated_at) values (?, ?, ?)
                on conflict(key) do update set value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), int(time.time())),
            )

    def get_meta(self, key: str, default: object = None) -> object:
        row = self.connection.execute(
            "select value from collector_meta where key = ?",
            (key,),
        ).fetchone()
        if not row:
            return default
        try:
            return json.loads(str(row[0]))
        except (TypeError, ValueError):
            return default

    def claim_meta_once(self, key: str, value: object) -> bool:
        """Persist an at-most-once claim without overwriting earlier state."""
        with self.connection:
            cursor = self.connection.execute(
                """
                insert or ignore into collector_meta(key, value, updated_at)
                values (?, ?, ?)
                """,
                (key, json.dumps(value, ensure_ascii=False), int(time.time())),
            )
        return cursor.rowcount == 1
