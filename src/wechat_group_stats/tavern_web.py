"""Independent, cookie-authenticated eight-player tavern rooms.

DEPRECATED: this website is a demo only. It is not part of production, is no
longer maintained, and must not be deployed or exposed publicly. Identity is a
self-declared BattleTag without real authentication.

This service uses only its own SQLite database. It neither opens the WeChat
collector database nor submits score reports; participants copy the final text.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import sqlite3
import sys
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE = ROOT / "data/web/tavern.db"
DEFAULT_STATIC_DIRECTORY = ROOT / "src/web"
SESSION_COOKIE = "tavern_session"
SESSION_SECONDS = 90 * 24 * 60 * 60
MAX_BODY_BYTES = 8 * 1024
DATABASE_APPLICATION_ID = 0x54415652  # TAVR; reject accidentally selected other DBs.
GROUPS = frozenset({"0", "1", "2", "3", "4", "6", "7"})
MODES = frozenset({"solo", "overlay", "doubles"})
ROOM_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ROOM_CODE_RE = re.compile(r"^[A-Z0-9]{6}$")
RANK_NAMES = tuple("一二三四五六七八")
BOT_MENTION = "@萌友小鹿机器人"
RESERVED_TITLE_SYNTAX = re.compile(
    r"队长|隊長|(?:积|计|记)分叠加日|周末积分车|八排内战车队|第[一二三四五六七八九十百0-9Xx]+名"
)


class TavernError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _clean_text(value: Any, label: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise TavernError(f"{label}必须是文字")
    value = unicodedata.normalize("NFKC", value)
    if any(
        unicodedata.category(character) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        for character in value
    ) or "@" in value:
        raise TavernError(f"{label}不能包含换行、控制字符或 @")
    value = value.strip()
    if not value or len(value) > maximum:
        raise TavernError(f"{label}长度须为 1 至 {maximum} 个字符")
    return value


def normalize_battletag(value: Any) -> str:
    value = _clean_text(value, "战网 ID", 64)
    parts = value.split("#")
    if (
        len(parts) != 2
        or not parts[0]
        or not parts[1]
        or not all("0" <= character <= "9" for character in parts[1])
        or any(character.isspace() for character in parts[0])
    ):
        raise TavernError("战网 ID 须为 名字#数字，名字中不能有空白")
    return value


def normalize_room_title(value: Any) -> str:
    value = _clean_text(value, "车次附言", 80)
    if RESERVED_TITLE_SYNTAX.search("".join(value.split())):
        raise TavernError("车次附言请用普通描述，不要包含“队长”、模板标题或“第X名”等报分保留语法")
    return value


def _group(value: Any, *, allow_all: bool = False) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or value not in GROUPS | ({"all"} if allow_all else set()):
        raise TavernError("请选择有效群组")
    return value


def _rank_order(room: Mapping[str, Any]) -> list[str]:
    players = [player["id"] for player in room["players"]]
    entities = [str(index) for index in range(4)] if room["mode"] == "doubles" else players
    eliminated = room["eliminations"]
    if (
        len(players) != 8
        or len(set(players)) != 8
        or len(eliminated) != len(entities) - 1
        or len(set(eliminated)) != len(eliminated)
        or any(entity not in entities for entity in eliminated)
    ):
        raise TavernError("结果尚未齐全，请先录入全部出局顺序", 409)
    winner = next(entity for entity in entities if entity not in eliminated)
    return [winner, *reversed(eliminated)]


def generate_result_text(room: Mapping[str, Any]) -> str:
    """Build a complete, copyable report from an immutable room snapshot."""
    order = _rank_order(room)
    tags = {player["id"]: player["battletag"] for player in room["players"]}
    title = f"{normalize_room_title(room['title'])} 车{room['code']}"
    if room["mode"] == "overlay":
        scores = {player_id: 8 - rank for rank, player_id in enumerate(order)}
        lines = [f"积分叠加日模板 {title} 队长 {room['captain_tag']}"]
        for team in room["teams"]:
            lines.append(f"{tags[team[0]]} {scores[team[0]]}  {tags[team[1]]} {scores[team[1]]}")
    elif room["mode"] == "doubles":
        lines = [f"八排双打 {title}", f"队长 {room['captain_tag']}"]
        for rank, team_index in enumerate(order):
            for player_id in room["teams"][int(team_index)]:
                lines.append(f"第{RANK_NAMES[rank]}名：{tags[player_id]}")
    else:
        lines = [f"八排内战 {title}", f"队长 {room['captain_tag']}"]
        lines.extend(f"第{RANK_NAMES[rank]}名：{tags[player_id]}" for rank, player_id in enumerate(order))
    return "\n".join([*lines, BOT_MENTION])


class RoomStore:
    """Short-lived SQLite connections and serialized, revision-checked writes."""

    def __init__(self, database: str | Path, *, clock: Callable[[], float] = time.time):
        self.database = Path(database).resolve()
        self.clock = clock
        if "wechat-ai" in {part.casefold() for part in self.database.parts}:
            raise ValueError("内战服务必须使用独立数据库，不能使用微信采集目录")
        self.database.parent.mkdir(parents=True, exist_ok=True)
        if self.database.exists() and self.database.stat().st_size:
            try:
                with self._connection(read_only=True) as connection:
                    application_id = connection.execute("PRAGMA application_id").fetchone()[0]
            except sqlite3.DatabaseError as error:
                raise ValueError("指定路径不是内战独立数据库") from error
            if application_id != DATABASE_APPLICATION_ID:
                raise ValueError("指定路径不是内战独立数据库；不会修改已有文件")
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(f"""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL UNIQUE,
                    battletag TEXT NOT NULL,
                    normalized_tag TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rooms (
                    id TEXT PRIMARY KEY,
                    code TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    group_name TEXT NOT NULL,
                    mode TEXT NOT NULL CHECK (mode IN ('solo', 'overlay', 'doubles')),
                    status TEXT NOT NULL CHECK (status IN ('waiting', 'playing', 'finished')),
                    captain_id TEXT NOT NULL,
                    captain_tag TEXT NOT NULL,
                    players TEXT NOT NULL,
                    teams TEXT NOT NULL,
                    eliminations TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK (revision > 0),
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    result_text TEXT
                );
                CREATE INDEX IF NOT EXISTS rooms_status_group ON rooms(status, group_name);
                CREATE TABLE IF NOT EXISTS seat_swap_requests (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    requester_id TEXT NOT NULL,
                    requester_tag TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    target_tag TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected', 'cancelled')),
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS seat_swap_room_status ON seat_swap_requests(room_id, status);
                PRAGMA application_id={DATABASE_APPLICATION_ID};
                PRAGMA user_version=1;
                COMMIT;
            """)

    @contextmanager
    def _connection(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        if read_only:
            connection = sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True, timeout=5)
        else:
            connection = sqlite3.connect(self.database, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.rollback()
                raise
            else:
                connection.commit()

    def _timestamp(self) -> str:
        return datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _token_hash(token: str | None) -> str | None:
        if not isinstance(token, str) or len(token) != 43 or any(
            not (character.isascii() and (character.isalnum() or character in "_-"))
            for character in token
        ):
            return None
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def _session(self, connection: sqlite3.Connection, token: str | None, *, required: bool = True) -> dict[str, str] | None:
        token_hash = self._token_hash(token)
        row = connection.execute(
            "SELECT id, battletag FROM sessions WHERE token_hash = ? AND expires_at > ?",
            (token_hash, int(self.clock())),
        ).fetchone() if token_hash else None
        if row is None:
            if required:
                raise TavernError("请先填写战网 ID", 401)
            return None
        return {"id": row["id"], "battletag": row["battletag"]}

    def session(self, token: str | None) -> dict[str, str] | None:
        with self._connection() as connection:
            return self._session(connection, token, required=False)

    @staticmethod
    def _room(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"], "code": row["code"], "title": row["title"],
            "group": row["group_name"], "mode": row["mode"], "status": row["status"],
            "captain_id": row["captain_id"], "captain_tag": row["captain_tag"],
            "players": json.loads(row["players"]), "teams": json.loads(row["teams"]),
            "eliminations": json.loads(row["eliminations"]), "revision": row["revision"],
            "created_at": row["created_at"], "started_at": row["started_at"],
            "finished_at": row["finished_at"], "result_text": row["result_text"], "swap_requests": [],
        }

    @staticmethod
    def _pending_swap_requests(connection: sqlite3.Connection, room_id: str, profile: Mapping[str, str] | None) -> list[dict[str, str]]:
        if not profile:
            return []
        rows = connection.execute(
            """SELECT id, requester_id, requester_tag, target_id, target_tag, created_at
               FROM seat_swap_requests
               WHERE room_id = ? AND status = 'pending'
               ORDER BY created_at, id""",
            (room_id,),
        )
        profile_tag = profile["battletag"].casefold()
        return [{
            "id": row["id"], "requester_id": row["requester_id"], "requester_tag": row["requester_tag"],
            "target_id": row["target_id"], "target_tag": row["target_tag"], "created_at": row["created_at"],
        } for row in rows if row["requester_id"] == profile["id"] or row["target_id"] == profile["id"]
        or row["requester_tag"].casefold() == profile_tag or row["target_tag"].casefold() == profile_tag]

    def _view(self, connection: sqlite3.Connection, room: dict[str, Any], profile: Mapping[str, str] | None) -> dict[str, Any]:
        room["swap_requests"] = self._pending_swap_requests(connection, room["id"], profile)
        return room

    @staticmethod
    def _player_index(room: Mapping[str, Any], profile: Mapping[str, str]) -> int | None:
        tag = profile["battletag"].casefold()
        return next((index for index, player in enumerate(room["players"])
                     if player["id"] == profile["id"] or player["battletag"].casefold() == tag), None)

    def _get_room(self, connection: sqlite3.Connection, room_id: str) -> dict[str, Any]:
        if not isinstance(room_id, str):
            raise TavernError("找不到这辆车", 404)
        lookup = room_id
        if len(room_id) == 32 and re.fullmatch(r"[0-9a-fA-F]{32}", room_id):
            query = "SELECT * FROM rooms WHERE id = ?"
        elif ROOM_CODE_RE.fullmatch(room_id.upper()):
            query = "SELECT * FROM rooms WHERE code = ?"
            lookup = room_id.upper()
        else:
            raise TavernError("找不到这辆车", 404)
        row = connection.execute(query, (lookup,)).fetchone()
        if row is None:
            raise TavernError("找不到这辆车", 404)
        return self._room(row)

    def _active_room(self, connection: sqlite3.Connection, profile: Mapping[str, str], *, match_tag: bool = False) -> dict[str, Any] | None:
        for row in connection.execute("SELECT * FROM rooms WHERE status != 'finished'"):
            room = self._room(row)
            if any(
                player["id"] == profile["id"]
                or (match_tag and player["battletag"].casefold() == profile["battletag"].casefold())
                for player in room["players"]
            ):
                return room
        return None

    def create_session(self, battletag: Any, token: str | None = None) -> tuple[dict[str, str], str]:
        battletag = normalize_battletag(battletag)
        with self._transaction() as connection:
            profile = self._session(connection, token, required=False)
            if profile is not None:
                if profile["battletag"] == battletag:
                    connection.execute(
                        "UPDATE sessions SET expires_at = ? WHERE id = ?",
                        (int(self.clock()) + SESSION_SECONDS, profile["id"]),
                    )
                    return profile, token  # type: ignore[return-value]
                if self._active_room(connection, profile):
                    raise TavernError("正在参赛车次中，先退车或完成赛事再更改身份", 409)
                connection.execute(
                    "UPDATE sessions SET battletag = ?, normalized_tag = ?, expires_at = ? WHERE id = ?",
                    (battletag, battletag.casefold(), int(self.clock()) + SESSION_SECONDS, profile["id"]),
                )
                return {"id": profile["id"], "battletag": battletag}, token  # type: ignore[return-value]
            token = secrets.token_urlsafe(32)
            profile = {"id": uuid.uuid4().hex, "battletag": battletag}
            connection.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
                (profile["id"], self._token_hash(token), battletag, battletag.casefold(),
                 int(self.clock()) + SESSION_SECONDS, self._timestamp()),
            )
            return profile, token

    def delete_session(self, token: str | None) -> None:
        with self._transaction() as connection:
            profile = self._session(connection, token, required=False)
            if profile is None:
                return
            room = self._active_room(connection, profile)
            if room:
                detail = "先取消或完成赛事" if room["captain_id"] == profile["id"] else "先退车或完成赛事"
                raise TavernError(f"你仍在未结束的车次中，请{detail}再退出身份", 409)
            connection.execute("DELETE FROM sessions WHERE id = ?", (profile["id"],))

    def list_rooms(self, *, history: bool = False, group: str = "all") -> list[dict[str, Any]]:
        group = _group(group, allow_all=True)
        where = "status = 'finished'" if history else "status IN ('waiting', 'playing')"
        params: tuple[str, ...] = ()
        if group != "all":
            where += " AND group_name = ?"
            params = (group,)
        with self._connection() as connection:
            rows = connection.execute(f"SELECT * FROM rooms WHERE {where} ORDER BY created_at DESC, id", params)
            return [self._room(row) for row in rows]

    def get_room(self, room_id: str, token: str | None = None) -> dict[str, Any]:
        with self._connection() as connection:
            profile = self._session(connection, token, required=False)
            return self._view(connection, self._get_room(connection, room_id), profile)

    def create_room(self, token: str | None, *, title: Any, group: Any, mode: Any) -> dict[str, Any]:
        title = normalize_room_title(title)
        group = _group(group)
        if not isinstance(mode, str) or mode not in MODES:
            raise TavernError("请选择有效比赛模式")
        if group == "3" and mode != "doubles":
            raise TavernError("3 群车次只能使用双打模式")
        with self._transaction() as connection:
            profile = self._session(connection, token)
            if self._active_room(connection, profile, match_tag=True):
                raise TavernError("你或相同战网 ID 已在未结束的车次中", 409)
            for _ in range(20):
                code = "".join(secrets.choice(ROOM_CODE_ALPHABET) for _ in range(6))
                if connection.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone() is None:
                    break
            else:
                raise TavernError("车次编号暂时不可用，请稍后重试", 503)
            room_id = uuid.uuid4().hex
            connection.execute(
                "INSERT INTO rooms VALUES (?, ?, ?, ?, ?, 'waiting', ?, ?, ?, '[]', '[]', 1, ?, NULL, NULL, NULL)",
                (room_id, code, title, group, mode, profile["id"], profile["battletag"],
                 json.dumps([profile], ensure_ascii=False), self._timestamp()),
            )
            return self._view(connection, self._get_room(connection, room_id), profile)

    @staticmethod
    def _require_captain(room: Mapping[str, Any], profile: Mapping[str, str], *, allow_same_identity: bool = False) -> None:
        same_identity = allow_same_identity and profile["battletag"].casefold() == room["captain_tag"].casefold()
        if profile["id"] != room["captain_id"] and not same_identity:
            raise TavernError("只有这辆车的队长可以执行此操作", 403)

    @staticmethod
    def _pairs(players: list[dict[str, str]], *, shuffle: bool = False) -> list[list[str]]:
        ids = [player["id"] for player in players]
        if shuffle:
            secrets.SystemRandom().shuffle(ids)
        return [ids[index:index + 2] for index in range(0, len(ids), 2)]

    def action(self, token: str | None, room_id: str, *, action: Any, revision: Any, target: Any = None, request_id: Any = None) -> dict[str, Any] | None:
        if not isinstance(action, str) or action not in {
            "join", "leave", "request_swap", "respond_swap", "cancel_swap", "kick",
            "start", "eliminate", "undo", "finish", "shuffle", "cancel",
        }:
            raise TavernError("无法识别这个车次操作")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            raise TavernError("车次版本号必须是正整数")
        with self._transaction() as connection:
            profile = self._session(connection, token)
            room = self._get_room(connection, room_id)
            if room["revision"] != revision:
                raise TavernError("车次刚刚有更新，请刷新后重试", 409)
            if room["status"] == "finished":
                raise TavernError("已结束的车次仅可查看", 409)
            if action in {"join", "leave", "request_swap", "respond_swap", "cancel_swap", "kick", "start", "shuffle", "cancel"} and room["status"] != "waiting":
                raise TavernError("比赛已经开始，不能再执行此操作", 409)
            if action in {"eliminate", "undo", "finish"} and room["status"] != "playing":
                raise TavernError("比赛尚未开始", 409)
            # Playing-room participation is collaborative: every seated player
            # may record or undo an elimination and confirm a completed game.
            if action not in {"join", "leave", "request_swap", "respond_swap", "cancel_swap", "eliminate", "undo", "finish"}:
                self._require_captain(room, profile, allow_same_identity=action in {"start", "shuffle", "cancel", "kick"})
            if action in {"eliminate", "undo", "finish"} and self._player_index(room, profile) is None:
                raise TavernError("只有已入座的玩家可以登记本局", 403)
            if action == "join":
                if any(player["id"] == profile["id"] or player["battletag"].casefold() == profile["battletag"].casefold() for player in room["players"]):
                    raise TavernError("你已经在这辆车中", 409)
                if len(room["players"]) >= 8:
                    raise TavernError("这辆车已经满员", 409)
                if self._active_room(connection, profile, match_tag=True):
                    raise TavernError("你或相同战网 ID 已在未结束的车次中", 409)
                room["players"].append(profile)
                room["teams"] = []
            elif action == "leave":
                member_index = self._player_index(room, profile)
                if member_index is None:
                    raise TavernError("你不在这辆车中", 409)
                if room["players"][member_index]["id"] == room["captain_id"]:
                    raise TavernError("队长不能退车；请取消车次或完成赛事", 409)
                leaving_id = room["players"][member_index]["id"]
                room["players"] = [player for player in room["players"] if player["id"] != leaving_id]
                room["teams"] = []
                connection.execute(
                    "DELETE FROM seat_swap_requests WHERE room_id = ? AND status = 'pending' AND (requester_id = ? OR target_id = ?)",
                    (room_id, leaving_id, leaving_id),
                )
            elif action == "request_swap":
                requester_index = self._player_index(room, profile)
                if requester_index is None:
                    raise TavernError("你不在这辆车中", 409)
                requester_player = room["players"][requester_index]
                if not isinstance(target, str) or target == requester_player["id"]:
                    raise TavernError("请选择另一位已入座伙伴")
                target_player = next((player for player in room["players"] if player["id"] == target), None)
                if target_player is None:
                    raise TavernError("请选择这辆车中的有效伙伴")
                if connection.execute(
                    "SELECT 1 FROM seat_swap_requests WHERE room_id = ? AND status = 'pending' AND (requester_id IN (?, ?) OR target_id IN (?, ?))",
                    (room_id, requester_player["id"], target, requester_player["id"], target),
                ).fetchone():
                    raise TavernError("你或这位伙伴已有待处理的换座请求", 409)
                connection.execute(
                    "INSERT INTO seat_swap_requests VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                    (uuid.uuid4().hex, room_id, requester_player["id"], requester_player["battletag"], target_player["id"], target_player["battletag"], self._timestamp()),
                )
            elif action == "respond_swap":
                if not isinstance(target, str) or target not in {"accept", "reject"}:
                    raise TavernError("换座请求的回应无效")
                if not isinstance(request_id, str) or not request_id:
                    raise TavernError("缺少换座请求")
                request = connection.execute(
                    "SELECT * FROM seat_swap_requests WHERE id = ? AND room_id = ? AND status = 'pending'",
                    (request_id, room_id),
                ).fetchone()
                if request is not None and request["target_id"] != profile["id"] and request["target_tag"].casefold() != profile["battletag"].casefold():
                    request = None
                if request is None:
                    raise TavernError("这条换座请求已失效，请刷新后重试", 409)
                if target == "accept":
                    requester_index = next((index for index, player in enumerate(room["players"]) if player["id"] == request["requester_id"]), None)
                    target_index = next((index for index, player in enumerate(room["players"]) if player["id"] == request["target_id"]), None)
                    if requester_index is None or target_index is None:
                        raise TavernError("换座伙伴已经离开这辆车", 409)
                    room["players"][requester_index], room["players"][target_index] = room["players"][target_index], room["players"][requester_index]
                    room["teams"] = []
                    connection.execute(
                        "DELETE FROM seat_swap_requests WHERE room_id = ? AND status = 'pending' AND (requester_id IN (?, ?) OR target_id IN (?, ?))",
                        (room_id, request["requester_id"], request["target_id"], request["requester_id"], request["target_id"]),
                    )
                else:
                    connection.execute("DELETE FROM seat_swap_requests WHERE id = ?", (request_id,))
            elif action == "cancel_swap":
                if not isinstance(request_id, str) or not request_id:
                    raise TavernError("缺少换座请求")
                row = connection.execute("SELECT requester_id, requester_tag FROM seat_swap_requests WHERE id = ? AND room_id = ? AND status = 'pending'", (request_id, room_id)).fetchone()
                deleted = 0
                if row is not None and (row["requester_id"] == profile["id"] or row["requester_tag"].casefold() == profile["battletag"].casefold()):
                    deleted = connection.execute("DELETE FROM seat_swap_requests WHERE id = ?", (request_id,)).rowcount
                if not deleted:
                    raise TavernError("这条换座请求已失效，请刷新后重试", 409)
            elif action == "kick":
                if not isinstance(target, str):
                    raise TavernError("请选择要移出的队员")
                target_index = next((index for index, player in enumerate(room["players"]) if player["id"] == target), None)
                if target_index is None:
                    raise TavernError("请选择这辆车中的有效队员")
                if room["players"][target_index]["id"] == room["captain_id"]:
                    raise TavernError("队长不能被移出自己的车", 409)
                room["players"].pop(target_index)
                room["teams"] = []
                connection.execute(
                    "DELETE FROM seat_swap_requests WHERE room_id = ? AND status = 'pending' AND (requester_id = ? OR target_id = ?)",
                    (room_id, target, target),
                )
            elif action == "cancel":
                connection.execute("DELETE FROM seat_swap_requests WHERE room_id = ?", (room_id,))
                connection.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
                return None
            elif action in {"start", "shuffle"}:
                if len(room["players"]) != 8:
                    raise TavernError("需要 8 人全部入座", 409)
                if action == "shuffle" and room["mode"] == "solo":
                    raise TavernError("单人模式无需分组", 409)
                if room["mode"] != "solo" and (action == "shuffle" or not room["teams"]):
                    room["teams"] = self._pairs(room["players"], shuffle=action == "shuffle")
                if action == "start":
                    room["status"] = "playing"
                    room["started_at"] = self._timestamp()
                    connection.execute("DELETE FROM seat_swap_requests WHERE room_id = ? AND status = 'pending'", (room_id,))
            elif action == "eliminate":
                entities = [str(index) for index in range(4)] if room["mode"] == "doubles" else [player["id"] for player in room["players"]]
                if not isinstance(target, str) or target not in entities:
                    raise TavernError("请选择这辆车中的有效选手或双打小组")
                if target in room["eliminations"]:
                    raise TavernError("这个选手或小组已经出局", 409)
                if len(room["eliminations"]) >= len(entities) - 1:
                    raise TavernError("最后的胜者已经确定，请确认完赛", 409)
                room["eliminations"].append(target)
            elif action == "undo":
                if not room["eliminations"]:
                    raise TavernError("还没有可撤销的出局记录", 409)
                if target is None:
                    room["eliminations"].pop()
                elif isinstance(target, str) and target in room["eliminations"]:
                    room["eliminations"].remove(target)
                else:
                    raise TavernError("请选择已经登记出局的选手", 409)
            elif action == "finish":
                entities = 4 if room["mode"] == "doubles" else 8
                if len(room["eliminations"]) != entities - 1:
                    raise TavernError("请先登记完所有出局名次", 409)
                room["result_text"] = generate_result_text(room)
                room["status"] = "finished"
                room["finished_at"] = self._timestamp()
            room["revision"] += 1
            connection.execute(
                "UPDATE rooms SET players = ?, teams = ?, eliminations = ?, status = ?, revision = ?, started_at = ?, finished_at = ?, result_text = ? WHERE id = ?",
                (json.dumps(room["players"], ensure_ascii=False), json.dumps(room["teams"]),
                 json.dumps(room["eliminations"]), room["status"], room["revision"],
                 room["started_at"], room["finished_at"], room["result_text"], room_id),
            )
            return self._view(connection, room, profile)


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code, headers={"Cache-Control": "no-store"})


def _origin(value: str) -> tuple[str, str, int | None] | None:
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
        ):
            return None
        return parsed.scheme.casefold(), parsed.hostname.casefold(), parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None


class RequestSafetyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable[..., Any]) -> Response:
        is_api = request.url.path.startswith(("/api/", "/meng/api/"))
        if is_api and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            expected = _origin(f"{request.url.scheme}://{request.url.netloc}")
            if not expected or _origin(request.headers.get("origin", "")) != expected:
                return _error("请从本站页面执行操作，跨站请求已拒绝", 403)
            if request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}:
                return _error("跨站请求已拒绝", 403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'; base-uri 'self'; object-src 'none'"
        if is_api:
            response.headers["Cache-Control"] = "no-store"
        return response


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TavernError("请求中存在重复字段")
        result[key] = value
    return result


async def _json_body(request: Request, *, allowed: set[str], required: set[str]) -> dict[str, Any]:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().casefold() != "application/json":
        raise TavernError("请求须使用 JSON 格式", 415)
    try:
        content_length = int(request.headers.get("content-length", "0"))
    except ValueError as error:
        raise TavernError("请求长度无效") from error
    if content_length < 0:
        raise TavernError("请求长度无效")
    if content_length > MAX_BODY_BYTES:
        raise TavernError("请求内容过长", 413)
    body = bytearray()
    try:
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY_BYTES:
                raise TavernError("请求内容过长", 413)
        data = json.loads(body, object_pairs_hook=_object_pairs)
    except (ValueError, UnicodeError, RecursionError, ClientDisconnect) as error:
        raise TavernError("请求 JSON 格式有误") from error
    if not isinstance(data, dict):
        raise TavernError("请求 JSON 必须是对象")
    if not required <= data.keys():
        raise TavernError("请求缺少必要字段")
    if data.keys() - allowed:
        raise TavernError("请求中存在未知字段")
    return data


def create_app(database: str | Path = DEFAULT_DATABASE, *, static_directory: str | Path = DEFAULT_STATIC_DIRECTORY) -> Starlette:
    store = RoomStore(database)
    static_directory = Path(static_directory).resolve()

    async def health(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def session(request: Request) -> Response:
        token = request.cookies.get(SESSION_COOKIE)
        if request.method == "GET":
            return JSONResponse({"profile": await run_in_threadpool(store.session, token)})
        if request.method == "DELETE":
            await run_in_threadpool(store.delete_session, token)
            response = JSONResponse({"profile": None})
            response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax", secure=request.url.scheme == "https")
            return response
        data = await _json_body(request, allowed={"battletag"}, required={"battletag"})
        profile, token = await run_in_threadpool(store.create_session, data["battletag"], token)
        response = JSONResponse({"profile": profile})
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_SECONDS, path="/", httponly=True,
                            samesite="lax", secure=request.url.scheme == "https")
        return response

    async def rooms(request: Request) -> Response:
        if request.method == "GET":
            history = request.query_params.get("history", "0")
            if history not in {"0", "1"}:
                raise TavernError("历史筛选须为 0 或 1")
            items = await run_in_threadpool(store.list_rooms, history=history == "1", group=request.query_params.get("group", "all"))
            return JSONResponse({"rooms": items})
        data = await _json_body(request, allowed={"title", "group", "mode"}, required={"title", "group", "mode"})
        room = await run_in_threadpool(store.create_room, request.cookies.get(SESSION_COOKIE), **data)
        return JSONResponse({"room": room}, status_code=201)

    async def room(request: Request) -> Response:
        return JSONResponse({"room": await run_in_threadpool(store.get_room, request.path_params["room_id"], request.cookies.get(SESSION_COOKIE))})

    async def action(request: Request) -> Response:
        data = await _json_body(request, allowed={"type", "revision", "target", "request_id"}, required={"type", "revision"})
        updated = await run_in_threadpool(store.action, request.cookies.get(SESSION_COOKIE), request.path_params["room_id"],
                                         action=data["type"], revision=data["revision"], target=data.get("target"), request_id=data.get("request_id"))
        return JSONResponse({"room": updated})

    async def index(request: Request) -> Response:
        path = static_directory / "index.html"
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path)

    async def meng_redirect(request: Request) -> Response:
        # Keep relative asset URLs under the /meng namespace.  The query string
        # (including room short codes) is preserved by Starlette's URL builder.
        return RedirectResponse(url=request.url.replace(path="/meng/"), status_code=307)

    async def handle_tavern_error(request: Request, error: TavernError) -> Response:
        return _error(str(error), error.status_code)

    async def handle_http_error(request: Request, error: HTTPException) -> Response:
        message = "找不到这个页面或接口" if error.status_code == 404 else "此接口不支持该请求方法"
        return _error(message, error.status_code)

    async def handle_database_error(request: Request, error: sqlite3.OperationalError) -> Response:
        return _error("服务暂时繁忙，请稍后重试", 503)

    async def handle_unexpected_error(request: Request, error: Exception) -> Response:
        return _error("服务暂时不可用，请稍后重试", 500)

    app = Starlette(
        debug=False,
        routes=[
            Route("/api/health", health, methods=["GET"]),
            Route("/api/session", session, methods=["GET", "POST", "DELETE"]),
            Route("/api/rooms", rooms, methods=["GET", "POST"]),
            Route("/api/rooms/{room_id}", room, methods=["GET"]),
            Route("/api/rooms/{room_id}/actions", action, methods=["POST"]),
            Route("/meng/api/health", health, methods=["GET"]),
            Route("/meng/api/session", session, methods=["GET", "POST", "DELETE"]),
            Route("/meng/api/rooms", rooms, methods=["GET", "POST"]),
            Route("/meng/api/rooms/{room_id}", room, methods=["GET"]),
            Route("/meng/api/rooms/{room_id}/actions", action, methods=["POST"]),
            Route("/", index, methods=["GET"]),
            Route("/meng", meng_redirect, methods=["GET"]),
            Route("/meng/", index, methods=["GET"]),
            Mount("/meng", app=StaticFiles(directory=static_directory, check_dir=False)),
            Mount("/", app=StaticFiles(directory=static_directory, check_dir=False)),
        ],
        exception_handlers={TavernError: handle_tavern_error, HTTPException: handle_http_error,
                            sqlite3.OperationalError: handle_database_error, Exception: handle_unexpected_error},
    )
    app.add_middleware(RequestSafetyMiddleware)
    app.state.store = store
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="DEPRECATED demo: independent tavern eight-player room service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口须为 1 至 65535")
    print("警告：小酒馆网站是已弃用的演示，不要部署到生产或对公网开放。", file=sys.stderr, flush=True)
    import uvicorn

    uvicorn.run(create_app(args.database), host=args.host, port=args.port, workers=1,
                proxy_headers=True, forwarded_allow_ips="127.0.0.1")


if __name__ == "__main__":
    main()
