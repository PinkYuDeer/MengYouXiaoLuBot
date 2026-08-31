from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable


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
    def __init__(self, path: str | Path, recall_match_window_seconds: int = 300):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.recall_match_window_seconds = max(1, int(recall_match_window_seconds))
        self.connection = sqlite3.connect(self.path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("pragma journal_mode = wal")
        self.connection.execute("pragma synchronous = normal")
        self._create_schema()

    def close(self) -> None:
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
                primary key (room_username, member_username)
            );
            create index if not exists idx_group_members_room_name
                on group_members(room_username, room_nickname);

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
        self._ensure_column(
            "messages",
            "sender_room_nickname_is_explicit",
            "integer not null default 0",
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
            self.connection.execute(
                "update group_members set active = 0 where room_username = ?",
                (group.room_username,),
            )
            self.connection.executemany(
                """
                insert into group_members (
                    room_username, member_username, room_nickname, global_nickname,
                    remark, alias, avatar_url, member_state, active, first_seen_at, last_seen_at
                ) values (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                on conflict(room_username, member_username) do update set
                    room_nickname=excluded.room_nickname,
                    global_nickname=excluded.global_nickname,
                    remark=excluded.remark,
                    alias=excluded.alias,
                    avatar_url=excluded.avatar_url,
                    member_state=excluded.member_state,
                    active=1,
                    last_seen_at=excluded.last_seen_at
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
        return len(members)

    def upsert_message(self, message: MessageSnapshot) -> None:
        with self.connection:
            self.connection.execute(
                """
                insert into messages (
                    room_username, message_key, room_display_name, local_id, server_id,
                    local_type, sort_seq, sender_username, sender_room_nickname,
                    sender_global_nickname, sender_room_nickname_is_explicit,
                    content, raw_content, created_at, collected_at
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                on conflict(room_username, message_key) do update set
                    room_display_name=excluded.room_display_name,
                    local_id=excluded.local_id,
                    server_id=excluded.server_id,
                    local_type=excluded.local_type,
                    sort_seq=excluded.sort_seq,
                    sender_username=excluded.sender_username,
                    sender_room_nickname=excluded.sender_room_nickname,
                    sender_global_nickname=excluded.sender_global_nickname,
                    sender_room_nickname_is_explicit=excluded.sender_room_nickname_is_explicit,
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
                    message.content,
                    message.raw_content,
                    message.created_at,
                    int(time.time()),
                ),
            )

    def record_recall(self, recall: RecallSnapshot) -> dict[str, str]:
        existing = self.connection.execute(
            "select matched_message_key, match_method, match_confidence from recall_events "
            "where room_username = ? and event_key = ?",
            (recall.room_username, recall.event_key),
        ).fetchone()
        if existing:
            return dict(existing)

        matched_key = ""
        match_method = ""
        confidence = "unmatched"

        for server_id in recall.target_server_ids:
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
            self.connection.execute(
                """
                insert into recall_events (
                    room_username, event_key, event_server_id, event_local_id,
                    actor_display_name, content, target_server_ids_json, raw_xml,
                    occurred_at, collected_at, matched_message_key, match_method,
                    match_confidence
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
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
