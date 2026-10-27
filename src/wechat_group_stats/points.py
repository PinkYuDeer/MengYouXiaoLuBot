from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import time
import tomllib
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as datetime_time, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo


TARGET_MENTION = "隐蔽之裤#566925"
ANALYSIS_SCHEMA_VERSION = 2
INTERNAL_REVIEW_PREFIX = "【萌友积分核查】"
MENTION_RE = re.compile(
    r"@\s*(?:隐蔽之裤\s*[#＃]\s*566925|萌友小鹿机器人(?=$|[\s@,，。!！:：;；]))"
)
BOT_MENU_COMMAND_RE = re.compile(
    r"^[^\S\r\n]*@\s*(?:萌友小鹿机器人|小鹿萌友机器人)\s+"
    # Keep the retired ``来一车`` spelling here so an old instruction is
    # ignored instead of being misclassified as an incomplete score report.
    r"(?:查[询詢][积積]分|查[询詢][场場]次|查[询詢][车車]夫|查[询詢]成[员員]|"
    r"[发發][车車]接[龙龍]|[计計记記积積]分板|[计計积積]分表|"
    r"[记記]分[牌版器饭飯]|[计計]分|接[龙龍]|"
    r"[帮幫]忙叫人|[帮幫]忙拉人|喊人|[规規][则則]|"
    r"[随隨][机機][发發][车車]|[随隨][机機]8|[发發][个個][车車]|出[发發][咯囉]|[发發][车車][咯囉]|[发發][车車]|"
    r"[开開]一[车車]|[车車][来來]|[来來]一[车車]|[帮幫]助|查[询詢]|"
    r"[夸誇]我|[夸誇][夸誇]|哄我|[骂罵]我|"
    r"展示[别別]名|[删刪]除[别別]名|[别別]名)"
    r"(?:(?:[^\S\r\n]+|(?=@))[^\r\n]*\S)?[^\S\r\n]*$"
)
BOT_RULES_UPDATE_RE = re.compile(
    r"^[^\S\r\n]*@\s*(?:萌友小鹿机器人|小鹿萌友机器人)\s+"
    r"更新[规規][则則][^\S\r\n]*$"
)
NEW_MENTION_RE = re.compile(r"@\s*萌友小鹿机器人(?=$|[\s@,，。!！:：;；])")
OLD_MENTION_RE = re.compile(r"@\s*隐蔽之裤\s*[#＃]\s*566925")
MENTION_CUTOVER = datetime(2026, 9, 4, tzinfo=ZoneInfo("Asia/Shanghai"))
SCORE_CONFIRMATIONS = Path(__file__).resolve().parents[2] / "data/报分消息确认表.csv"
SCORE_INVALIDATIONS = Path(__file__).resolve().parents[2] / "data/报分消息作废表.csv"
CAPTAIN_CONFIRMATIONS = Path(__file__).resolve().parents[2] / "data/队长确认表.csv"
# Any "@somebody" token. WeChat terminates a mention with U+2005, which NFKC
# folds to a plain space, so a whitespace boundary is enough after normalizing.
MENTION_TOKEN_RE = re.compile(r"[@＠][^\s]*")
SCORE_ID_ANNOTATION_RE = re.compile(
    r"\s*[（(]\s*(?:击杀|淘汰|被击杀)\s*[）)]\s*$",
    re.IGNORECASE,
)
SELF_DECLARED_BATTLE_ID_RE = re.compile(
    r"^\s*(?P<name>[^#＃\r\n]{1,64}?)\s*[#＃]\s*(?P<digits>\d{3,12})\s*$"
)
WEEKEND_HEADER = "积分叠加日模板"
WEEKEND_SCORE_INSTRUCTION = "在ID冒号后填写积分，不是平日名次；"
WEEKEND_SPACING_INSTRUCTION = "与另一个人名字中间要空一格，感谢配合。"
WEEKEND_RANK_INSTRUCTION = "在冒号后填写*名次*！随机分组结果："
WEEKEND_RANK_INSTRUCTION_RE = re.compile(
    r"在冒号后填写\s*\*?名次\*?\s*[!！]\s*随机分组结果\s*[:：]"
)
WEEKEND_RANK_ROW_RE = re.compile(r"(?P<id>.+?)\s*[:：]\s*(?P<rank>[1-8]?)\s*")
WEEKEND_TEMPLATE_HINTS = frozenset(
    unicodedata.normalize("NFKC", text)
    for text in (
        WEEKEND_SCORE_INSTRUCTION,
        WEEKEND_SPACING_INSTRUCTION,
        "在ID后冒号后填写积分而不是名次！",
    )
)
SCORE_MENTION_PROMPT = "所有人填好后在此处@我→"
SCORE_MENTION_PROMPT_RE = re.compile(r"(?m)^[^\S\r\n]*(?:所有人)?填好后在此处(?:@我)?(?:→)?")
WEEKEND_HEADER_PREFIX = "积分叠加日"
WEEKEND_HEADER_RE = re.compile(r"(?:积|计|记)分叠加日(?:模板)?|周末积分车")
# Full BattleTags and separated personal points make these rows unambiguous,
# even when a player's name resembles a template header or starts with digits.
BATTLETAG_PAIR_RE = re.compile(
    r"(?P<first_id>[^#@\s]+#[0-9]+)(?:[^\S\r\n]*[:：][^\S\r\n]*|[^\S\r\n]+)(?P<first_points>[1-8])"
    r"[^\S\r\n]+(?P<second_id>[^#@\s]+#[0-9]+)(?:[^\S\r\n]*[:：][^\S\r\n]*|[^\S\r\n]+)(?P<second_points>[1-8])"
)
RANKED_ENTRY_RE = re.compile(
    r"^第\s*([一二三四五六七八1-8])\s*名\s*[:：]*\s*(.*?)\s*$"
)
WEEKDAY_HEADER = "八排内战车队"
# Some rooms identify the ordinary ranking template by group and car number,
# for example "四群第一车！ 队长 小小彬". It has the same scoring rules as
# 八排内战车队; the eight rank lines below remain mandatory.
GROUP_CAR_WEEKDAY_HEADER_RE = re.compile(
    r"^\s*[一二三四五六七八九十百0-9]+\s*群\s*第\s*"
    r"[一二三四五六七八九十百0-9]+\s*车\s*[!！]?\s*队长(?:\s|$)",
    re.MULTILINE,
)
# How fast a relay roster loses relevance for a car scored later on.
RELAY_TIME_SCALE_SECONDS = 1800.0
RELAY_MAXIMUM_TIME_PENALTY = 2.0
# Participant-only resubmissions use the user-configured duplicate window
# (normally ten minutes). A byte-for-byte equivalent result is much stronger
# evidence, so allow a slightly wider window even when noisy chat context made
# both submissions appear to have their own relay history.
EXACT_RESULT_DUPLICATE_WINDOW_SECONDS = 1800
RANK_NAMES = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
}


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(character for character in value if not character.isspace())


def strip_mentions(value: str) -> str:
    """Drop "@somebody" tokens so a template header keeps only its own text.

    A captain who also @-mentions the bot turns "队长请多多奶我" into
    "队长请多多奶我@隐蔽之裤#566925", which otherwise corrupts the captain name,
    invents a car number out of the mention digits, and makes the header key of
    the final template differ from every earlier revision of the same car.
    """
    cleaned = MENTION_RE.sub(" ", unicodedata.normalize("NFKC", value or ""))
    return MENTION_TOKEN_RE.sub(" ", cleaned)


def normalize_identifier(value: str) -> str:
    # Group nicknames use both ASCII | and the lookalike Chinese stroke 丨
    # as decoration. Neither may split a player's history after a room move.
    value = normalize(value).replace("丶", "").replace("丨", "")
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value)


def _is_unknown_placeholder_id(value: str) -> bool:
    """Recognize the community's X marker, including common symbol variants."""
    marker = unicodedata.normalize("NFKC", value or "").strip().casefold()
    return marker in {"x", "×", "✕", "✖"}


def room_id(room_nickname: str) -> str:
    return re.split(r"[#＃]", room_nickname or "", maxsplit=1)[0].strip()


def extract_battle_id(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").strip()
    match = re.match(r"^(.+?)\s*#\s*(\d+)(?=$|\D)", normalized)
    if not match:
        return ""
    return f"{match.group(1).strip()}#{match.group(2)}"


def _identity_lookup_key(value: str) -> str:
    """Keep the BattleTag boundary: Player1#234 is not Player#1234."""
    if battle_id := extract_battle_id(value):
        name, suffix = battle_id.rsplit("#", 1)
        return f"{normalize_identifier(name)}#{suffix}"
    return normalize_identifier(value)


@dataclass(frozen=True)
class AliasRow:
    template_id: str
    room_nickname_id: str
    battle_id: str


@dataclass(frozen=True)
class AliasTable:
    rows: tuple[AliasRow, ...] = ()

    @property
    def template_aliases(self) -> dict[str, str]:
        return {
            row.template_id: row.battle_id
            for row in self.rows
            if row.template_id and row.battle_id
        }

    @property
    def room_aliases(self) -> dict[str, str]:
        return {
            row.room_nickname_id: row.battle_id
            for row in self.rows
            if row.room_nickname_id and row.battle_id
        }


def _deduplicate_alias_rows(rows: Iterable[AliasRow]) -> tuple[AliasRow, ...]:
    """Remove rows that represent the same alias mapping after normalization.

    Nickname refresh can make two formerly distinct historical rows converge
    to the same current room nickname. Keep their first occurrence so routine
    analysis writeback cannot grow exact duplicate CSV rows indefinitely.
    """
    unique: list[AliasRow] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        key = (
            _identity_lookup_key(row.template_id),
            _identity_lookup_key(row.room_nickname_id),
            _identity_lookup_key(row.battle_id),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return tuple(unique)


def _room_nickname_keys(room_nickname: str) -> tuple[str, ...]:
    """Lookup keys for a 群昵称ID, most complete first.

    The column holds the complete room nickname; the shorter forms keep tables
    written before that rule was introduced working.
    """
    keys = (
        _identity_lookup_key(room_nickname),
        _identity_lookup_key(extract_battle_id(room_nickname)),
        normalize_identifier(room_id(room_nickname)),
    )
    return tuple(dict.fromkeys(key for key in keys if key))


def _coerce_alias_table(aliases: AliasTable | dict[str, str] | None) -> AliasTable:
    if isinstance(aliases, AliasTable):
        return AliasTable(_deduplicate_alias_rows(aliases.rows))
    return AliasTable(
        tuple(
            AliasRow(str(template_id), "", str(battle_id))
            for template_id, battle_id in (aliases or {}).items()
        )
    )


@dataclass(frozen=True)
class Member:
    username: str
    room_nickname: str
    global_nickname: str
    remark: str
    alias: str
    active: bool
    preferred_battle_id: str = ""

    @property
    def battle_id(self) -> str:
        return self.preferred_battle_id or extract_battle_id(self.room_nickname)

    @property
    def score_identity_key(self) -> str:
        battle_id = _identity_lookup_key(self.battle_id)
        return f"battle:{battle_id}" if battle_id else f"wechat:{self.username}"

    @property
    def display_name(self) -> str:
        return self.battle_id or self.room_nickname or self.global_nickname or self.remark or self.username

    def matches_battle_id(self, value: str) -> bool:
        """Match a full tag, retaining intentional room-to-main-account aliases."""
        key = _identity_lookup_key(extract_battle_id(value))
        return bool(key) and key in {
            _identity_lookup_key(self.battle_id),
            _identity_lookup_key(extract_battle_id(self.room_nickname)),
        }


@dataclass(frozen=True)
class MatchResult:
    input_id: str
    member: Member | None
    method: str
    confidence: float
    candidates: tuple[str, ...] = ()

    @property
    def resolved(self) -> bool:
        return self.member is not None


class MemberIndex:
    def __init__(
        self,
        members: Iterable[Member],
        aliases: AliasTable | dict[str, str] | None = None,
        fallback_members: Iterable[Member] = (),
    ):
        self.members = list(members)
        self.fallback_members = list(fallback_members)
        self._refresh_members_by_username()
        self.alias_table = _coerce_alias_table(aliases)
        self.aliases = {
            _identity_lookup_key(key): value
            for key, value in self.alias_table.template_aliases.items()
        }
        self.alias_rows = {
            _identity_lookup_key(row.template_id): row
            for row in self.alias_table.rows
            if row.template_id
        }
        room_aliases = {
            _identity_lookup_key(key): value
            for key, value in self.alias_table.room_aliases.items()
        }
        preferred_battle_ids: dict[str, str] = {}
        for member in self.members:
            target = next(
                (
                    room_aliases[key]
                    for key in _room_nickname_keys(member.room_nickname)
                    if key in room_aliases
                ),
                "",
            )
            battle_id = extract_battle_id(target)
            if battle_id:
                preferred_battle_ids[member.username] = battle_id
        if preferred_battle_ids:
            self.members = [
                replace(
                    member,
                    preferred_battle_id=preferred_battle_ids.get(member.username, ""),
                )
                for member in self.members
            ]
            self._refresh_members_by_username()
        enriched_rows: list[AliasRow] = []
        for alias_row in self.alias_table.rows:
            battle_id = extract_battle_id(alias_row.battle_id)
            if not battle_id:
                enriched_rows.append(alias_row)
                continue
            member = self._resolve_room_nickname_id(alias_row.room_nickname_id)
            if not member and alias_row.template_id:
                # The room nickname stored in the alias table may be stale.
                # A BattleTag is the stable scoring identity, so use it to
                # locate the current member and refresh the human-editable
                # room nickname column below.  Rows without a template ID may
                # intentionally bind an alternate WeChat account to a main
                # BattleTag; they cannot safely fall back to the main account.
                member = self._resolve_override(alias_row.battle_id)
            if member:
                preferred_battle_ids[member.username] = battle_id
                if (
                    member.room_nickname
                    and alias_row.room_nickname_id != member.room_nickname
                ):
                    alias_row = replace(
                        alias_row,
                        room_nickname_id=member.room_nickname,
                    )
            enriched_rows.append(alias_row)
        self.alias_table = AliasTable(_deduplicate_alias_rows(enriched_rows))
        # Resolution below must use the refreshed rows during this run.  In
        # particular, a stale non-empty room nickname would otherwise keep
        # producing invalid_configured_alias until the next invocation.
        self.aliases = {
            _identity_lookup_key(key): value
            for key, value in self.alias_table.template_aliases.items()
        }
        self.alias_rows = {
            _identity_lookup_key(row.template_id): row
            for row in self.alias_table.rows
            if row.template_id
        }
        if preferred_battle_ids:
            self.members = [
                replace(
                    member,
                    preferred_battle_id=preferred_battle_ids.get(member.username, ""),
                )
                for member in self.members
            ]
            self._refresh_members_by_username()
        # Identity matching is pure after construction. Full-history analysis
        # resolves the same template IDs millions of times, so cache by the
        # normalized input while preserving each caller's original spelling.
        self._resolve_cache: dict[str, MatchResult] = {}

    def _refresh_members_by_username(self) -> None:
        # Cross-room rows are fallback identities only. A row from the room
        # being analysed remains canonical when the same WeChat account is in
        # more than one managed group.
        self.members_by_username = {
            member.username: member for member in self.fallback_members
        }
        self.members_by_username.update(
            {member.username: member for member in self.members}
        )

    def member_for_username(self, username: str) -> Member | None:
        return self.members_by_username.get(username)

    def enrich_battle_ids_from_self_declarations(
        self,
        rows: Iterable[sqlite3.Row | Mapping[str, Any]],
    ) -> int:
        """Bind a suffix-less room nickname to an unambiguous self-declared BattleTag.

        Some members omit ``#digits`` from their group nickname, but send their
        complete BattleTag as a standalone message while joining a relay.  A
        room-name match alone proves the WeChat account, not the stable scoring
        identity.  Accept only an exact standalone declaration whose name is
        the sender's own room/global/remark/alias name, and reject conflicting
        declarations from the same account.
        """
        declarations: dict[str, set[str]] = {}
        for row in rows:
            try:
                if "is_valid" in row.keys() and not bool(row["is_valid"]):
                    continue
                sender_username = str(row["sender_username"] or "")
                content = unicodedata.normalize("NFKC", str(row["content"] or "")).strip()
            except (KeyError, TypeError, AttributeError):
                continue
            member = self.member_for_username(sender_username)
            if member is None or member.battle_id:
                continue
            match = SELF_DECLARED_BATTLE_ID_RE.fullmatch(content)
            if not match:
                continue
            declared_name = normalize_identifier(match.group("name"))
            own_names = {
                normalize_identifier(room_id(member.room_nickname)),
                normalize_identifier(member.global_nickname),
                normalize_identifier(member.remark),
                normalize_identifier(member.alias),
            }
            own_names.discard("")
            if declared_name not in own_names:
                continue
            battle_id = extract_battle_id(content)
            if battle_id:
                declarations.setdefault(sender_username, set()).add(battle_id)

        confirmed = {
            username: next(iter(values))
            for username, values in declarations.items()
            if len(values) == 1
        }
        if not confirmed:
            return 0

        self.members = [
            replace(member, preferred_battle_id=confirmed.get(member.username, ""))
            if member.username in confirmed
            else member
            for member in self.members
        ]
        self.fallback_members = [
            replace(member, preferred_battle_id=confirmed.get(member.username, ""))
            if member.username in confirmed
            else member
            for member in self.fallback_members
        ]
        self._refresh_members_by_username()
        self._resolve_cache.clear()
        return len(confirmed)

    def resolve_override_target(self, target: str) -> Member | None:
        return self._resolve_override(target)

    @classmethod
    def from_database(
        cls,
        connection: sqlite3.Connection,
        room_username: str,
        aliases: AliasTable | dict[str, str] | None = None,
    ) -> MemberIndex:
        rows = connection.execute(
            """
            select room_username, member_username, room_nickname, global_nickname,
                   remark, alias, active
            from group_members
            """,
        ).fetchall()

        def build_member(row: sqlite3.Row) -> Member:
            return Member(
                username=row["member_username"],
                room_nickname=row["room_nickname"],
                global_nickname=row["global_nickname"],
                remark=row["remark"],
                alias=row["alias"],
                active=bool(row["active"]),
            )

        return cls(
            [build_member(row) for row in rows if row["room_username"] == room_username],
            aliases,
            fallback_members=[
                build_member(row) for row in rows if row["room_username"] != room_username
            ],
        )

    def resolve(self, input_id: str) -> MatchResult:
        # A player ID is sometimes followed by an explicit game annotation,
        # e.g. “岚田（击杀）”. Keep the raw input for audit output, but do not
        # let this small, closed set of annotations become part of the ID.
        matchable_input = SCORE_ID_ANNOTATION_RE.sub("", input_id)
        # Check before normalize_identifier: multiplication/cross symbols are
        # intentionally removed by identifier normalization.
        if _is_unknown_placeholder_id(matchable_input):
            return MatchResult(input_id, None, "unknown_placeholder", 0.0)
        key = normalize_identifier(matchable_input)
        if not key:
            return MatchResult(input_id, None, "empty", 0.0)
        lookup_key = _identity_lookup_key(matchable_input)
        cached = self._resolve_cache.get(lookup_key)
        if cached is not None:
            return replace(cached, input_id=input_id)

        def remember(result: MatchResult) -> MatchResult:
            self._resolve_cache[lookup_key] = result
            return result

        alias_row = self.alias_rows.get(lookup_key)
        if alias_row:
            member = (
                self._resolve_room_nickname_id(alias_row.room_nickname_id)
                if alias_row.room_nickname_id
                else self._resolve_override(alias_row.battle_id)
            )
            if member is None and (battle_id := extract_battle_id(alias_row.battle_id)):
                # A manually confirmed BattleTag is sufficient for scoring,
                # even when this room has never seen the player's account.
                # Keep a separate scoring-only identity: do not invent a
                # WeChat username/nickname or add it to fuzzy member search.
                username = f"alias:{_identity_lookup_key(battle_id)}"
                member = self.members_by_username.setdefault(
                    username,
                    Member(username, "", "", "", "", False, battle_id),
                )
            if member:
                return remember(MatchResult(input_id, member, "confirmed_alias", 1.0))
            return remember(MatchResult(
                input_id,
                None,
                "invalid_configured_alias",
                0.0,
                (alias_row.battle_id,),
            ))

        scored: dict[str, tuple[float, str, Member]] = {}
        explicit_battle_id = extract_battle_id(matchable_input)
        for member in self.members:
            score, method = self._score_member(key, member, explicit_battle_id)
            if score <= 0:
                continue
            previous = scored.get(member.username)
            if not previous or score > previous[0]:
                scored[member.username] = (score, method, member)

        # Cross-room members are a fallback, never stronger evidence than a
        # viable candidate in the room that produced the score message.  This
        # matters when a local nickname contains a one-character typo while a
        # different player in another room happens to spell the template ID
        # exactly (for example 迅捷的潜行者 vs. 迅捷之潜行者).  In Trust mode a
        # local score of 0.75 is already acceptable, so letting a cross-room
        # exact match replace it silently assigns points to the wrong account.
        local_exact = {
            username: candidate
            for username, candidate in scored.items()
            if candidate[1] in {"room_id_exact", "room_nickname_exact"}
        }
        if local_exact:
            scored = local_exact
        elif not any(candidate[0] >= 0.75 for candidate in scored.values()):
            for member in self.fallback_members:
                score, method = self._score_member(key, member, explicit_battle_id)
                if score <= 0:
                    continue
                previous = scored.get(member.username)
                if not previous or score > previous[0]:
                    scored[member.username] = (
                        score,
                        {
                            "room_id_exact": "cross_room_id_exact",
                            "room_nickname_exact": "cross_room_nickname_exact",
                        }.get(method, f"cross_room_{method}"),
                        member,
                    )

        if not scored:
            return remember(MatchResult(input_id, None, "not_found", 0.0))

        ordered = sorted(
            scored.values(),
            key=lambda item: (item[0], item[2].active, item[2].display_name),
            reverse=True,
        )
        best_score, best_method, best_member = ordered[0]
        tied = [item for item in ordered if abs(item[0] - best_score) < 0.03]
        if len(tied) > 1:
            # Multiple WeChat accounts may intentionally share one BattleTag
            # (for example a main account and an alt). They are the same
            # scoring identity, not an ambiguous player match.
            tied_identities = {item[2].score_identity_key for item in tied}
            if len(tied_identities) == 1:
                return remember(MatchResult(input_id, best_member, best_method, best_score))
            return remember(MatchResult(
                input_id,
                None,
                "ambiguous",
                0.0,
                tuple(item[2].display_name for item in tied[:8]),
            ))
        return remember(MatchResult(input_id, best_member, best_method, best_score))

    def _resolve_override(self, target: str) -> Member | None:
        normalized_target = _identity_lookup_key(target)
        if battle_id := extract_battle_id(target):
            # A complete BattleTag must never fall back to a contact name,
            # its bare name or a numeric prefix (#123 differs from #1234).
            # Alias enrichment must not rebind a namesake account.
            return self._coalesce_scoring_identity(
                member for member in self.members
                if member.matches_battle_id(battle_id)
            )
        exact_matches = [
            member
            for member in self.members
            if normalized_target
            in {
                normalize_identifier(member.username),
                normalize_identifier(member.room_nickname),
                normalize_identifier(member.global_nickname),
                normalize_identifier(member.remark),
                normalize_identifier(member.alias),
                normalize_identifier(member.preferred_battle_id),
            }
        ]
        exact_match = self._coalesce_scoring_identity(exact_matches)
        if exact_match or exact_matches:
            return exact_match

        # Legacy suffix-less targets may be prefixes of a longer room name.
        # Complete BattleTags were handled above with an exact tag comparison.
        prefix_matches = [
            member
            for member in self.members
            if normalized_target
            and normalize_identifier(member.room_nickname).startswith(normalized_target)
        ]
        prefix_match = self._coalesce_scoring_identity(prefix_matches)
        if prefix_match or prefix_matches:
            return prefix_match

        normalized_room_id = normalize_identifier(room_id(target))
        room_id_matches = [
            member
            for member in self.members
            if normalized_room_id
            and normalize_identifier(room_id(member.room_nickname)) == normalized_room_id
        ]
        return self._coalesce_scoring_identity(room_id_matches)

    def _resolve_room_nickname_id(self, target: str) -> Member | None:
        """Resolve the 群昵称ID column, which holds a complete room nickname.

        Older tables stored only the part before "#", so a unique prefix match
        is still accepted as a fallback.
        """
        normalized_target = _identity_lookup_key(target)
        if not normalized_target:
            return None
        for candidate in (
            lambda member: _identity_lookup_key(member.room_nickname),
            lambda member: _identity_lookup_key(extract_battle_id(member.room_nickname)),
            lambda member: normalize_identifier(room_id(member.room_nickname)),
        ):
            matches = [
                member for member in self.members if candidate(member) == normalized_target
            ]
            match = self._coalesce_scoring_identity(matches)
            if match or matches:
                return match
        return None

    @staticmethod
    def _coalesce_scoring_identity(matches: Iterable[Member]) -> Member | None:
        """Accept duplicate WeChat accounts only when their BattleTag is identical."""
        candidates = list(matches)
        if not candidates:
            return None
        if len({member.score_identity_key for member in candidates}) != 1:
            return None
        return sorted(
            candidates,
            key=lambda member: (not member.active, member.username),
        )[0]

    @staticmethod
    def _score_member(
        key: str, member: Member, explicit_battle_id: str = "",
    ) -> tuple[float, str]:
        if explicit_battle_id:
            if not member.matches_battle_id(explicit_battle_id):
                return 0.0, ""
            return 0.99, "room_nickname_exact"
        base = normalize_identifier(room_id(member.room_nickname))
        full = normalize_identifier(member.room_nickname)
        other_values = {
            normalize_identifier(member.global_nickname),
            normalize_identifier(member.remark),
            normalize_identifier(member.alias),
        }
        other_values.discard("")

        if key == base:
            return 1.0, "room_id_exact"
        if key == full:
            return 0.99, "room_nickname_exact"
        if key in other_values:
            return 0.96, "contact_name_exact"

        all_values = {base, full, *other_values}
        all_values.discard("")
        if len(key) >= 2 and any(key in value for value in all_values):
            return 0.90, "unique_contains"
        if len(key) >= 3 and any(
            len(value) >= 3 and value in key for value in all_values
        ):
            return 0.86, "unique_reverse_contains"

        if len(key) >= 4 and any(_is_subsequence(key, value) for value in all_values):
            return 0.84, "unique_subsequence"

        ratios = [SequenceMatcher(None, key, value).ratio() for value in all_values]
        ratio = max(ratios, default=0.0)
        threshold = 0.78 if len(key) <= 5 else 0.55
        if ratio >= threshold:
            return ratio * 0.90, "fuzzy"
        return 0.0, ""


def _is_subsequence(needle: str, haystack: str) -> bool:
    iterator = iter(haystack)
    return all(character in iterator for character in needle)


@dataclass(frozen=True)
class ScoreEntry:
    input_id: str
    member: Member | None
    rank: int
    points: int
    pair_index: int | None
    match_method: str
    match_confidence: float
    match_candidates: tuple[str, ...] = ()
    base_suggestion: str = ""
    match_evidence: tuple[str, ...] = ()
    match_rules: tuple[tuple[str, float, str], ...] = ()
    pending_reason: str = ""

    @property
    def is_confirmed(self) -> bool:
        return (
            self.member is not None
            and bool(self.member.battle_id)
            and self.match_method in {
            "room_id_exact",
            "room_nickname_exact",
            "cross_room_id_exact",
            "cross_room_nickname_exact",
            "confirmed_alias",
            "context_relay_difference",
            "context_corrected_result",
            }
        )

    @property
    def is_unknown_placeholder(self) -> bool:
        return self.member is None and (
            _is_unknown_placeholder_id(self.input_id) or bool(self.pending_reason)
        )

    @property
    def identity_key(self) -> str:
        if self.member:
            return self.member.score_identity_key
        if self.is_unknown_placeholder:
            return f"unknown-rank:{self.rank}"
        return f"input:{normalize_identifier(self.input_id)}"

    @property
    def display_name(self) -> str:
        return self.member.display_name if self.member else ""


@dataclass
class ScoreRecord:
    message_key: str
    sender_username: str
    sender_room_nickname: str
    created_at: int
    template_type: str
    source_text: str
    entries: list[ScoreEntry]
    car_number: str = ""
    column: str = ""
    car_timestamp: int = 0
    superseded_message_keys: list[str] = field(default_factory=list)
    deduplication_reason: str = ""
    scoring_hold_reason: str = ""
    duplicate_of_room: str = ""
    duplicate_of_message: str = ""
    # Four-player rank-push events still use the eight-rank template, with
    # four ranks deliberately filled by X. They are complete only when an
    # independently collected four-seat relay proves the intended roster.
    complete_four_player_relay: bool = False

    @property
    def participant_signature(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                entry.identity_key
                for entry in self.entries
                if not entry.is_unknown_placeholder
            )
        )

    @property
    def title_signature(self) -> str:
        """Stable title/car discriminator used by every duplicate pass."""
        return _score_title_signature(
            self.source_text,
            self.template_type,
            self.car_number,
        )

    @property
    def exact_result_signature(
        self,
    ) -> tuple[str, str, tuple[tuple[str, int, int], ...]]:
        """Identify an identical submitted result, independent of entry order."""
        return (
            self.template_type,
            self.title_signature,
            tuple(
                sorted(
                    (entry.identity_key, entry.rank, entry.points)
                    for entry in self.entries
                )
            ),
        )


def _score_title_signature(
    source: str,
    template_type: str,
    car_number: str = "",
) -> str:
    """Return the logical game title without captain identity or formatting.

    Participant-only duplicate detection is useful for a corrected score
    submission, but consecutive games can deliberately reuse the same eight
    players.  Explicit round labels such as ``第一局`` / ``第二局`` and parsed
    car ordinals therefore form part of the duplicate identity.
    """
    lines = [
        line.strip()
        for line in strip_mentions(source).replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if line.strip()
    ]
    title = lines[0] if lines else ""
    if re.match(r"^第\s*[一二三四五六七八1-8]\s*名", title):
        title = ""
    round_labels = re.findall(
        r"(?:bo\s*\d+\s*)?第\s*[一二三四五六七八九十百0-9]+\s*(?:局|场|把)",
        title,
        flags=re.IGNORECASE,
    )
    # Captain spelling corrections should still replace the earlier message;
    # only the title before the captain clause distinguishes logical games.
    title = re.split(r"\s*队长\s*[:：]?\s*", title, maxsplit=1)[0]
    title_key = normalize_identifier(title)
    for label in round_labels:
        round_key = normalize_identifier(label)
        if round_key and round_key not in title_key:
            title_key = f"{title_key}|round:{round_key}" if title_key else f"round:{round_key}"
    car_key = normalize_identifier(car_number)
    if car_key and car_key not in title_key:
        title_key = f"{title_key}|car:{car_key}" if title_key else f"car:{car_key}"
    return title_key or normalize_identifier(template_type)


class ParseError(ValueError):
    def __init__(self, reason: str, details: list[dict[str, Any]] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.details = details or []


def read_csv_text(path: Path) -> str:
    """Decode a CSV that Excel may have saved as UTF-16 or GBK."""
    payload = path.read_bytes()
    encodings = ("utf-16",) if payload.startswith((b"\xff\xfe", b"\xfe\xff")) else (
        "utf-8-sig",
        "gb18030",
    )
    for encoding in encodings:
        try:
            return payload.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"无法识别 CSV 编码，请另存为 UTF-8 CSV: {path}")


def load_aliases(path: Path | None) -> AliasTable:
    if not path or not path.is_file():
        return AliasTable()
    if path.suffix.casefold() == ".csv":
        text = read_csv_text(path)
        reader = csv.DictReader(io.StringIO(text, newline=""))
        fieldnames = [str(name or "").strip() for name in (reader.fieldnames or [])]
        old_two_column_format = (
            {"昵称", "战网ID"}.issubset(fieldnames)
            and not {"模板中ID", "模板ID", "群昵称ID"}.intersection(fieldnames)
        )
        if old_two_column_format:
            template_column = "战网ID"
            room_nickname_column = ""
            battle_id_column = "昵称"
        else:
            template_column = next(
                (name for name in ("模板中ID", "模板ID") if name in fieldnames),
                "",
            )
            room_nickname_column = next(
                (name for name in ("群昵称ID", "群昵称Id", "群昵称id") if name in fieldnames),
                "",
            )
            battle_id_column = "战网ID" if "战网ID" in fieldnames else ""
            if not battle_id_column or not (template_column or room_nickname_column):
                raise ValueError(
                    f"别名表必须包含“模板中ID、群昵称ID、战网ID”三列: {path}"
                )

        rows: list[AliasRow] = []
        for row in reader:
            normalized_row = {str(key or "").strip(): value for key, value in row.items()}
            template_id = str(normalized_row.get(template_column) or "").strip()
            room_nickname_id = str(normalized_row.get(room_nickname_column) or "").strip()
            battle_id = str(normalized_row.get(battle_id_column) or "").strip()
            if battle_id and (template_id or room_nickname_id):
                rows.append(AliasRow(template_id, room_nickname_id, battle_id))
        return AliasTable(_deduplicate_alias_rows(rows))
    with path.open("rb") as handle:
        payload = tomllib.load(handle)
    aliases = payload.get("aliases", {})
    if not isinstance(aliases, dict):
        raise ValueError(f"aliases 必须是 TOML 表: {path}")
    return AliasTable(
        tuple(
            AliasRow(str(template_id), "", str(battle_id))
            for template_id, battle_id in aliases.items()
        )
    )


def load_score_confirmations(path: Path) -> set[tuple[str, str]]:
    """Explicit per-message release, independent of player aliases/Trust."""
    if not path.is_file():
        return set()
    reader = csv.DictReader(io.StringIO(read_csv_text(path)))
    if not {"群ID", "消息ID", "确认"}.issubset(reader.fieldnames or []):
        raise ValueError("报分消息确认表必须包含 群ID、消息ID、确认")
    return {
        (str(row["群ID"] or "").strip(), str(row["消息ID"] or "").strip().removeprefix("msg-"))
        for row in reader if str(row["确认"] or "").strip().casefold() in {"是", "通过", "确认", "true", "1"}
        and str(row["群ID"] or "").strip() and str(row["消息ID"] or "").strip()
    }


def load_score_invalidations(path: Path) -> set[tuple[str, str]]:
    """Load exact, persistent score-message invalidations.

    These rows are created only after a user replies to a score message with
    the exact word ``作废``.  Keeping the decision outside the collector database
    means a later native-message backfill cannot accidentally make the score
    valid again.
    """
    if not path.is_file():
        return set()
    reader = csv.DictReader(io.StringIO(read_csv_text(path)))
    if not {"群ID", "消息ID", "作废"}.issubset(reader.fieldnames or []):
        raise ValueError("报分消息作废表必须包含 群ID、消息ID、作废")
    return {
        (
            str(row["群ID"] or "").strip(),
            str(row["消息ID"] or "").strip().removeprefix("msg-"),
        )
        for row in reader
        if str(row["作废"] or "").strip().casefold()
        in {"是", "作废", "确认", "true", "1"}
        and str(row["群ID"] or "").strip()
        and str(row["消息ID"] or "").strip()
    }


def load_captain_confirmations(path: Path) -> dict[str, str]:
    """Load exact message-to-BattleTag captain overrides.

    Message IDs are globally unique WeChat server IDs, so the data table does
    not need a room column.  Keep these corrections outside parser heuristics:
    they are explicit operator decisions and remain auditable after a player
    leaves a managed group.
    """
    if not path.is_file():
        return {}
    reader = csv.DictReader(io.StringIO(read_csv_text(path)))
    if not {"消息ID", "队长战网ID"}.issubset(reader.fieldnames or []):
        raise ValueError("队长确认表必须包含 消息ID、队长战网ID")
    result: dict[str, str] = {}
    for row in reader:
        message_key = str(row.get("消息ID") or "").strip().removeprefix("msg-")
        battle_id = extract_battle_id(str(row.get("队长战网ID") or "").strip())
        if not message_key and not battle_id:
            continue
        if not message_key or not battle_id:
            raise ValueError("队长确认表每一行都必须同时填写 消息ID、队长战网ID")
        previous = result.get(message_key)
        if previous and normalize_identifier(previous) != normalize_identifier(battle_id):
            raise ValueError(f"队长确认表中消息 msg-{message_key} 存在冲突")
        result[message_key] = battle_id
    return result


def mention_hold_reason(source: str, timestamp: int) -> str:
    moment = datetime.fromtimestamp(timestamp, ZoneInfo("Asia/Shanghai"))
    source = unicodedata.normalize("NFKC", source)
    if moment.date() == date(2026, 9, 3) and NEW_MENTION_RE.search(source):
        return "9月3日提前使用@萌友小鹿机器人，整车暂停计分"
    if moment >= MENTION_CUTOVER and OLD_MENTION_RE.search(source):
        return "9月4日零点后仍使用@隐蔽之裤#566925，整车暂停计分"
    return ""


def write_aliases(path: Path, aliases: AliasTable) -> AliasTable:
    aliases = AliasTable(_deduplicate_alias_rows(aliases.rows))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    if path.suffix.casefold() == ".csv":
        with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["模板中ID", "群昵称ID", "战网ID"])
            writer.writeheader()
            for row in sorted(
                aliases.rows,
                key=lambda item: (
                    normalize_identifier(item.template_id),
                    normalize_identifier(item.room_nickname_id),
                ),
            ):
                writer.writerow(
                    {
                        "模板中ID": row.template_id,
                        "群昵称ID": row.room_nickname_id,
                        "战网ID": row.battle_id,
                    }
                )
        temporary.replace(path)
        return aliases
    lines = [
        "# 人工确认的模板 ID -> 准确群昵称。确认后重新运行统计即可生效。",
        "[aliases]",
        *[
            f"{json.dumps(row.template_id, ensure_ascii=False)} = {json.dumps(row.battle_id, ensure_ascii=False)}"
            for row in sorted(
                (row for row in aliases.rows if row.template_id),
                key=lambda item: normalize_identifier(item.template_id),
            )
        ],
        "",
    ]
    temporary.write_text("\n".join(lines), encoding="utf-8")
    temporary.replace(path)
    return aliases


def save_alias(path: Path, input_id: str, room_nickname: str) -> AliasTable:
    input_id = input_id.strip()
    room_nickname = room_nickname.strip()
    if not input_id or not room_nickname:
        raise ValueError("模板ID和群昵称都不能为空")
    aliases = load_aliases(path)
    battle_id = extract_battle_id(room_nickname) or room_nickname
    # 群昵称ID keeps the complete room nickname, including any suffix after the
    # BattleTag, so it identifies exactly one member.
    replacement = AliasRow(input_id, room_nickname, battle_id)
    rows = [
        row
        for row in aliases.rows
        if normalize_identifier(row.template_id) != normalize_identifier(input_id)
    ]
    rows.append(replacement)
    return write_aliases(path, AliasTable(tuple(rows)))


def parse_score_message(
    row: sqlite3.Row | dict[str, Any],
    member_index: MemberIndex,
) -> ScoreRecord:
    source = _source_text(str(row["raw_content"] or ""), str(row["content"] or ""))
    normalized_source = unicodedata.normalize("NFKC", source)
    if not MENTION_RE.search(normalized_source):
        raise ParseError("missing_required_mention")
    # Remove only the printed hint, preserving an actual mention (or score
    # data) appended after its arrow. The original source above still decides
    # whether the required bot mention exists.
    score_source = SCORE_MENTION_PROMPT_RE.sub("", normalized_source)
    # The required mention terminates the score data on its line. Players
    # often append a note after it ("@萌友小鹿机器人 xxx"); retaining that
    # suffix would incorrectly turn the preceding player into "玩家xxx".
    clean_source = "\n".join(
        MENTION_RE.split(line, maxsplit=1)[0]
        if MENTION_RE.search(line)
        else line
        for line in score_source.splitlines()
    )

    # The required mention selects scoring candidates. Determine the scoring
    # model from the eight result rows instead of requiring a fixed title:
    # ranked 第一名..第八名 rows are direct points; otherwise try the four
    # two-player score rows used by overlay days.
    rank_overlay = _weekend_rank_body(clean_source) is not None
    doubles_entries = [] if rank_overlay else _parse_doubles(clean_source, member_index)
    ranked_entries = [] if rank_overlay else _parse_weekday(clean_source, member_index)
    if doubles_entries:
        entries = doubles_entries
        template_type = "doubles_ranking"
    elif ranked_entries:
        entries = ranked_entries
        template_type = "weekday_ranking"
    else:
        entries = _parse_weekend(clean_source, member_index)
        template_type = "weekend_overlay"

    header = _template_header(clean_source)

    identities = [
        entry.identity_key for entry in entries if not entry.is_unknown_placeholder
    ]
    if len(entries) != 8:
        raise ParseError("participant_count_not_8", [{"count": len(entries)}])
    if not identities:
        raise ParseError("no_known_participants")
    if len(set(identities)) != len(identities):
        entries_by_identity: dict[str, list[ScoreEntry]] = {}
        for entry in entries:
            if not entry.is_unknown_placeholder:
                entries_by_identity.setdefault(entry.identity_key, []).append(entry)
        replacements: dict[int, ScoreEntry] = {}
        for repeated in entries_by_identity.values():
            if len(repeated) < 2:
                continue
            # A duplicated player must never receive two scores. Keep only
            # their worst (numerically largest) placement and turn every
            # better duplicate slot into a pending placeholder. This lets the
            # other trustworthy players score immediately while the operator
            # still receives an explicit anomaly for the missing identity.
            kept = max(repeated, key=lambda entry: entry.rank)
            duplicate_ids = "／".join(dict.fromkeys(
                entry.input_id for entry in repeated if entry.input_id
            ))
            duplicate_ranks = "、".join(str(entry.rank) for entry in sorted(
                repeated, key=lambda entry: entry.rank
            ))
            for duplicate in repeated:
                if duplicate is kept:
                    continue
                replacements[id(duplicate)] = replace(
                    duplicate,
                    member=None,
                    match_method="duplicate_participant_discarded",
                    match_confidence=0.0,
                    match_candidates=(),
                    base_suggestion="",
                    match_evidence=(),
                    match_rules=(),
                    pending_reason=(
                        f"第{duplicate.rank}名与第{kept.rank}名重复：{duplicate_ids}；"
                        f"重复名次第{duplicate_ranks}名，仅计第{kept.rank}名"
                    ),
                )
        entries = [replacements.get(id(entry), entry) for entry in entries]
    rank_counts = Counter(entry.rank for entry in entries)
    if template_type == "doubles_ranking":
        if rank_counts != Counter({1: 2, 2: 2, 3: 2, 4: 2}):
            raise ParseError("doubles_ranks_not_paired_1_to_4")
    elif set(rank_counts) != set(range(1, 9)) or any(
        count != 1 for count in rank_counts.values()
    ):
        raise ParseError("ranks_not_1_to_8")

    return ScoreRecord(
        message_key=str(row["message_key"]),
        sender_username=str(row["sender_username"] or ""),
        sender_room_nickname=str(row["sender_room_nickname"] or ""),
        created_at=int(row["created_at"]),
        template_type=template_type,
        source_text=source,
        entries=entries,
        car_number=header[2] if header else "",
        scoring_hold_reason=mention_hold_reason(source, int(row["created_at"])),
    )


def _source_text(raw_content: str, content: str) -> str:
    raw_body = raw_content
    raw_lines = raw_content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(raw_lines) > 1 and raw_lines[0].strip().endswith(":"):
        raw_body = "\n".join(raw_lines[1:])
    source = raw_body if raw_body.strip() and not raw_body.lstrip().startswith("<") else content
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) > 1 and lines[0].strip().endswith(":"):
        lines = lines[1:]
    return "\n".join(lines).strip()


def parse_rules_update(content: str, raw_content: str = "") -> str | None:
    """Share the command gate with realtime without normalizing rule body text."""
    for source in (raw_content, content):
        header, separator, body = str(source or "").partition("\n")
        if separator and header.rstrip().endswith((":", "：")):
            header, separator, body = body.partition("\n")
        normalized_header = unicodedata.normalize("NFKC", header.rstrip("\r")).translate({
            ord("\u200b"): None,
            ord("\u200c"): None,
            ord("\u200d"): None,
            ord("\ufeff"): None,
        })
        if BOT_RULES_UPDATE_RE.fullmatch(normalized_header):
            return body.strip()
    return None


def recognized_score_participant_count(raw_content: str, content: str) -> int:
    """Count structurally recognizable players without resolving identities.

    This is a deliberately cheap gate for bot mentions. Four or more named
    entries (or two overlay pair rows) are enough to treat an incomplete
    message as a score report worth analysing; ordinary @ commands and chat
    should never become a rejected-car anomaly.
    """
    source = _source_text(raw_content, content)
    normalized = unicodedata.normalize("NFKC", source)
    # The bot's internal review notice deliberately quotes the original
    # message, including its bot @ mention and rank lines.  It is never an
    # inbound score report, even if an older collector lacks the self-send
    # marker.  Keep this guard here so realtime and full-history analysis use
    # the same definition of a candidate.
    if (
        normalized.lstrip().startswith(INTERNAL_REVIEW_PREFIX)
        or not MENTION_RE.search(normalized)
        or BOT_MENU_COMMAND_RE.match(normalized)
        or parse_rules_update(content, raw_content) is not None
    ):
        return 0
    clean_source = MENTION_RE.sub("", normalized)
    rank_body = _weekend_rank_body(clean_source)
    if rank_body is not None:
        return sum(
            bool(match and match.group("rank"))
            for line in rank_body.splitlines()
            for match in (WEEKEND_RANK_ROW_RE.fullmatch(line.strip()),)
        )
    ranked = 0
    for line in clean_source.splitlines():
        # A name such as 第一名Real is still a player in an explicit pair row.
        if BATTLETAG_PAIR_RE.fullmatch(line.strip()):
            continue
        match = RANKED_ENTRY_RE.match(line.strip())
        if match is None:
            continue
        input_id = match.group(2).strip().strip(":：;；").strip()
        if input_id and not _is_unknown_placeholder_id(input_id):
            ranked += 1
    if ranked:
        return ranked

    pairs = 0
    for raw_line in clean_source.splitlines():
        line = raw_line.strip()
        if BATTLETAG_PAIR_RE.fullmatch(line):
            pairs += 1
            continue
        if not line or _has_weekend_header(line) or line.startswith("队长"):
            continue
        digit_positions = [
            index for index, character in enumerate(line) if character in "12345678"
        ]
        recognized = False
        for offset, first_position in enumerate(digit_positions):
            for second_position in digit_positions[offset + 1:]:
                if line[second_position + 1:].strip():
                    continue
                first_name = line[:first_position].strip(" \t:：,，")
                second_name = line[first_position + 1:second_position].strip(" \t:：,，")
                if (
                    first_name
                    and second_name
                    and not first_name[0].isdigit()
                    and not second_name[0].isdigit()
                ):
                    recognized = True
                    break
            if recognized:
                break
        if recognized:
            pairs += 1
    return pairs * 2


def is_scoring_candidate_text(
    raw_content: str,
    content: str,
    *,
    minimum_participants: int = 4,
) -> bool:
    recognized = recognized_score_participant_count(raw_content, content)
    if recognized >= minimum_participants:
        return True
    if recognized < 1:
        return False
    # A complete rank skeleton with many X/blank rows is still a legitimate
    # partial report. At least one named player is required so an untouched
    # empty template does not become a score event or operator anomaly.
    source = unicodedata.normalize("NFKC", _source_text(raw_content, content))
    if not MENTION_RE.search(source) or BOT_MENU_COMMAND_RE.match(source):
        return False
    clean_source = MENTION_RE.sub("", source)
    rank_body = _weekend_rank_body(clean_source)
    if rank_body is not None:
        return sum(
            WEEKEND_RANK_ROW_RE.fullmatch(line.strip()) is not None
            for line in rank_body.splitlines()
        ) == 8
    rank_re = re.compile(
        r"^第\s*([一二三四五六七八1-8])\s*名\s*[:：]*\s*.*$"
    )
    ranks: set[int] = set()
    for line in clean_source.splitlines():
        match = rank_re.match(line.strip())
        if match is None:
            continue
        token = match.group(1)
        ranks.add(int(token) if token.isdigit() else RANK_NAMES[token])
    return ranks == set(range(1, 9))


def _weekend_rank_body(source: str) -> str | None:
    """Only the explicit new instruction changes overlay numbers to ranks."""
    lines = unicodedata.normalize("NFKC", source).splitlines()
    for index, line in enumerate(lines):
        if WEEKEND_RANK_INSTRUCTION_RE.fullmatch(line.strip()):
            return "\n".join(lines[index + 1:])
    return None


def _parse_weekend(source: str, member_index: MemberIndex) -> list[ScoreEntry]:
    rank_body = _weekend_rank_body(source)
    if rank_body is not None:
        # Keep printed order: consecutive players share one random team.
        # Require all eight ranks before computing sums so a blank row can
        # never shift the remaining players into different pairs.
        rank_lines = [line.strip() for line in rank_body.splitlines() if line.strip()]
        matches = [WEEKEND_RANK_ROW_RE.fullmatch(line) for line in rank_lines]
        if len(matches) != 8 or any(not match or not match.group("rank") for match in matches):
            raise ParseError("invalid_pair_lines", [{"lines": rank_lines}])
        ranks = [int(match.group("rank")) for match in matches]
        if set(ranks) != set(range(1, 9)):
            raise ParseError("ranks_not_1_to_8")
        source = "\n".join(
            f"{matches[index].group('id')}:{9 - ranks[index]}  "
            f"{matches[index + 1].group('id')}:{9 - ranks[index + 1]}"
            for index in range(0, 8, 2)
        )
    lines = []
    for raw_line in source.splitlines():
        line = raw_line.strip()
        if not line or (
            BATTLETAG_PAIR_RE.fullmatch(line) is None
            and (
                _has_weekend_header(line) or line.startswith("队长")
                or line in WEEKEND_TEMPLATE_HINTS
                or re.fullmatch(r"八排内战 \d{2}-\d{2}_\d{2}:\d{2}_车\d+", line)
            )
        ):
            continue
        lines.append(line)

    entries: list[ScoreEntry] = []
    failures: list[dict[str, Any]] = []
    for pair_index, line in enumerate(lines, start=1):
        try:
            first, second = _parse_pair_line(line, member_index)
        except ParseError as error:
            failures.append({"line": line, "reason": error.reason, "details": error.details})
            continue
        team_points = first[1] + second[1]
        for input_id, raw_points, match in (first, second):
            entries.append(
                ScoreEntry(
                    input_id=input_id,
                    member=match.member,
                    rank=9 - raw_points,
                    points=team_points,
                    pair_index=pair_index,
                    match_method=match.method,
                    match_confidence=match.confidence,
                    match_candidates=match.candidates,
                    base_suggestion=match.member.display_name if match.member else "",
                    match_rules=(
                        ((match.method, match.confidence, f"成员表基础匹配：{match.method}"),)
                        if match.member
                        else ()
                    ),
                )
            )

    # Arbitrary titles may contain digits (for example "4群第1车"). Ignore
    # such non-score lines once four valid pairs were found, but retain useful
    # diagnostics when the scoring body itself is incomplete.
    if failures and len(entries) != 8:
        raise ParseError("invalid_pair_lines", failures)
    raw_points = {9 - entry.rank for entry in entries}
    if raw_points != set(range(1, 9)):
        raise ParseError("scores_not_1_to_8", [{"scores": sorted(raw_points)}])
    return entries


def _parse_pair_line(
    line: str,
    member_index: MemberIndex,
) -> tuple[tuple[str, int, MatchResult], tuple[str, int, MatchResult]]:
    explicit_pair = BATTLETAG_PAIR_RE.fullmatch(line.strip())
    if explicit_pair:
        first_id, first_points, second_id, second_points = explicit_pair.groups()
        return (
            (first_id, int(first_points), member_index.resolve(first_id)),
            (second_id, int(second_points), member_index.resolve(second_id)),
        )

    digit_positions = [index for index, character in enumerate(line) if character in "12345678"]
    candidates: list[
        tuple[float, tuple[str, int, MatchResult], tuple[str, int, MatchResult]]
    ] = []
    rejected_matches: list[dict[str, Any]] = []
    for offset, first_position in enumerate(digit_positions):
        for second_position in digit_positions[offset + 1 :]:
            if line[second_position + 1 :].strip():
                continue
            first_name = line[:first_position].strip(" \t:：,，")
            second_name = line[first_position + 1 : second_position].strip(" \t:：,，")
            if not first_name or not second_name:
                continue
            first_match = member_index.resolve(first_name)
            second_match = member_index.resolve(second_name)
            if first_name[0].isdigit() or second_name[0].isdigit():
                continue
            if (
                first_match.member
                and second_match.member
                and first_match.member.username == second_match.member.username
            ):
                continue
            first = (first_name, int(line[first_position]), first_match)
            second = (second_name, int(line[second_position]), second_match)
            resolved_bonus = int(first_match.resolved) + int(second_match.resolved)
            candidates.append(
                (first_match.confidence + second_match.confidence + resolved_bonus, first, second)
            )
            if not first_match.resolved or not second_match.resolved:
                rejected_matches.append(
                    {
                        "first": _match_payload(first_match),
                        "second": _match_payload(second_match),
                    }
                )

    if not candidates:
        raise ParseError("cannot_split_pair", rejected_matches[-5:])
    candidates.sort(key=lambda candidate: candidate[0], reverse=True)
    best = candidates[0]
    if len(candidates) > 1 and abs(best[0] - candidates[1][0]) < 0.03:
        first_signature = (
            best[1][2].member.username if best[1][2].member else normalize_identifier(best[1][0]),
            best[2][2].member.username if best[2][2].member else normalize_identifier(best[2][0]),
        )
        second_signature = (
            candidates[1][1][2].member.username
            if candidates[1][1][2].member
            else normalize_identifier(candidates[1][1][0]),
            candidates[1][2][2].member.username
            if candidates[1][2][2].member
            else normalize_identifier(candidates[1][2][0]),
        )
        if first_signature != second_signature:
            raise ParseError("ambiguous_pair_split")
    return best[1], best[2]


def _parse_ranked_entries(
    source: str,
    member_index: MemberIndex,
    *,
    point_values: Mapping[int, int],
) -> list[ScoreEntry]:
    # Players sometimes omit or repeat the colon ("第一名第五人格启动",
    # "第二名::MrM"). The anchored rank label is the delimiter. An
    # explicitly blank rank row is the community's implicit X marker. One can
    # be filled from a complete eight-player relay; multiple blanks remain
    # pending while every trustworthy named player is scored immediately.
    entries: list[ScoreEntry] = []
    for line in source.splitlines():
        # The explicit two-player structure takes priority over rank-like names.
        if BATTLETAG_PAIR_RE.fullmatch(line.strip()):
            continue
        match = RANKED_ENTRY_RE.match(line.strip())
        if not match:
            continue
        rank_token, input_id = match.groups()
        rank = int(rank_token) if rank_token.isdigit() else RANK_NAMES[rank_token]
        if rank not in point_values:
            continue
        # A row such as "第三名：" or "第三名：：" is an intentionally empty
        # result. Treat it exactly as a literal X.
        input_id = input_id.strip().strip(";；")
        if not input_id.strip(":：").strip():
            input_id = "x"
            member_match = MatchResult(input_id, None, "unknown_placeholder", 0.0)
        else:
            member_match = member_index.resolve(input_id)
        entries.append(
            ScoreEntry(
                input_id=input_id,
                member=member_match.member,
                rank=rank,
                points=point_values[rank],
                pair_index=None,
                match_method=member_match.method,
                match_confidence=member_match.confidence,
                match_candidates=member_match.candidates,
                base_suggestion=member_match.member.display_name if member_match.member else "",
                match_rules=(
                    ((
                        member_match.method,
                        member_match.confidence,
                        f"成员表基础匹配：{member_match.method}",
                    ),)
                    if member_match.member
                    else ()
                ),
            )
        )
    return entries


def _parse_doubles(source: str, member_index: MemberIndex) -> list[ScoreEntry]:
    """Parse four paired placements used by the eight-player doubles room."""
    entries = _parse_ranked_entries(
        source,
        member_index,
        point_values={1: 8, 2: 6, 3: 4, 4: 2},
    )
    counts = Counter(entry.rank for entry in entries)
    # A normal singles message also contains ranks 1..4. Only claim the
    # template when at least one placement is repeated, which is the defining
    # doubles signal; malformed doubles still surface through the final
    # participant/rank validation instead of falling into overlay parsing.
    return entries if any(count > 1 for count in counts.values()) else []


def _parse_weekday(source: str, member_index: MemberIndex) -> list[ScoreEntry]:
    return _parse_ranked_entries(
        source,
        member_index,
        point_values={rank: 9 - rank for rank in range(1, 9)},
    )


def _match_payload(match: MatchResult) -> dict[str, Any]:
    return {
        "input_id": match.input_id,
        "match_method": match.method,
        "confidence": round(match.confidence, 3),
        "candidates": list(match.candidates),
    }


def _has_weekday_header(source: str) -> bool:
    return WEEKDAY_HEADER in source or GROUP_CAR_WEEKDAY_HEADER_RE.search(source) is not None


def _has_weekend_header(source: str) -> bool:
    return WEEKEND_HEADER_RE.search(unicodedata.normalize("NFKC", source)) is not None


@dataclass(frozen=True)
class TemplateRevision:
    message_key: str
    sender_username: str
    sender_room_nickname: str
    created_at: int
    source: str
    normalized_source: str
    header_key: str
    captain_id: str
    car_number: str


@dataclass(frozen=True)
class RelaySnapshot:
    message_key: str
    sender_username: str
    created_at: int
    label: str
    entries: tuple[str, ...]
    member_usernames: tuple[str, ...]

    @property
    def captain_id(self) -> str:
        return self.entries[0] if self.entries else ""


def _template_header(
    source: str, *, preserve_battle_id: bool = False,
) -> tuple[str, str, str] | None:
    def captain_identity(value: str) -> str:
        return (
            extract_battle_id(value)
            if preserve_battle_id and extract_battle_id(value)
            else normalize_identifier(room_id(value))
        )

    def captain_and_car(header: str, *, legacy_number: bool = True) -> tuple[str, str]:
        captain_part = header.split("队长", 1)[1] if "队长" in header else ""
        captain_part = captain_part.strip().lstrip(":：").strip()
        # An explicitly separated ordinal belongs to the car, not the name.
        # Require whitespace so a real nickname ending in "第二车" is kept.
        ordinal = re.fullmatch(
            r"(.+?)\s+第\s*([一二三四五六七八九十百0-9]+)\s*车\s*[🚗!！。]*\s*",
            captain_part,
        )
        if ordinal:
            return captain_identity(ordinal.group(1)), ordinal.group(2)
        # Match labels may follow the captain name, for example
        # "队长 大白鼠 bo5 第一局". They identify the game rather than the
        # captain and must not poison captain resolution.
        round_suffix = re.fullmatch(
            r"(.+?)\s+(?:bo\s*\d+\s*)?第\s*[一二三四五六七八九十百0-9]+\s*"
            r"(?:局|场|把)\s*[🚗!！。]*\s*",
            captain_part,
            flags=re.IGNORECASE,
        )
        if round_suffix:
            return captain_identity(round_suffix.group(1)), ""
        # A formal BattleTag after 队长 is an identity, not a legacy car
        # number. Keep only its name part for the captain-ID column.
        if extract_battle_id(captain_part):
            return captain_identity(captain_part), ""
        car_match = re.match(r"^(.*?)(\d{3})$", normalize(captain_part))
        if car_match and legacy_number:
            return normalize_identifier(car_match.group(1)), car_match.group(2)
        return normalize_identifier(captain_part), ""

    source = strip_mentions(source)
    # Result IDs may contain template keywords; only metadata lines can name
    # the template or captain. Preserve the traditional header parsing below.
    lines = [
        line.strip()
        for line in source.splitlines()
        if line.strip()
        and BATTLETAG_PAIR_RE.fullmatch(line.strip()) is None
        and RANKED_ENTRY_RE.match(line.strip()) is None
    ]
    for index, line in enumerate(lines):
        if _has_weekend_header(line):
            header = line
            if line == WEEKEND_HEADER and index + 1 < len(lines) and lines[index + 1].startswith("队长"):
                header = f"{line}{lines[index + 1]}"
            captain_id, car_number = captain_and_car(header)
            return normalize(header), captain_id, car_number
        if _has_weekday_header(line):
            if WEEKDAY_HEADER in line and "队长" not in line:
                suffix = line.split(WEEKDAY_HEADER, 1)[1].strip().lstrip(":：").strip()
                captain_id, car_number = captain_and_car(
                    f"队长{suffix}", legacy_number=False
                ) if suffix else ("", "")
            else:
                captain_id, car_number = captain_and_car(line)
            return normalize(line), captain_id, car_number
    # Modern/free-form ranking templates often use an arbitrary title followed
    # by a plain "队长xxx" clause. WeChat users frequently omit the whitespace
    # before 队长 (for example "下午档队长还是想玩海盗战"), so do not require a
    # word boundary here. Scoring already accepts these templates from their
    # eight rank rows; captain extraction must be equally permissive.
    for line in lines:
        captain_line = re.search(r"队长\s*[:：]?\s*(.+)$", line)
        if not captain_line:
            continue
        captain_id, car_number = captain_and_car(
            f"队长{captain_line.group(1)}", legacy_number=False
        )
        if captain_id:
            return normalize(line), captain_id, car_number
    return None


def _car_captain_id(
    source: str,
    relay_chain: list[RelaySnapshot],
    *,
    preserve_battle_id: bool = False,
) -> str:
    """Resolve captain from an explicit template value, then relay player No. 1."""
    header = _template_header(source, preserve_battle_id=preserve_battle_id)
    if header and header[1]:
        return header[1]
    if relay_chain:
        captain = _chain_roster(relay_chain).captain_id
        return captain if preserve_battle_id else room_id(captain).strip()
    # A score table can be relayed by another player.  With neither an explicit
    # captain nor a usable relay, leave the captain pending instead of guessing
    # from the final message sender.
    return ""


def _parse_template_revisions(
    rows: Iterable[sqlite3.Row | dict[str, Any]],
) -> list[TemplateRevision]:
    revisions: list[TemplateRevision] = []
    for row in rows:
        if not bool(row["is_valid"]) or int(row["local_type"]) not in (1, 2):
            continue
        source = _source_text(str(row["raw_content"] or ""), str(row["content"] or ""))
        header = _template_header(source)
        if not header:
            continue
        header_key, captain_id, car_number = header
        revisions.append(
            TemplateRevision(
                message_key=str(row["message_key"]),
                sender_username=str(row["sender_username"] or ""),
                sender_room_nickname=str(row["sender_room_nickname"] or ""),
                created_at=int(row["created_at"]),
                source=source,
                normalized_source=normalize_identifier(strip_mentions(source)),
                header_key=header_key,
                captain_id=captain_id,
                car_number=car_number,
            )
        )
    return revisions


def _parse_relay_snapshots(
    rows: Iterable[sqlite3.Row | dict[str, Any]],
    member_index: MemberIndex,
) -> list[RelaySnapshot]:
    snapshots: list[RelaySnapshot] = []
    # Registrations contain exactly eight numbered seats. A label such as
    # "9.3早起第一把" must remain context, not become a fake ninth entry whose
    # captured text ("3早起第一把") is then mistaken for the captain.
    entry_re = re.compile(r"^\s*([1-8])\s*[.、]\s*(.+?)\s*$")
    for row in rows:
        if not bool(row["is_valid"]):
            continue
        source = _source_text(str(row["raw_content"] or ""), str(row["content"] or ""))
        if "#接龙" not in source:
            continue
        entries: list[str] = []
        label_lines: list[str] = []
        seen_entry = False
        for line in source.splitlines():
            if "#接龙" in line:
                continue
            match = entry_re.match(line)
            if match:
                seen_entry = True
                entries.append(match.group(2).strip())
            elif not seen_entry and line.strip():
                label_lines.append(line.strip())
        if not entries:
            continue
        usernames: list[str] = []
        for entry in entries:
            match = member_index.resolve(entry)
            usernames.append(match.member.username if match.member else "")
        snapshots.append(
            RelaySnapshot(
                message_key=str(row["message_key"]),
                sender_username=str(row["sender_username"] or ""),
                created_at=int(row["created_at"]),
                label=normalize_identifier("".join(label_lines)),
                entries=tuple(entries),
                member_usernames=tuple(usernames),
            )
        )
    return snapshots


def _identifier_similarity(left: str, right: str) -> float:
    left_battle_id, right_battle_id = extract_battle_id(left), extract_battle_id(right)
    if left_battle_id and right_battle_id:
        return float(_identity_lookup_key(left_battle_id) == _identity_lookup_key(right_battle_id))
    left_key = normalize_identifier(left)
    right_key = normalize_identifier(room_id(right))
    if not left_key or not right_key:
        return 0.0
    if left_key == right_key:
        return 1.0
    if left_key in right_key or right_key in left_key:
        return 0.92
    if len(left_key) >= 4 and _is_subsequence(left_key, right_key):
        return 0.84
    return SequenceMatcher(None, left_key, right_key).ratio()


def _related_revision_chain(
    record: ScoreRecord,
    revisions: list[TemplateRevision],
    *,
    lower_bound: int | None = None,
) -> list[TemplateRevision]:
    record_header = _template_header(record.source_text)
    if not record_header:
        return []
    header_key, _, car_number = record_header
    effective_lower_bound = (
        record.created_at - 7200 if lower_bound is None else lower_bound
    )
    candidates = [
        revision
        for revision in revisions
        if revision.header_key == header_key
        and effective_lower_bound <= revision.created_at <= record.created_at
    ]
    if not candidates:
        return []
    input_keys = [normalize_identifier(entry.input_id) for entry in record.entries]
    related = []
    for revision in candidates:
        overlap = sum(key in revision.normalized_source for key in input_keys if key)
        if (
            (car_number and revision.car_number == car_number)
            or overlap >= 3
            or revision.message_key == record.message_key
        ):
            related.append(revision)
    return sorted(related, key=lambda item: (item.created_at, item.message_key))


def _partition_revision_chains(
    records: Iterable[ScoreRecord],
    revisions: list[TemplateRevision],
) -> dict[str, list[TemplateRevision]]:
    previous_final_by_header: dict[str, int] = {}
    chains: dict[str, list[TemplateRevision]] = {}
    for record in sorted(records, key=lambda item: (item.created_at, item.message_key)):
        header = _template_header(record.source_text)
        header_key = header[0] if header else ""
        lower_bound = previous_final_by_header.get(header_key, record.created_at - 7200) + (
            1 if header_key in previous_final_by_header else 0
        )
        chains[record.message_key] = _related_revision_chain(
            record,
            revisions,
            lower_bound=lower_bound,
        )
        previous_final_by_header[header_key] = record.created_at
    return chains


def _context_revision_chains(
    records: Iterable[ScoreRecord],
    revisions: list[TemplateRevision],
    *,
    correction_window_seconds: int = 600,
) -> dict[str, list[TemplateRevision]]:
    """Revision history for context matching, bounded by the previous car.

    Unlike :func:`_partition_revision_chains`, this runs before duplicate
    removal. A resend or quick correction of the same car keeps the shared
    fill-in history, while an earlier *different* car with the same header
    (other participants, older than the correction window) must not lend its
    revisions as identity evidence to the next one.
    """
    chains: dict[str, list[TemplateRevision]] = {}
    earlier_by_header: dict[str, list[ScoreRecord]] = {}
    for record in sorted(records, key=lambda item: (item.created_at, item.message_key)):
        header = _template_header(record.source_text)
        earlier = earlier_by_header.setdefault(header[0] if header else "", [])
        lower_bound = record.created_at - 7200
        previous_car = next(
            (
                item for item in reversed(earlier)
                if item.participant_signature != record.participant_signature
                and record.created_at - item.created_at > correction_window_seconds
            ),
            None,
        )
        if previous_car is not None:
            lower_bound = max(lower_bound, previous_car.created_at + 1)
        chains[record.message_key] = _related_revision_chain(
            record, revisions, lower_bound=lower_bound,
        )
        earlier.append(record)
    return chains


def _build_relay_chains(relays: Iterable[RelaySnapshot]) -> list[list[RelaySnapshot]]:
    """Group relay snapshots into one chain per roster registration."""
    by_label: dict[str, list[RelaySnapshot]] = {}
    for relay in relays:
        by_label.setdefault(relay.label, []).append(relay)
    chains: list[list[RelaySnapshot]] = []
    for label_relays in by_label.values():
        label_relays.sort(key=lambda item: (item.created_at, item.message_key))
        current: list[RelaySnapshot] = []
        maximum_entries = 0
        for relay in label_relays:
            gap = relay.created_at - current[-1].created_at if current else 0
            starts_new_chain = bool(current) and (
                gap > 600
                or (len(relay.entries) <= 2 and maximum_entries >= 4)
                # A completed 8-player roster followed by another full list is the
                # next car, not an edit of the same 接龙.
                or (maximum_entries >= 8 and len(relay.entries) >= 8)
            )
            if starts_new_chain:
                chains.append(current)
                current = []
                maximum_entries = 0
            current.append(relay)
            maximum_entries = max(maximum_entries, len(relay.entries))
        if current:
            chains.append(current)
    return sorted(chains, key=lambda chain: (chain[0].created_at, chain[0].message_key))


def _chain_roster(chain: list[RelaySnapshot]) -> RelaySnapshot:
    """The most complete snapshot of a chain carries the final roster."""
    return max(chain, key=lambda relay: (len(relay.entries), relay.created_at))


def _score_relay_chain(
    record: ScoreRecord,
    chain: list[RelaySnapshot],
    captain_id: str,
    car_number: str,
) -> float | None:
    roster = _chain_roster(chain)
    if not (record.created_at - 7200 <= chain[0].created_at <= record.created_at):
        return None
    if car_number and roster.label.isdigit() and roster.label != car_number:
        return None
    overlap = 0.0
    for entry in record.entries:
        entry_scores = [
            _identifier_similarity(entry.input_id, relay_name) for relay_name in roster.entries
        ]
        if entry.member and entry.member.username in roster.member_usernames:
            overlap += 1.0
        elif max(entry_scores, default=0.0) >= 0.72:
            overlap += 0.8
    if overlap < 3:
        return None
    captain_bonus = _identifier_similarity(captain_id, roster.captain_id)
    completeness = min(len(roster.entries), 8) / 8
    # A roster is registered before the game starts, so a car that runs long
    # legitimately scores an hour after its relay. The age penalty is therefore
    # bounded: it breaks ties between similar rosters but must never let a
    # nearby unrelated relay outrank the roster this car was actually built on.
    gap = max(0, record.created_at - chain[-1].created_at)
    time_penalty = min(gap / RELAY_TIME_SCALE_SECONDS, RELAY_MAXIMUM_TIME_PENALTY)
    return overlap + captain_bonus + completeness - time_penalty


def _assign_relay_chains(
    records: Iterable[ScoreRecord],
    relays: Iterable[RelaySnapshot],
) -> dict[str, list[RelaySnapshot]]:
    """Assign each car the relay chain it was built on, best match first.

    A chain belongs to at most one car. Consecutive games often reuse seven of
    the same eight players; sharing that roster made 车次表 show an identical
    接龙 for both cars, and hid the later car's own registration.
    """
    chains = _build_relay_chains(relays)
    record_list = list(records)
    scored: list[tuple[float, str, int]] = []
    for record in record_list:
        header = _template_header(record.source_text)
        car_number = record.car_number or (header[2] if header else "")
        for index, chain in enumerate(chains):
            # The assignment is not known yet, so captain fallback must use
            # the candidate chain currently being scored. This also preserves
            # the rule that a final template without a captain uses relay No. 1.
            captain_id = _car_captain_id(record.source_text, chain)
            score = _score_relay_chain(record, chain, captain_id, car_number)
            if score is not None:
                scored.append((score, record.message_key, index))
    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    assignment: dict[str, list[RelaySnapshot]] = {}
    owners: dict[int, str] = {}
    for _, message_key, index in scored:
        if message_key in assignment or index in owners:
            continue
        assignment[message_key] = chains[index]
        owners[index] = message_key
    return assignment


def _standalone_score_record_keys(
    records: Iterable[ScoreRecord],
    revisions: list[TemplateRevision],
    relays: list[RelaySnapshot],
) -> set[str]:
    """Return final score messages with neither relay nor score-fill history."""
    record_list = list(records)
    revision_chains = _partition_revision_chains(record_list, revisions)
    relay_chains = _assign_relay_chains(record_list, relays)
    return {
        record.message_key
        for record in record_list
        if not relay_chains.get(record.message_key)
        and not any(
            revision.message_key != record.message_key
            for revision in revision_chains.get(record.message_key, [])
        )
    }


def _four_player_relay_supports_record(
    record: ScoreRecord,
    chain: list[RelaySnapshot] | None,
) -> bool:
    """Prove that four named ranks plus four X values form a complete car.

    A four-seat snapshot by itself may merely be an unfinished eight-player
    relay. Requiring every named score entry to match a distinct relay seat
    ties the exception to the final report and avoids blessing unrelated or
    partially filled cars.
    """
    if record.template_type != "weekday_ranking" or not chain:
        return False
    named = [entry for entry in record.entries if not entry.is_unknown_placeholder]
    unknown = [entry for entry in record.entries if entry.is_unknown_placeholder]
    roster = _chain_roster(chain)
    if len(named) != 4 or len(unknown) != 4 or len(roster.entries) != 4:
        return False

    candidates: list[set[int]] = []
    for entry in named:
        matches = {
            index
            for index, relay_name in enumerate(roster.entries)
            if (
                entry.member is not None
                and index < len(roster.member_usernames)
                and bool(roster.member_usernames[index])
                and entry.member.username == roster.member_usernames[index]
            )
            or _identifier_similarity(entry.input_id, relay_name) >= 0.72
        }
        if not matches:
            return False
        candidates.append(matches)

    def assign(index: int, used: set[int]) -> bool:
        if index == len(candidates):
            return True
        return any(
            assign(index + 1, {*used, seat})
            for seat in candidates[index] - used
        )

    return assign(0, set())


def _relay_completion_timestamp_for_record(
    record: ScoreRecord,
    chain: list[RelaySnapshot],
) -> int | None:
    expected = 4 if record.complete_four_player_relay else 8
    completed = [relay.created_at for relay in chain if len(relay.entries) >= expected]
    return min(completed) if completed else None


def _context_evidence_for_entry(
    entry: ScoreEntry,
    record: ScoreRecord,
    chain: list[TemplateRevision],
    relay: RelaySnapshot | None,
    member_index: MemberIndex,
) -> list[tuple[Member, str, float, str]]:
    evidence: list[tuple[Member, str, float, str]] = []
    input_key = normalize_identifier(entry.input_id)
    raw_score = 9 - entry.rank

    if chain:
        header = _template_header(record.source_text)
        captain_id = header[1] if header else ""
        if _identifier_similarity(entry.input_id, captain_id) >= 0.72:
            captain_member = member_index.member_for_username(chain[0].sender_username)
            if captain_member and _identifier_similarity(entry.input_id, captain_member.display_name) >= 0.55:
                evidence.append(
                    (
                        captain_member,
                        "context_captain_sender",
                        0.97,
                        f"队长模板首次由 {captain_member.display_name} 发送",
                    )
                )

        assignment_token = f"{input_key}{raw_score}"
        assignment_revisions = [
            revision for revision in chain if assignment_token in revision.normalized_source
        ]
        if assignment_revisions:
            first_assignment = assignment_revisions[0]
            sender = member_index.member_for_username(first_assignment.sender_username)
            if sender:
                similarity = _identifier_similarity(entry.input_id, sender.display_name)
                if similarity >= 0.55:
                    confidence = 0.97 if similarity >= 0.90 else 0.90 if similarity >= 0.70 else 0.78
                    evidence.append(
                        (
                            sender,
                            "context_score_fill_sender",
                            confidence,
                            f"{first_assignment.sender_room_nickname} 首次发送了该 ID 的 {raw_score} 分版本",
                        )
                    )

        containing = [revision for revision in chain if input_key and input_key in revision.normalized_source]
        if containing:
            first_index = chain.index(containing[0])
            if first_index > 0 and input_key not in chain[first_index - 1].normalized_source:
                sender = member_index.member_for_username(containing[0].sender_username)
                similarity = (
                    _identifier_similarity(entry.input_id, sender.display_name)
                    if sender
                    else 0.0
                )
                # The person reposting/finalising a shared template is often
                # helping somebody else.  "First introduced this ID" is only
                # identity evidence when the sender's own nickname resembles
                # that ID; even then it remains weaker than an exact/unique
                # member-table match.
                if sender and similarity >= 0.55:
                    confidence = (
                        0.82 if similarity >= 0.90
                        else 0.78 if similarity >= 0.70
                        else 0.68
                    )
                    evidence.append(
                        (
                            sender,
                            "context_name_introducer",
                            confidence,
                            f"{containing[0].sender_room_nickname} 首次把该 ID 写入同车模板",
                        )
                    )

    if relay:
        relay_candidates: list[tuple[float, int]] = []
        for index, relay_name in enumerate(relay.entries):
            score = _identifier_similarity(entry.input_id, relay_name)
            if entry.member and index < len(relay.member_usernames):
                if relay.member_usernames[index] == entry.member.username:
                    score = max(score, 0.94)
            relay_candidates.append((score, index))
        relay_candidates.sort(reverse=True)
        if relay_candidates and relay_candidates[0][0] >= 0.55:
            score, index = relay_candidates[0]
            username = relay.member_usernames[index] if index < len(relay.member_usernames) else ""
            member = member_index.member_for_username(username)
            if member and (len(relay_candidates) == 1 or score - relay_candidates[1][0] >= 0.08):
                confidence = 0.95 if score >= 0.90 else 0.86 if score >= 0.72 else 0.74
                evidence.append(
                    (
                        member,
                        "context_relay_roster",
                        confidence,
                        f"邻近接龙名单命中 {relay.entries[index]}",
                    )
                )
    if explicit_battle_id := extract_battle_id(entry.input_id):
        # A bare relay/sender label can suggest a namesake despite a full tag
        # in the score. Validate the resolved member, not just the label.
        evidence = [item for item in evidence if item[0].matches_battle_id(explicit_battle_id)]
    return evidence


def _infer_single_pending_from_relay(
    entries: list[ScoreEntry],
    relay: RelaySnapshot | None,
    member_index: MemberIndex,
) -> list[ScoreEntry]:
    """Confirm one pending score ID when an eight-player relay leaves one member."""
    if len(entries) != 8 or relay is None:
        return entries

    pending_indexes = [
        index for index, entry in enumerate(entries) if not entry.is_confirmed
    ]
    known_entries = [entry for entry in entries if entry.is_confirmed]
    known_usernames = {
        entry.member.username for entry in known_entries if entry.member is not None
    }
    if len(pending_indexes) != 1 or len(known_entries) != 7 or len(known_usernames) != 7:
        return entries
    # A complete relay can contain a duplicated/stale line after concurrent
    # edits. Judge completeness by the resolved unique roster rather than the
    # raw line count; inference remains safe only when that roster is exactly 8.
    roster_usernames = {username for username in relay.member_usernames if username}
    if len(roster_usernames) != 8 or not known_usernames.issubset(roster_usernames):
        return entries
    missing_usernames = roster_usernames - known_usernames
    if len(missing_usernames) != 1:
        return entries
    member = member_index.member_for_username(next(iter(missing_usernames)))
    if member is None:
        return entries

    evidence = f"接龙8人减去已识别7人，唯一剩余 {member.display_name}"
    pending_index = pending_indexes[0]
    pending_entry = entries[pending_index]
    if extract_battle_id(pending_entry.input_id) and not member.matches_battle_id(pending_entry.input_id):
        return entries
    # A duplicate score row is deliberately left pending even when the relay
    # identifies the omitted eighth player. The score report itself assigned
    # two placements to one player, so silently substituting the relay member
    # would hide a result that the operator still needs to verify.
    if pending_entry.pending_reason:
        return entries
    entries[pending_index] = replace(
        pending_entry,
        member=member,
        match_method="context_relay_difference",
        match_confidence=1.0,
        match_candidates=(),
        base_suggestion=member.display_name,
        match_evidence=(*pending_entry.match_evidence, evidence),
        match_rules=(
            *pending_entry.match_rules,
            ("context_relay_difference", 1.0, evidence),
        ),
    )
    return entries


def enhance_records_with_context(
    records: Iterable[ScoreRecord],
    all_rows: Iterable[sqlite3.Row | dict[str, Any]],
    member_index: MemberIndex,
    progress: Callable[[int, int], None] | None = None,
    *,
    correction_window_seconds: int = 600,
) -> list[ScoreRecord]:
    rows = list(all_rows)
    revisions = _parse_template_revisions(rows)
    relays = _parse_relay_snapshots(rows, member_index)
    enhanced: list[ScoreRecord] = []
    record_list = list(records)
    relay_chains = _assign_relay_chains(record_list, relays)
    revision_chains = _context_revision_chains(
        record_list, revisions, correction_window_seconds=correction_window_seconds,
    )
    for record_index, record in enumerate(record_list, start=1):
        chain = revision_chains.get(record.message_key, [])
        relay_chain = relay_chains.get(record.message_key)
        relay = _chain_roster(relay_chain) if relay_chain else None
        entries: list[ScoreEntry] = []
        for entry in record.entries:
            if entry.is_unknown_placeholder:
                entries.append(entry)
                continue
            if entry.is_confirmed:
                entries.append(entry)
                continue
            context = _context_evidence_for_entry(entry, record, chain, relay, member_index)
            votes: dict[str, list[tuple[Member, str, float, str]]] = {}
            if entry.member:
                votes.setdefault(entry.member.username, []).append(
                    (
                        entry.member,
                        entry.match_method,
                        entry.match_confidence,
                        f"成员表基础匹配：{entry.match_method}",
                    )
                )
            for item in context:
                votes.setdefault(item[0].username, []).append(item)
            if not votes:
                entries.append(entry)
                continue
            ranked = sorted(
                votes.values(),
                key=lambda group: (sum(item[2] for item in group), max(item[2] for item in group)),
                reverse=True,
            )
            best_group = ranked[0]
            best_score = sum(item[2] for item in best_group)
            second_score = sum(item[2] for item in ranked[1]) if len(ranked) > 1 else 0.0
            if len(ranked) > 1 and best_score - second_score < 0.15:
                candidates = tuple(group[0][0].display_name for group in ranked[:6])
                entries.append(
                    replace(
                        entry,
                        member=None,
                        match_method="context_conflict",
                        match_confidence=0.0,
                        match_candidates=candidates,
                        match_evidence=tuple(item[3] for item in best_group),
                        match_rules=tuple(
                            (item[1], item[2], item[3]) for item in best_group
                        ),
                    )
                )
                continue
            member = best_group[0][0]
            confidence = min(0.99, max(item[2] for item in best_group) + 0.02 * (len(best_group) - 1))
            primary = max(best_group, key=lambda item: item[2])
            candidates = tuple(
                dict.fromkeys(
                    [*entry.match_candidates, *[group[0][0].display_name for group in ranked[1:6]]]
                )
            )
            entries.append(
                replace(
                    entry,
                    member=member,
                    match_method=primary[1],
                    match_confidence=confidence,
                    match_candidates=candidates,
                    match_evidence=tuple(item[3] for item in best_group),
                    match_rules=tuple(
                        (item[1], item[2], item[3])
                        for item in sorted(best_group, key=lambda item: item[2], reverse=True)
                    ),
                )
            )
        record.entries = _infer_single_pending_from_relay(
            entries,
            relay,
            member_index,
        )
        enhanced.append(record)
        if progress:
            progress(record_index, len(record_list))
    return enhanced


def _cross_room_result_matches(left: ScoreRecord, right: ScoreRecord) -> bool:
    """Only exact result copies, never fuzzy identity/roster-only matches."""
    if (
        left.template_type != right.template_type
        or left.title_signature != right.title_signature
    ):
        return False
    entry_key = lambda entry: (
        entry.rank,
        entry.identity_key if not entry.is_unknown_placeholder else normalize_identifier(entry.input_id),
    )
    for a, b in zip(sorted(left.entries, key=entry_key),
                    sorted(right.entries, key=entry_key), strict=True):
        if a.is_unknown_placeholder or b.is_unknown_placeholder:
            return False
        if (a.rank, a.points) != (b.rank, b.points):
            return False
        if a.is_confirmed or b.is_confirmed:
            # An unresolved homonym must not bridge two different BattleTags.
            if not (a.is_confirmed and b.is_confirmed) or a.identity_key != b.identity_key:
                return False
        elif normalize_identifier(a.input_id) != normalize_identifier(b.input_id):
            return False
        # Equal overlay sums alone do not prove the pair assignments match.
        if a.pair_index is not None or b.pair_index is not None:
            if sorted(e.rank for e in left.entries if e.pair_index == a.pair_index) != sorted(
                e.rank for e in right.entries if e.pair_index == b.pair_index
            ):
                return False
    return True


def _deduplicate_cross_room_records(
    connection: sqlite3.Connection,
    room_username: str,
    records: list[ScoreRecord],
    member_index: MemberIndex,
    aliases: AliasTable | dict[str, str] | None,
    confirmed_messages: set[tuple[str, str]],
    window_seconds: int,
    invalidated_messages: set[tuple[str, str]] = frozenset(),
) -> tuple[list[ScoreRecord], list[ScoreRecord]]:
    """Database-wide decision, also when exporting just one room or one day.

    Compare pre-context records on both sides: a relay available only in one
    room must not produce asymmetric decisions. Read only valid mentioned text
    in the relevant time window, and never run peer context/fuzzy analysis in
    a recursive analyze_points call. MemberIndex caches repeated resolutions.
    """
    if not records or window_seconds <= 0:
        return records, []
    message_columns = {
        str(row[1]) for row in connection.execute("pragma table_info(messages)").fetchall()
    }
    self_sent_expression = "is_self_sent" if "is_self_sent" in message_columns else "0"
    rows = connection.execute(
        f"""
        select room_username, message_key, sender_username, sender_room_nickname,
               created_at, content, raw_content,
               {self_sent_expression} as is_self_sent
        from messages
        where created_at >= ? and created_at <= ? and is_valid = 1
          and local_type in (1, 2)
          and (instr(content, '@') or instr(content, '＠')
               or instr(raw_content, '@') or instr(raw_content, '＠'))
        order by created_at, room_username, message_key
        """,
        (max(0, min(r.created_at for r in records) - window_seconds),
         max(r.created_at for r in records) + window_seconds),
    )
    indexes = {room_username: member_index}
    local = {r.message_key: r for r in records}
    candidates: list[tuple[int, str, str, ScoreRecord]] = []
    for row in rows:
        if bool(row["is_self_sent"]):
            continue
        room = str(row["room_username"])
        # A manually voided peer is as invalid as a recalled one; it must not
        # become the surviving copy that suppresses this room's record.
        if (room, str(row["message_key"])) in invalidated_messages:
            continue
        if not is_scoring_candidate_text(
            str(row["raw_content"] or ""), str(row["content"] or ""),
        ):
            continue
        try:
            if room == room_username and row["message_key"] in local:
                record = local[row["message_key"]]
            else:
                if room not in indexes:
                    indexes[room] = MemberIndex.from_database(connection, room, aliases)
                record = parse_score_message(row, indexes[room])
                if (room, record.message_key) in confirmed_messages:
                    record.scoring_hold_reason = ""
        except ParseError:
            continue
        candidates.append((record.created_at, room, record.message_key, record))
    timestamps = [item[0] for item in candidates]
    kept, duplicates = [], []
    # Do not mutate hold flags during comparison: traversal order must not
    # decide whether a copied abnormal mention gets counted.
    holds = {(room, key): record.scoring_hold_reason for _, room, key, record in candidates}
    for record in records:
        nearby = candidates[
            bisect_left(timestamps, record.created_at - window_seconds):
            bisect_right(timestamps, record.created_at + window_seconds)
        ]
        matches = [item for item in nearby if item[1] != room_username
                   and _cross_room_result_matches(record, item[3])]
        newer = [item for item in matches
                 if item[:3] > (record.created_at, room_username, record.message_key)]
        if newer:
            _, winner_room, winner_key, _ = max(newer, key=lambda item: item[:3])
            record.deduplication_reason = "cross_room_exact_result"
            record.duplicate_of_room = winner_room
            record.duplicate_of_message = winner_key
            duplicates.append(record)
        else:
            # A forward must not silently bypass a held mention. The surviving
            # car remains pending until the abnormal source is explicitly released.
            record.scoring_hold_reason = "；".join(dict.fromkeys(
                reason for reason in [holds[(room_username, record.message_key)],
                    *(holds[(room, key)] for _, room, key, _ in matches)] if reason
            ))
            kept.append(record)
    return kept, duplicates


def analyze_points(
    connection: sqlite3.Connection,
    room_username: str,
    start_timestamp: int,
    end_timestamp: int,
    *,
    timezone: ZoneInfo,
    aliases: AliasTable | dict[str, str] | None = None,
    duplicate_window_seconds: int = 600,
    trust_context: bool = False,
    progress: Callable[[int, str], None] | None = None,
    score_confirmations_path: Path = SCORE_CONFIRMATIONS,
    score_invalidations_path: Path = SCORE_INVALIDATIONS,
    captain_confirmations_path: Path = CAPTAIN_CONFIRMATIONS,
    compact: bool = False,
) -> dict[str, Any]:
    def notify(percent: int, message: str) -> None:
        if progress:
            progress(max(0, min(100, percent)), message)

    notify(2, "Loading group members")
    source_aliases = aliases
    member_index = MemberIndex.from_database(connection, room_username, aliases)
    aliases = member_index.alias_table
    notify(5, "Loading messages")
    # The context window contains the selected period. Fetch it once, then
    # slice the selected messages in memory instead of issuing the same SQL
    # query twice for every room/day.
    message_columns = {
        str(row[1]) for row in connection.execute("pragma table_info(messages)").fetchall()
    }
    self_sent_expression = "is_self_sent" if "is_self_sent" in message_columns else "0"
    context_rows = connection.execute(
        f"""
        select message_key, sender_username, sender_room_nickname, created_at,
               content, raw_content, local_type, sort_seq, is_valid, invalid_reason,
               {self_sent_expression} as is_self_sent
        from messages
        where room_username = ? and created_at >= ? and created_at < ?
        order by created_at, sort_seq
        """,
        (room_username, max(0, start_timestamp - 7200), end_timestamp),
    ).fetchall()
    self_declared_battle_ids = member_index.enrich_battle_ids_from_self_declarations(
        context_rows
    )
    all_rows = [
        row for row in context_rows
        if int(row["created_at"]) >= start_timestamp
    ]
    rows = [
        row
        for row in all_rows
        if int(row["local_type"]) in (1, 2)
        and not bool(row["is_self_sent"])
        and is_scoring_candidate_text(
            str(row["raw_content"] or ""), str(row["content"] or ""),
        )
    ]
    notify(
        12,
        f"Loaded {len(all_rows)} messages; {len(rows)} scoring candidates; "
        f"{self_declared_battle_ids} self-declared BattleTags",
    )

    parsed: list[ScoreRecord] = []
    confirmed_messages = load_score_confirmations(score_confirmations_path)
    invalidated_messages = load_score_invalidations(score_invalidations_path)
    captain_confirmations = load_captain_confirmations(captain_confirmations_path)
    rejected: list[dict[str, Any]] = []
    for row_index, row in enumerate(rows, start=1):
        if (room_username, str(row["message_key"])) in invalidated_messages:
            rejected.append(_rejected_payload(row, "message_invalid:manual_void"))
            continue
        if not bool(row["is_valid"]):
            rejected.append(_rejected_payload(row, f"message_invalid:{row['invalid_reason']}"))
            continue
        try:
            record = parse_score_message(row, member_index)
            if (room_username, record.message_key) in confirmed_messages:
                record.scoring_hold_reason = ""
            parsed.append(record)
        except ParseError as error:
            rejected.append(_rejected_payload(row, error.reason, error.details))
        if rows and (row_index == len(rows) or row_index % 10 == 0):
            notify(
                12 + int(13 * row_index / len(rows)),
                f"Parsing scoring candidates {row_index}/{len(rows)}",
            )

    notify(25, "Checking cross-room duplicate results")
    parsed, cross_room_duplicates = _deduplicate_cross_room_records(
        connection, room_username, parsed, member_index, source_aliases,
        confirmed_messages, duplicate_window_seconds, invalidated_messages,
    )
    parsed, single_unknown_duplicates = _deduplicate_single_unknown_corrections(
        parsed
    )
    parsed, raw_input_duplicates = _deduplicate_same_input_ids(
        parsed, duplicate_window_seconds
    )
    notify(25, f"Cross-room duplicates: {len(cross_room_duplicates)}; matching context for {len(parsed)} records")
    parsed = enhance_records_with_context(
        parsed,
        context_rows,
        member_index,
        progress=lambda completed, total: notify(
            25 + int(35 * completed / max(1, total)),
            f"Matching context {completed}/{total}",
        ),
        correction_window_seconds=duplicate_window_seconds,
    )
    relay_snapshots = _parse_relay_snapshots(context_rows, member_index)
    revision_snapshots = _parse_template_revisions(context_rows)
    standalone_score_keys = _standalone_score_record_keys(
        parsed,
        revision_snapshots,
        relay_snapshots,
    )
    notify(62, "Deduplicating records")
    structurally_valid, deduplicated = deduplicate_records(
        parsed,
        duplicate_window_seconds,
        standalone_message_keys=standalone_score_keys,
    )
    deduplicated.extend(raw_input_duplicates)
    deduplicated.extend(single_unknown_duplicates)
    deduplicated.extend(cross_room_duplicates)

    # Relay chains are exclusive to one logical car. When two final messages
    # repeat the same result, the pre-dedup assignment can belong to the copy
    # that is subsequently superseded. Reassign the surviving records before
    # the 7-known-plus-1-pending exclusion rule is evaluated.
    surviving_relay_chains = _assign_relay_chains(structurally_valid, relay_snapshots)
    for record in structurally_valid:
        relay_chain = surviving_relay_chains.get(record.message_key)
        if relay_chain:
            record.entries = _infer_single_pending_from_relay(
                record.entries,
                _chain_roster(relay_chain),
                member_index,
            )
        record.complete_four_player_relay = _four_player_relay_supports_record(
            record,
            relay_chain,
        )

    def accepted(entry: ScoreEntry) -> bool:
        return _entry_accepted(entry, trust_context)

    def entries_requiring_confirmation(record: ScoreRecord) -> list[ScoreEntry]:
        return [
            entry
            for entry in record.entries
            if (
                not entry.is_unknown_placeholder
                or bool(entry.pending_reason)
                or not record.complete_four_player_relay
            )
        ]

    def entry_pending(entry: ScoreEntry) -> bool:
        return entry.is_unknown_placeholder or not accepted(entry)

    pending = [
        record
        for record in structurally_valid
        if record.scoring_hold_reason
        or any(entry_pending(entry) for entry in entries_requiring_confirmation(record))
    ]
    kept = [
        record
        for record in structurally_valid
        if not record.scoring_hold_reason
        and all(not entry_pending(entry) for entry in entries_requiring_confirmation(record))
    ]
    notify(
        68,
        f"Linking {len(relay_snapshots)} relay snapshots and {len(revision_snapshots)} score revisions",
    )
    revision_chains = _partition_revision_chains(structurally_valid, revision_snapshots)
    relay_chains = _assign_relay_chains(structurally_valid, relay_snapshots)
    for record in structurally_valid:
        revision_chain = revision_chains.get(record.message_key, [])
        first_score_timestamp = (
            revision_chain[0].created_at if revision_chain else record.created_at
        )
        relay_chain = relay_chains.get(record.message_key, [])
        record.car_timestamp = (
            _relay_completion_timestamp_for_record(record, relay_chain)
            if relay_chain else None
        ) or first_score_timestamp
    structurally_valid.sort(
        key=lambda record: (record.car_timestamp, record.created_at, record.message_key)
    )
    analysis_year = datetime.fromtimestamp(start_timestamp, timezone).year
    for index, record in enumerate(structurally_valid, start=1):
        column_format = (
            "%Y-%m-%d_%H-%M"
            if compact and datetime.fromtimestamp(record.car_timestamp, timezone).year != analysis_year
            else "%m-%d_%H-%M"
        )
        record.column = (
            f"车{index:02d}_{_format_time(record.car_timestamp, timezone, column_format)}"
        )

    # A pending car can still contain identities that are already trustworthy.
    # Put those known players into the matrices immediately while leaving the
    # unresolved entries blank until they are confirmed.
    rank_table = _build_matrix(
        structurally_valid,
        "rank",
        entry_filter=accepted,
    )
    points_table = _build_matrix(
        structurally_valid,
        "points",
        entry_filter=accepted,
    )
    notify(78, "Building rank and points tables")
    for row in rejected:
        row["sent_at"] = _format_time(row["created_at"], timezone)
    if compact:
        # Doubles season rebuilds only need the two matrices.  The detailed
        # payloads are still generated for the target-day pass, while this
        # branch avoids retaining every message/car audit row for a historical
        # season in the realtime worker's heap.
        all_messages: list[dict[str, Any]] = []
        valid_messages: list[dict[str, Any]] = []
        pending_messages: list[dict[str, Any]] = []
        pending_matches: list[dict[str, Any]] = []
        auto_confirmed_matches: list[dict[str, Any]] = []
        used_aliases: list[dict[str, Any]] = []
        deduplicated_messages: list[dict[str, Any]] = []
        rejected_messages: list[dict[str, Any]] = []
        car_table: list[dict[str, Any]] = []
        notify(86, f"Classified {len(all_rows)} messages (compact)")
    else:
        valid_messages = [_record_payload(record, timezone) for record in kept]
        pending_messages = [_record_payload(record, timezone) for record in pending]
        all_messages = _all_message_payloads(
            all_rows,
            kept,
            pending,
            deduplicated,
            rejected,
            timezone,
        )
        notify(86, f"Classified {len(all_messages)} messages")
    pending_ids_by_key = {
        record.message_key: list(
            dict.fromkeys(
                (
                    entry.pending_reason
                    if entry.pending_reason
                    else f"第{entry.rank}名（X）"
                    if entry.is_unknown_placeholder
                    else entry.input_id
                )
                for entry in entries_requiring_confirmation(record)
                if record.scoring_hold_reason or entry_pending(entry)
            )
        )
        for record in pending
    }
    if not compact:
        car_table = _build_car_table_payloads(
            structurally_valid,
            all_rows,
            member_index,
            timezone,
            valid_keys={record.message_key for record in kept},
            pending_ids_by_key=pending_ids_by_key,
            captain_confirmations=captain_confirmations,
        )
        notify(96, f"Built {len(car_table)} car rows")
    total_points = sum(int(row.get("合计") or 0) for row in points_table["rows"])
    all_message_count = len(all_rows) if compact else len(all_messages)
    display_start_timestamp = (
        int(all_rows[0]["created_at"])
        if start_timestamp == 0 and all_rows
        else start_timestamp
    )
    result = {
        "analysis_schema_version": ANALYSIS_SCHEMA_VERSION,
        "room_username": room_username,
        "timezone": str(timezone),
        "start": _format_time(display_start_timestamp, timezone),
        "end": _format_time(end_timestamp, timezone),
        "period_scope": "all" if start_timestamp == 0 else "selected",
        "start_timestamp": start_timestamp,
        "end_timestamp": end_timestamp,
        "generated_at": _format_time(int(time.time()), timezone),
        "duplicate_window_seconds": duplicate_window_seconds,
        "trust_context": trust_context,
        "candidate_message_count": len(rows),
        "car_count": len(structurally_valid),
        "all_message_count": all_message_count,
        "valid_message_count": len(kept),
        "pending_message_count": len(pending),
        "counted_member_count": len(points_table["rows"]),
        "total_points": total_points,
        "deduplicated_message_count": len(deduplicated),
        "cross_room_deduplicated_message_count": len(cross_room_duplicates),
        "rejected_message_count": len(rejected),
        "valid_messages": valid_messages,
        "pending_messages": pending_messages,
        "pending_matches": pending_matches if compact else _pending_match_payloads(
            pending, timezone, trust_context=trust_context,
        ),
        "auto_confirmed_matches": auto_confirmed_matches if compact else _auto_confirmed_match_payloads(
            kept, timezone, enabled=trust_context,
        ),
        "aliases_table": [
            {
                "template_id": row.template_id,
                "room_nickname_id": row.room_nickname_id,
                "battle_id": extract_battle_id(row.battle_id) or row.battle_id,
            }
            for row in sorted(
                aliases.rows,
                key=lambda item: (
                    normalize_identifier(item.template_id),
                    normalize_identifier(item.room_nickname_id),
                ),
            )
        ],
        "used_aliases": used_aliases if compact else [
            {
                "template_id": row.template_id,
                "room_nickname_id": row.room_nickname_id,
                "battle_id": extract_battle_id(row.battle_id) or row.battle_id,
            }
            for row in _used_alias_rows(
                [record for record in structurally_valid if not record.scoring_hold_reason],
                aliases,
                entry_filter=accepted,
            )
        ],
        "car_table": car_table,
        "deduplicated_messages": deduplicated_messages if compact else [
            _record_payload(record, timezone) for record in deduplicated
        ],
        "rejected_messages": rejected_messages if compact else rejected,
        "all_messages": all_messages,
        "rank_table": rank_table,
        "points_table": points_table,
    }
    notify(100, "Analysis complete")
    return result


def deduplicate_records(
    records: Iterable[ScoreRecord],
    window_seconds: int = 600,
    *,
    standalone_message_keys: set[str] | None = None,
) -> tuple[list[ScoreRecord], list[ScoreRecord]]:
    active: dict[str, ScoreRecord] = {}
    latest_by_signature: dict[tuple[str, str, tuple[str, ...]], ScoreRecord] = {}
    deduplicated: list[ScoreRecord] = []

    def supersede(older: ScoreRecord, newer: ScoreRecord, reason: str) -> None:
        active.pop(older.message_key, None)
        newer.superseded_message_keys = [
            *older.superseded_message_keys,
            older.message_key,
            *newer.superseded_message_keys,
        ]
        older.deduplication_reason = reason
        deduplicated.append(older)

    for record in sorted(records, key=lambda item: (item.created_at, item.message_key)):
        signature = (
            record.template_type,
            record.title_signature,
            record.participant_signature,
        )
        previous = latest_by_signature.get(signature)
        if previous and record.created_at - previous.created_at <= window_seconds:
            supersede(previous, record, "ten_minute_same_participants")
        active[record.message_key] = record
        latest_by_signature[signature] = record

    # Exact rankings and points repeated within half an hour are one submitted
    # result even if concurrent/edited relay messages caused both copies to be
    # assigned contextual history. Split on the first item in each fixed window
    # so a chain of resends cannot bridge genuinely separate later games.
    standalone_keys = set(standalone_message_keys or ())
    exact_groups: dict[
        tuple[str, str, tuple[tuple[str, int, int], ...]],
        list[ScoreRecord],
    ] = {}
    for record in active.values():
        exact_groups.setdefault(record.exact_result_signature, []).append(record)
    for matches in exact_groups.values():
        ordered = sorted(matches, key=lambda item: (item.created_at, item.message_key))
        cluster: list[ScoreRecord] = []

        def collapse_nearby_cluster() -> None:
            if len(cluster) < 2:
                return
            survivor = cluster[-1]
            reason = (
                "exact_result_standalone"
                if any(item.message_key in standalone_keys for item in cluster)
                else "exact_result_nearby"
            )
            for older in cluster[:-1]:
                if older.message_key in active:
                    supersede(older, survivor, reason)

        for record in ordered:
            if (
                cluster
                and record.created_at - cluster[0].created_at
                > EXACT_RESULT_DUPLICATE_WINDOW_SECONDS
            ):
                collapse_nearby_cluster()
                cluster = []
            cluster.append(record)
        collapse_nearby_cluster()

    # A lone final-score resend can arrive after the ordinary ten-minute
    # window. If its complete result is identical to another car and either
    # side has no relay or score-fill history, regard it as the same car and
    # retain the latest submission. Two fully contextual cars remain separate.
    by_exact_result: dict[
        tuple[str, str, tuple[tuple[str, int, int], ...]],
        list[ScoreRecord],
    ] = {}
    for record in active.values():
        by_exact_result.setdefault(record.exact_result_signature, []).append(record)
    for matches in by_exact_result.values():
        remaining = {record.message_key: record for record in matches}
        logical_standalone = standalone_keys.intersection(remaining)
        while len(remaining) > 1 and logical_standalone:
            candidates: list[tuple[int, int, str, str, ScoreRecord, ScoreRecord]] = []
            ordered = sorted(
                remaining.values(), key=lambda item: (item.created_at, item.message_key)
            )
            for index, left in enumerate(ordered):
                for right in ordered[index + 1 :]:
                    if not (
                        left.message_key in logical_standalone
                        or right.message_key in logical_standalone
                    ):
                        continue
                    candidates.append(
                        (
                            right.created_at - left.created_at,
                            right.created_at,
                            left.message_key,
                            right.message_key,
                            left,
                            right,
                        )
                    )
            if not candidates:
                break
            _, _, _, _, older, newer = min(candidates)
            older_was_standalone = older.message_key in logical_standalone
            newer_was_standalone = newer.message_key in logical_standalone
            supersede(older, newer, "exact_result_standalone")
            remaining.pop(older.message_key, None)
            logical_standalone.discard(older.message_key)
            if older_was_standalone != newer_was_standalone:
                # The survivor represents the contextual car after the merge;
                # do not let one isolated resend bridge two real cars.
                logical_standalone.discard(newer.message_key)

    kept = sorted(active.values(), key=lambda item: (item.created_at, item.message_key))
    return kept, deduplicated


def _deduplicate_same_input_ids(
    records: Iterable[ScoreRecord],
    window_seconds: int = 600,
) -> tuple[list[ScoreRecord], list[ScoreRecord]]:
    """Collapse repeated raw participant lists before context makes them asymmetric."""
    active: dict[str, ScoreRecord] = {}
    latest: dict[tuple[str, str, tuple[str, ...]], ScoreRecord] = {}
    deduplicated: list[ScoreRecord] = []
    for record in sorted(records, key=lambda item: (item.created_at, item.message_key)):
        if any(entry.is_unknown_placeholder for entry in record.entries):
            signature: tuple[str, str, tuple[str, ...]] | None = None
        else:
            signature = (
                record.template_type,
                record.title_signature,
                tuple(
                    sorted(normalize_identifier(entry.input_id) for entry in record.entries)
                ),
            )
        previous = latest.get(signature) if signature is not None else None
        if previous and record.created_at - previous.created_at <= window_seconds:
            active.pop(previous.message_key, None)
            record.superseded_message_keys = [
                *previous.superseded_message_keys,
                previous.message_key,
                *record.superseded_message_keys,
            ]
            previous.deduplication_reason = "ten_minute_same_input_ids"
            deduplicated.append(previous)
        active[record.message_key] = record
        if signature is not None:
            latest[signature] = record
    return (
        sorted(active.values(), key=lambda item: (item.created_at, item.message_key)),
        deduplicated,
    )


def _single_unknown_correction_entry(
    incomplete: ScoreRecord,
    complete: ScoreRecord,
) -> ScoreEntry | None:
    """Identify a complete correction for one X while preserving rank evidence."""
    if (
        incomplete.template_type != complete.template_type
        or incomplete.title_signature != complete.title_signature
        or abs(complete.created_at - incomplete.created_at)
        > EXACT_RESULT_DUPLICATE_WINDOW_SECONDS
    ):
        return None
    unknown = [entry for entry in incomplete.entries if entry.is_unknown_placeholder]
    if len(unknown) != 1 or any(entry.is_unknown_placeholder for entry in complete.entries):
        return None
    complete_by_rank = {entry.rank: entry for entry in complete.entries}
    if len(complete_by_rank) != 8:
        return None
    for entry in incomplete.entries:
        if entry.is_unknown_placeholder:
            continue
        replacement = complete_by_rank.get(entry.rank)
        if (
            replacement is None
            or entry.identity_key != replacement.identity_key
            or entry.points != replacement.points
            or entry.pair_index != replacement.pair_index
        ):
            return None
    replacement = complete_by_rank.get(unknown[0].rank)
    if replacement is None or replacement.member is None:
        return None
    return replacement


def _deduplicate_single_unknown_corrections(
    records: Iterable[ScoreRecord],
) -> tuple[list[ScoreRecord], list[ScoreRecord]]:
    """Merge an X submission into a nearby complete correction of that result.

    This deliberately requires the same normalized title and the same player
    at every one of the other seven ranks. It therefore cannot merge two
    consecutive games merely because they reused a roster.
    """
    active = {record.message_key: record for record in records}
    removed: list[ScoreRecord] = []
    ordered = sorted(records, key=lambda item: (item.created_at, item.message_key))
    incomplete_records = [
        record
        for record in ordered
        if sum(entry.is_unknown_placeholder for entry in record.entries) == 1
    ]
    complete_records = [
        record
        for record in ordered
        if not any(entry.is_unknown_placeholder for entry in record.entries)
    ]
    for incomplete in incomplete_records:
        candidates = [
            (abs(complete.created_at - incomplete.created_at), complete)
            for complete in complete_records
            if _single_unknown_correction_entry(incomplete, complete) is not None
        ]
        if not candidates or incomplete.message_key not in active:
            continue
        _, complete = min(
            candidates,
            key=lambda item: (
                item[0],
                -item[1].created_at,
                item[1].message_key,
            ),
        )
        replacement = _single_unknown_correction_entry(incomplete, complete)
        assert replacement is not None
        unknown_index = next(
            index
            for index, entry in enumerate(incomplete.entries)
            if entry.is_unknown_placeholder
        )
        unknown_entry = incomplete.entries[unknown_index]
        evidence = (
            f"同标题完整更正消息 {complete.message_key} 的其余7个名次均一致，"
            f"唯一X确认为 {replacement.display_name}"
        )
        incomplete.entries[unknown_index] = replace(
            unknown_entry,
            member=replacement.member,
            match_method="context_corrected_result",
            match_confidence=1.0,
            match_candidates=(),
            base_suggestion=replacement.display_name,
            match_evidence=(*unknown_entry.match_evidence, evidence),
            match_rules=(
                *unknown_entry.match_rules,
                ("context_corrected_result", 1.0, evidence),
            ),
        )
        incomplete.deduplication_reason = "single_unknown_corrected_result"
        complete.superseded_message_keys = [
            *incomplete.superseded_message_keys,
            incomplete.message_key,
            *complete.superseded_message_keys,
        ]
        active.pop(incomplete.message_key, None)
        removed.append(incomplete)
    return (
        sorted(active.values(), key=lambda item: (item.created_at, item.message_key)),
        removed,
    )


def _cup_multiplier(record: ScoreRecord, entry: ScoreEntry) -> int:
    # Limit the rule to the report header, never a player's name or an @ note.
    source = unicodedata.normalize("NFKC", strip_mentions(record.source_text))
    header = re.split(r"(?:^|\n)\s*第\s*[一二三四五六七八1-8]\s*名", source, maxsplit=1)[0]
    if record.template_type == "weekend_overlay":
        header_lines: list[str] = []
        for line in header.splitlines():
            key = normalize_identifier(line)
            if not line.strip().startswith("队长") and not _has_weekend_header(line) and any(
                key.startswith(normalize_identifier(entry.input_id))
                for entry in record.entries if entry.input_id
            ):
                break
            header_lines.append(line)
        header = "\n".join(header_lines)
    # Some reports put the event after the captain on the same line. Remove
    # only that identity token, retaining the event/round label that follows.
    header = re.sub(r"队长\s*[:：]?\s*\S+", "", header)
    if not re.search(r"熬[鹰鷹]杯", header):
        return 1
    battle_id = entry.member.battle_id if entry.member else ""
    return 5 if _identity_lookup_key(battle_id) == _identity_lookup_key("pororo#51217") else 3


def _awarded_points(record: ScoreRecord, entry: ScoreEntry) -> int:
    # Keep parser/dedup scores unchanged; derive awards after identity matching.
    return entry.points * _cup_multiplier(record, entry)


def _record_payload(record: ScoreRecord, timezone: ZoneInfo) -> dict[str, Any]:
    return {
        "duplicate_of_room": record.duplicate_of_room,
        "duplicate_of_message": record.duplicate_of_message,
        "scoring_hold_reason": record.scoring_hold_reason,
        "game_column": record.column,
        "car_number": record.car_number,
        "message_key": record.message_key,
        "sender_username": record.sender_username,
        "sender_room_nickname": record.sender_room_nickname,
        "sent_at": _format_time(record.created_at, timezone),
        "created_at": record.created_at,
        "template_type": record.template_type,
        "participants": [
            {
                "input_id": entry.input_id,
                "room_nickname": entry.display_name,
                "member_username": entry.member.username if entry.member else "",
                "rank": entry.rank,
                "points": _awarded_points(record, entry),
                "points_multiplier": _cup_multiplier(record, entry),
                "personal_points": 9 - entry.rank if record.template_type == "weekend_overlay" else entry.points,
                "pair_index": entry.pair_index,
                "match_method": entry.match_method,
                "match_confidence": round(entry.match_confidence, 3),
                "match_candidates": list(entry.match_candidates),
                "is_confirmed": entry.is_confirmed,
                "is_unknown_placeholder": entry.is_unknown_placeholder,
                "pending_reason": entry.pending_reason,
            }
            for entry in record.entries
        ],
        "superseded_message_keys": record.superseded_message_keys,
        "deduplication_reason": record.deduplication_reason,
        "source_text": record.source_text,
    }


def _rejected_payload(
    row: sqlite3.Row | dict[str, Any],
    reason: str,
    details: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "message_key": str(row["message_key"]),
        "sender_room_nickname": str(row["sender_room_nickname"] or ""),
        "created_at": int(row["created_at"]),
        "reason": reason,
        "details": details or [],
        # Keep the user-visible message body with the rejected record.  In
        # particular, realtime anomaly notices need enough context for an
        # operator to find the original report without querying the database
        # by hand.  _source_text removes only collector envelope prefixes;
        # it deliberately retains the actual report exactly as parsed.
        "source_text": _source_text(
            str(row["raw_content"] or ""), str(row["content"] or "")
        ),
    }


def _entry_accepted(entry: ScoreEntry, trust_context: bool) -> bool:
    """The one scoring rule shared by the matrices and the audit sheets."""
    return entry.is_confirmed or (
        trust_context
        and entry.member is not None
        and bool(entry.member.battle_id)
        and entry.match_confidence >= 0.75
    )


def _pending_match_payloads(
    records: Iterable[ScoreRecord],
    timezone: ZoneInfo,
    *,
    trust_context: bool = False,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in records:
        for entry in record.entries:
            if entry.is_unknown_placeholder and not entry.pending_reason:
                continue
            if not record.scoring_hold_reason and _entry_accepted(entry, trust_context):
                continue
            if not entry.member:
                level = "未匹配"
            elif entry.match_confidence >= 0.90:
                level = "高"
            elif entry.match_confidence >= 0.75:
                level = "中"
            else:
                level = "低"
            matching_rules = _match_rule_payloads(entry)
            if record.scoring_hold_reason:
                matching_rules.append({"method": "mention_cutover_hold", "confidence": 1.0,
                                       "evidence": record.scoring_hold_reason})
            rows.append(
                {
                    "car_number": record.column,
                    "message_key": record.message_key,
                    "sender_room_nickname": record.sender_room_nickname,
                    "sent_at": _format_time(record.created_at, timezone),
                    "template_type": record.template_type,
                    "input_id": entry.input_id,
                    "suggested_room_nickname": entry.display_name,
                    "suggested_member_username": entry.member.username if entry.member else "",
                    "match_method": entry.match_method,
                    "match_methods": " | ".join(
                        dict.fromkeys(rule["method"] for rule in matching_rules)
                    ),
                    "match_rule_details": "\n".join(
                        f"{rule['method']} ({rule['confidence']:.0%})：{rule['evidence']}"
                        for rule in matching_rules
                    ),
                    "matching_rules": matching_rules,
                    "confidence": round(entry.match_confidence, 3) if entry.member else 0.0,
                    "confidence_level": level,
                    "candidates": " | ".join(entry.match_candidates),
                    "base_suggestion": entry.base_suggestion,
                    "context_evidence": " | ".join(entry.match_evidence),
                    "rank": entry.rank,
                    "points_if_confirmed": _awarded_points(record, entry),
                    "confirmation_status": f"待确认：{record.scoring_hold_reason}" if record.scoring_hold_reason else "待确认",
                }
            )
    return rows


def _match_rule_payloads(entry: ScoreEntry) -> list[dict[str, Any]]:
    source = entry.match_rules
    if not source and entry.match_method:
        source = tuple(
            (
                entry.match_method,
                entry.match_confidence,
                evidence,
            )
            for evidence in (entry.match_evidence or (f"采用规则：{entry.match_method}",))
        )
    seen: set[tuple[str, str]] = set()
    rows: list[dict[str, Any]] = []
    for method, confidence, evidence in source:
        key = (method, evidence)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "method": method,
                "confidence": round(confidence, 3),
                "evidence": evidence,
            }
        )
    return rows


def _auto_confirmed_match_payloads(
    records: Iterable[ScoreRecord],
    timezone: ZoneInfo,
    *,
    enabled: bool,
) -> list[dict[str, Any]]:
    if not enabled:
        return []
    rows: list[dict[str, Any]] = []
    for record in records:
        for entry in record.entries:
            if entry.is_confirmed or not _entry_accepted(entry, True):
                continue
            level = "高" if entry.match_confidence >= 0.90 else "中"
            matching_rules = _match_rule_payloads(entry)
            rows.append(
                {
                    "car_number": record.column,
                    "message_key": record.message_key,
                    "sender_room_nickname": record.sender_room_nickname,
                    "sent_at": _format_time(record.created_at, timezone),
                    "template_type": record.template_type,
                    "input_id": entry.input_id,
                    "suggested_room_nickname": entry.display_name,
                    "suggested_member_username": entry.member.username,
                    "match_method": entry.match_method,
                    "match_methods": " | ".join(
                        dict.fromkeys(rule["method"] for rule in matching_rules)
                    ),
                    "match_rule_details": "\n".join(
                        f"{rule['method']} ({rule['confidence']:.0%})：{rule['evidence']}"
                        for rule in matching_rules
                    ),
                    "matching_rules": matching_rules,
                    "confidence": round(entry.match_confidence, 3),
                    "confidence_level": level,
                    "base_suggestion": entry.base_suggestion,
                    "context_evidence": " | ".join(entry.match_evidence),
                    "rank": entry.rank,
                    "points": _awarded_points(record, entry),
                    "confirmation_status": "Trust自动确认",
                }
            )
    return rows


def _used_alias_rows(
    records: Iterable[ScoreRecord],
    aliases: AliasTable,
    *,
    entry_filter: Callable[[ScoreEntry], bool] | None = None,
) -> list[AliasRow]:
    used_template_ids: set[str] = set()
    used_room_nickname_ids: set[str] = set()
    for record in records:
        for entry in record.entries:
            if entry_filter is not None and not entry_filter(entry):
                continue
            if not entry.member:
                continue
            used_template_ids.add(normalize_identifier(entry.input_id))
            used_room_nickname_ids.add(
                normalize_identifier(room_id(entry.member.room_nickname))
            )
    return [
        row
        for row in aliases.rows
        if (
            (
                row.template_id
                and normalize_identifier(row.template_id) in used_template_ids
            )
            or (
                row.room_nickname_id
                and normalize_identifier(row.room_nickname_id) in used_room_nickname_ids
            )
        )
    ]


def _captain_battle_id(
    captain_id: str,
    relay_chain: list[RelaySnapshot],
    member_index: MemberIndex,
    entries: Iterable[ScoreEntry] = (),
) -> str:
    """Resolve the shorthand a template writes after 队长 to a formal BattleTag."""
    if not captain_id:
        return ""
    match = member_index.resolve(captain_id)
    if match.member and match.member.battle_id:
        return match.member.battle_id
    explicit_battle_id = extract_battle_id(captain_id)
    # The captain normally appears among the eight final score entries.  This
    # also covers historical members who are no longer present in the current
    # room-member snapshot but whose BattleTag was resolved from the message.
    for entry in entries:
        if (
            entry.member
            and entry.member.battle_id
            and (not explicit_battle_id or entry.member.matches_battle_id(explicit_battle_id))
            and _identifier_similarity(captain_id, entry.input_id) >= 0.72
        ):
            return entry.member.battle_id
    if relay_chain:
        # The first relay entry is the captain and is usually written in full.
        roster_captain = _chain_roster(relay_chain).captain_id
        if (
            (not explicit_battle_id or _identifier_similarity(
                explicit_battle_id, extract_battle_id(roster_captain),
            ) == 1.0)
            and _identifier_similarity(captain_id, roster_captain) >= 0.72
        ):
            relay_match = member_index.resolve(roster_captain)
            if relay_match.member and relay_match.member.battle_id:
                return relay_match.member.battle_id
            return extract_battle_id(roster_captain)
    return ""


def _build_car_table_payloads(
    records: Iterable[ScoreRecord],
    rows: Iterable[sqlite3.Row | dict[str, Any]],
    member_index: MemberIndex,
    timezone: ZoneInfo,
    *,
    valid_keys: set[str],
    pending_ids_by_key: Mapping[str, list[str]],
    captain_confirmations: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    source_rows = list(rows)
    record_list = list(records)
    rows_by_key = {str(row["message_key"]): row for row in source_rows}
    revisions = _parse_template_revisions(source_rows)
    revision_chains = _partition_revision_chains(record_list, revisions)
    relays = _parse_relay_snapshots(source_rows, member_index)
    relay_chains = _assign_relay_chains(record_list, relays)
    payloads: list[dict[str, Any]] = []
    for record in record_list:
        related_revisions = revision_chains.get(record.message_key, [])
        revision_keys = {item.message_key for item in related_revisions}
        revision_keys.add(record.message_key)
        related_relays = relay_chains.get(record.message_key, [])

        relay_rows = sorted(
            (rows_by_key[item.message_key] for item in related_relays if item.message_key in rows_by_key),
            key=lambda row: (int(row["created_at"]), str(row["message_key"])),
        )
        revision_rows = sorted(
            (rows_by_key[key] for key in revision_keys if key in rows_by_key),
            key=lambda row: (int(row["created_at"]), str(row["message_key"])),
        )
        final_row = rows_by_key.get(record.message_key)
        confirmed_captain = (captain_confirmations or {}).get(record.message_key, "")
        captain_id = (
            room_id(confirmed_captain).strip()
            if confirmed_captain
            else _car_captain_id(record.source_text, related_relays)
        )
        pending_ids = pending_ids_by_key.get(record.message_key, [])

        def message_payload(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
            if row is None:
                return None
            return {
                "message_key": str(row["message_key"]),
                "sender_room_nickname": str(row["sender_room_nickname"] or ""),
                "content": str(row["content"] or ""),
                "created_at": int(row["created_at"]),
            }

        def selected(rows_: list[sqlite3.Row | dict[str, Any]], index: int) -> dict[str, Any] | None:
            return message_payload(rows_[index]) if len(rows_) > index else None

        relay_duration_seconds = (
            int(relay_rows[-1]["created_at"]) - int(relay_rows[0]["created_at"])
            if relay_rows
            else None
        )
        payloads.append(
            {
                "car_number": record.column,
                "car_column": record.column,
                "date": _format_time(record.car_timestamp or record.created_at, timezone, "%Y-%m-%d"),
                "time": _format_time(record.car_timestamp or record.created_at, timezone, "%H:%M:%S"),
                "sent_at": _format_time(record.car_timestamp or record.created_at, timezone),
                "scoring_status": (
                    f"待确认：{record.scoring_hold_reason}" if record.scoring_hold_reason else
                    "已记分（4人冲分车）"
                    if record.message_key in valid_keys
                    and record.complete_four_player_relay
                    else
                    "已记分（X名次作废）"
                    if record.message_key in valid_keys
                    and any(entry.is_unknown_placeholder for entry in record.entries)
                    else "已记分"
                    if record.message_key in valid_keys
                    else (
                        f"待确认：{'、'.join(pending_ids)}"
                        if pending_ids
                        else "待确认"
                    )
                ),
                "pending_ids": pending_ids,
                "scoring_hold_reason": record.scoring_hold_reason,
                "captain_id": captain_id,
                "captain_battle_id": confirmed_captain or _captain_battle_id(
                    _car_captain_id(record.source_text, related_relays, preserve_battle_id=True),
                    related_relays, member_index, record.entries
                ),
                "relay_duration_seconds": relay_duration_seconds,
                "final_message": message_payload(final_row),
                "relay_messages": [message_payload(row) for row in relay_rows],
                "score_messages": [
                    message_payload(row)
                    for row in revision_rows
                    if str(row["message_key"]) != record.message_key
                ],
                "relay_start_message": selected(relay_rows, 0),
                "relay_second_message": selected(relay_rows, 1),
                "relay_third_message": selected(relay_rows, 2),
                "relay_last_message": message_payload(relay_rows[-1]) if relay_rows else None,
                "score_first_message": selected(revision_rows, 0),
                "score_second_message": selected(revision_rows, 1),
                "score_last_message": message_payload(revision_rows[-1]) if revision_rows else None,
            }
        )
    return sorted(payloads, key=lambda row: (row["sent_at"], row["car_column"]))


def _all_message_payloads(
    rows: Iterable[sqlite3.Row | dict[str, Any]],
    valid_records: Iterable[ScoreRecord],
    pending_records: Iterable[ScoreRecord],
    deduplicated_records: Iterable[ScoreRecord],
    rejected_messages: Iterable[dict[str, Any]],
    timezone: ZoneInfo,
) -> list[dict[str, Any]]:
    valid_keys = {record.message_key for record in valid_records}
    pending_keys = {record.message_key for record in pending_records}
    duplicate_reasons = {
        record.message_key: record
        for record in deduplicated_records
    }
    rejected = {str(row["message_key"]): row["reason"] for row in rejected_messages}
    payloads: list[dict[str, Any]] = []
    for row in rows:
        message_key = str(row["message_key"])
        content = str(row["content"] or "")
        raw_content = str(row["raw_content"] or "")
        combined = f"{content}\n{raw_content}"
        manual_void = rejected.get(message_key) == "message_invalid:manual_void"
        if manual_void:
            status = "无效:manual_void"
        elif not bool(row["is_valid"]):
            status = f"无效:{row['invalid_reason'] or 'unknown'}"
        elif message_key in valid_keys:
            status = "有效积分"
        elif message_key in pending_keys:
            status = "积分待确认"
        elif message_key in duplicate_reasons:
            duplicate = duplicate_reasons[message_key]
            status = {
                "exact_result_standalone": "完全相同的孤立重复登记",
                "exact_result_nearby": "半小时内完全相同的重复登记",
                "single_unknown_corrected_result": "单个X已由完整更正消息确认，重复登记不计分",
            }.get(duplicate.deduplication_reason, "十分钟重复")
            if duplicate.deduplication_reason == "cross_room_exact_result":
                status = (f"跨群重复，不计分；保留于 {duplicate.duplicate_of_room} / "
                          f"msg-{duplicate.duplicate_of_message.removeprefix('msg-')}")
        elif message_key in rejected:
            status = f"未计入:{rejected[message_key]}"
        elif "#接龙" in combined:
            status = "接龙"
        elif _has_weekend_header(combined) or _has_weekday_header(combined):
            status = "积分过程模板"
        else:
            status = "普通消息"
        payloads.append(
            {
                "message_key": message_key,
                "sender_username": str(row["sender_username"] or ""),
                "sender_room_nickname": str(row["sender_room_nickname"] or ""),
                "sent_at": _format_time(int(row["created_at"]), timezone),
                "created_at": int(row["created_at"]),
                "local_type": int(row["local_type"]),
                "is_valid": bool(row["is_valid"]) and not manual_void,
                "invalid_reason": "manual_void" if manual_void else str(row["invalid_reason"] or ""),
                "analysis_status": status,
                "content": content,
            }
        )
    return payloads


def _build_matrix(
    records: list[ScoreRecord],
    value_name: str,
    *,
    entry_filter: Callable[[ScoreEntry], bool] | None = None,
) -> dict[str, Any]:
    columns = [getattr(record, "column") for record in records]
    members: dict[str, Member] = {}
    usernames: dict[str, set[str]] = {}
    values: dict[str, dict[str, int]] = {}
    first_seen: dict[str, tuple[int, int]] = {}
    for game_index, record in enumerate(records):
        if record.scoring_hold_reason:
            continue
        for entry_index, entry in enumerate(record.entries):
            if entry_filter is not None and not entry_filter(entry):
                continue
            if not entry.member:
                continue
            identity = entry.member.score_identity_key
            members.setdefault(identity, entry.member)
            usernames.setdefault(identity, set()).add(entry.member.username)
            first_seen.setdefault(identity, (game_index, entry_index))
            game_values = values.setdefault(identity, {})
            game_column = columns[game_index]
            value = _awarded_points(record, entry) if value_name == "points" else int(getattr(entry, value_name))
            if value_name == "points":
                game_values[game_column] = game_values.get(game_column, 0) + value
            else:
                game_values.setdefault(game_column, value)

    rows = []
    for identity in sorted(members, key=lambda key: first_seen[key]):
        member_values = values[identity]
        row: dict[str, Any] = {
            "群昵称": members[identity].display_name,
            "member_username": " | ".join(sorted(usernames[identity])),
        }
        row.update({column: member_values.get(column) for column in columns})
        present = list(member_values.values())
        row["局数"] = len(present)
        if value_name == "points":
            row["合计"] = sum(present)
        else:
            row["平均名次"] = round(sum(present) / len(present), 2) if present else None
        rows.append(row)
    trailing = ["局数", "合计" if value_name == "points" else "平均名次"]
    return {"columns": ["群昵称", *columns, *trailing], "rows": rows}


def export_csv_tables(result: dict[str, Any], output_dir: Path) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    max_relay_messages = max(
        (len(row.get("relay_messages", [])) for row in result["car_table"]),
        default=0,
    )
    max_score_messages = max(
        (len(row.get("score_messages", [])) for row in result["car_table"]),
        default=0,
    )
    car_headers = [
        "车次ID",
        "日期",
        "时间",
        "积分状态",
        "队长ID",
        "队长战网ID",
        "接龙时长秒",
        "最终登记消息",
        *(f"接龙消息{index:02d}" for index in range(1, max_relay_messages + 1)),
        *(f"登分消息{index:02d}" for index in range(1, max_score_messages + 1)),
    ]
    car_rows = []
    for row in result["car_table"]:
        car_row = {
            "车次ID": row["car_number"],
            "日期": row["date"],
            "时间": row["time"],
            "积分状态": row["scoring_status"],
            "队长ID": row["captain_id"],
            "队长战网ID": row.get("captain_battle_id", ""),
            "接龙时长秒": row["relay_duration_seconds"],
            "最终登记消息": _message_summary(row["final_message"]),
        }
        car_row.update(
            {
                f"接龙消息{index:02d}": _message_summary(message)
                for index, message in enumerate(row.get("relay_messages", []), start=1)
            }
        )
        car_row.update(
            {
                f"登分消息{index:02d}": _message_summary(message)
                for index, message in enumerate(row.get("score_messages", []), start=1)
            }
        )
        car_rows.append(car_row)
    written = [
        _write_csv(
            output_dir / "全部消息.csv",
            result["all_messages"],
            [
                "message_key",
                "sender_username",
                "sender_room_nickname",
                "sent_at",
                "local_type",
                "is_valid",
                "invalid_reason",
                "analysis_status",
                "content",
            ],
        ),
        _write_csv(
            output_dir / "车次表.csv",
            car_rows,
            car_headers,
        ),
        _write_matrix_csv(output_dir / "名次表.csv", result["rank_table"]),
        _write_matrix_csv(output_dir / "积分表.csv", result["points_table"]),
        _write_csv(
            output_dir / "待确认.csv",
            result["pending_matches"],
            [
                "car_number",
                "message_key",
                "sender_room_nickname",
                "sent_at",
                "template_type",
                "input_id",
                "suggested_room_nickname",
                "suggested_member_username",
                "match_method",
                "match_methods",
                "match_rule_details",
                "confidence",
                "confidence_level",
                "candidates",
                "base_suggestion",
                "context_evidence",
                "rank",
                "points_if_confirmed",
                "confirmation_status",
            ],
        ),
        *(
            [
                _write_csv(
                    output_dir / "自动确认.csv",
                    result.get("auto_confirmed_matches", []),
                    [
                        "car_number",
                        "message_key",
                        "sender_room_nickname",
                        "sent_at",
                        "template_type",
                        "input_id",
                        "suggested_room_nickname",
                        "suggested_member_username",
                        "match_method",
                        "match_methods",
                        "match_rule_details",
                        "confidence",
                        "confidence_level",
                        "base_suggestion",
                        "context_evidence",
                        "rank",
                        "points",
                        "confirmation_status",
                    ],
                )
            ]
            if result.get("trust_context")
            else []
        ),
        _write_csv(
            output_dir / "使用到的别名记录.csv",
            [
                {
                    "模板中ID": row["template_id"],
                    "群昵称ID": row["room_nickname_id"],
                    "战网ID": row["battle_id"],
                }
                for row in result.get("used_aliases", [])
            ],
            ["模板中ID", "群昵称ID", "战网ID"],
        ),
    ]
    return written


def _message_summary(message: dict[str, Any] | None) -> str:
    if not message:
        return ""
    return "\n".join(
        [
            f"msg-{message['message_key']}",
            str(message["sender_room_nickname"]),
            str(message["content"]),
        ]
    )


def _write_matrix_csv(path: Path, matrix: dict[str, Any]) -> Path:
    columns = matrix["columns"]
    rows = [{column: row.get(column) for column in columns} for row in matrix["rows"]]
    return _write_csv(path, rows, columns)


def _write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> Path:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)
    return path


def resolve_period(
    *,
    timezone_name: str,
    day: str | None = None,
    start: str | None = None,
    end: str | None = None,
) -> tuple[int, int, ZoneInfo]:
    timezone = ZoneInfo(timezone_name)
    if day and (start or end):
        raise ValueError("--date 不能与 --start/--end 同时使用")
    if day:
        selected_day = date.fromisoformat(day)
        start_value = datetime.combine(selected_day, datetime_time.min, timezone)
        end_value = start_value + timedelta(days=1)
    elif start or end:
        if not start or not end:
            raise ValueError("--start 和 --end 必须同时提供")
        start_value = _parse_datetime(start, timezone)
        end_value = _parse_datetime(end, timezone)
    else:
        start_value = datetime.fromtimestamp(0, timezone)
        end_value = datetime.now(timezone) + timedelta(seconds=1)
    if end_value <= start_value:
        raise ValueError("结束时间必须晚于开始时间")
    return int(start_value.timestamp()), int(end_value.timestamp()), timezone


def _parse_datetime(value: str, timezone: ZoneInfo) -> datetime:
    if value.isdigit():
        return datetime.fromtimestamp(int(value), timezone)
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=timezone) if parsed.tzinfo is None else parsed.astimezone(timezone)


def _format_time(timestamp: int, timezone: ZoneInfo, pattern: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.fromtimestamp(timestamp, timezone).strftime(pattern)
