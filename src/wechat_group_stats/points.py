from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import time
import tomllib
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as datetime_time, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo


TARGET_MENTION = "隐蔽之裤#566925"
MENTION_RE = re.compile(r"@\s*隐蔽之裤\s*[#＃]\s*566925")
# Any "@somebody" token. WeChat terminates a mention with U+2005, which NFKC
# folds to a plain space, so a whitespace boundary is enough after normalizing.
MENTION_TOKEN_RE = re.compile(r"[@＠][^\s]*")
WEEKEND_HEADER = "积分叠加日模板"
WEEKDAY_HEADER = "八排内战车队"
# How fast a relay roster loses relevance for a car scored later on.
RELAY_TIME_SCALE_SECONDS = 1800.0
RELAY_MAXIMUM_TIME_PENALTY = 2.0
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
    value = normalize(value).replace("丶", "")
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value)


def room_id(room_nickname: str) -> str:
    return re.split(r"[#＃]", room_nickname or "", maxsplit=1)[0].strip()


def extract_battle_id(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").strip()
    match = re.match(r"^(.+?)\s*#\s*(\d+)(?=$|\D)", normalized)
    if not match:
        return ""
    return f"{match.group(1).strip()}#{match.group(2)}"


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


def _room_nickname_keys(room_nickname: str) -> tuple[str, ...]:
    """Lookup keys for a 群昵称ID, most complete first.

    The column holds the complete room nickname; the shorter forms keep tables
    written before that rule was introduced working.
    """
    keys = (
        normalize_identifier(room_nickname),
        normalize_identifier(extract_battle_id(room_nickname)),
        normalize_identifier(room_id(room_nickname)),
    )
    return tuple(dict.fromkeys(key for key in keys if key))


def _coerce_alias_table(aliases: AliasTable | dict[str, str] | None) -> AliasTable:
    if isinstance(aliases, AliasTable):
        return aliases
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
        battle_id = normalize_identifier(self.battle_id)
        return f"battle:{battle_id}" if battle_id else f"wechat:{self.username}"

    @property
    def display_name(self) -> str:
        return self.battle_id or self.room_nickname or self.global_nickname or self.remark or self.username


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
    ):
        self.members = list(members)
        self.members_by_username = {member.username: member for member in self.members}
        self.alias_table = _coerce_alias_table(aliases)
        self.aliases = {
            normalize_identifier(key): value
            for key, value in self.alias_table.template_aliases.items()
        }
        self.alias_rows = {
            normalize_identifier(row.template_id): row
            for row in self.alias_table.rows
            if row.template_id
        }
        room_aliases = {
            normalize_identifier(key): value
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
            self.members_by_username = {member.username: member for member in self.members}
        enriched_rows: list[AliasRow] = []
        for alias_row in self.alias_table.rows:
            battle_id = extract_battle_id(alias_row.battle_id)
            if not battle_id:
                enriched_rows.append(alias_row)
                continue
            member = (
                self._resolve_room_nickname_id(alias_row.room_nickname_id)
                if alias_row.room_nickname_id
                else self._resolve_override(alias_row.battle_id)
            )
            if member:
                preferred_battle_ids[member.username] = battle_id
                if not alias_row.room_nickname_id:
                    alias_row = replace(
                        alias_row,
                        room_nickname_id=member.room_nickname,
                    )
            enriched_rows.append(alias_row)
        self.alias_table = AliasTable(tuple(enriched_rows))
        if preferred_battle_ids:
            self.members = [
                replace(
                    member,
                    preferred_battle_id=preferred_battle_ids.get(member.username, ""),
                )
                for member in self.members
            ]
            self.members_by_username = {member.username: member for member in self.members}

    def member_for_username(self, username: str) -> Member | None:
        return self.members_by_username.get(username)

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
            select member_username, room_nickname, global_nickname, remark, alias, active
            from group_members
            where room_username = ?
            """,
            (room_username,),
        ).fetchall()
        return cls(
            [
                Member(
                    username=row["member_username"],
                    room_nickname=row["room_nickname"],
                    global_nickname=row["global_nickname"],
                    remark=row["remark"],
                    alias=row["alias"],
                    active=bool(row["active"]),
                )
                for row in rows
            ],
            aliases,
        )

    def resolve(self, input_id: str) -> MatchResult:
        key = normalize_identifier(input_id)
        if not key:
            return MatchResult(input_id, None, "empty", 0.0)

        alias_row = self.alias_rows.get(key)
        if alias_row:
            member = (
                self._resolve_room_nickname_id(alias_row.room_nickname_id)
                if alias_row.room_nickname_id
                else self._resolve_override(alias_row.battle_id)
            )
            if member:
                return MatchResult(input_id, member, "confirmed_alias", 1.0)
            return MatchResult(
                input_id,
                None,
                "invalid_configured_alias",
                0.0,
                (alias_row.battle_id,),
            )

        scored: dict[str, tuple[float, str, Member]] = {}
        for member in self.members:
            score, method = self._score_member(key, member)
            if score <= 0:
                continue
            previous = scored.get(member.username)
            if not previous or score > previous[0]:
                scored[member.username] = (score, method, member)

        if not scored:
            return MatchResult(input_id, None, "not_found", 0.0)

        ordered = sorted(
            scored.values(),
            key=lambda item: (item[0], item[2].active, item[2].display_name),
            reverse=True,
        )
        best_score, best_method, best_member = ordered[0]
        tied = [item for item in ordered if abs(item[0] - best_score) < 0.03]
        if len(tied) > 1:
            return MatchResult(
                input_id,
                None,
                "ambiguous",
                0.0,
                tuple(item[2].display_name for item in tied[:8]),
            )
        return MatchResult(input_id, best_member, best_method, best_score)

    def _resolve_override(self, target: str) -> Member | None:
        normalized_target = normalize_identifier(target)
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
        if len(exact_matches) == 1:
            return exact_matches[0]
        if len(exact_matches) > 1:
            return None

        # A room nickname may append a note after its BattleTag, for example
        # “萌萌酱#51887（群主小号）”.  A configured alias containing the full
        # BattleTag should still bind when that prefix identifies one member.
        prefix_matches = [
            member
            for member in self.members
            if normalized_target
            and normalize_identifier(member.room_nickname).startswith(normalized_target)
        ]
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        if len(prefix_matches) > 1:
            return None

        normalized_room_id = normalize_identifier(room_id(target))
        room_id_matches = [
            member
            for member in self.members
            if normalized_room_id
            and normalize_identifier(room_id(member.room_nickname)) == normalized_room_id
        ]
        return room_id_matches[0] if len(room_id_matches) == 1 else None

    def _resolve_room_nickname_id(self, target: str) -> Member | None:
        """Resolve the 群昵称ID column, which holds a complete room nickname.

        Older tables stored only the part before "#", so a unique prefix match
        is still accepted as a fallback.
        """
        normalized_target = normalize_identifier(target)
        if not normalized_target:
            return None
        for candidate in (
            lambda member: normalize_identifier(member.room_nickname),
            lambda member: normalize_identifier(extract_battle_id(member.room_nickname)),
            lambda member: normalize_identifier(room_id(member.room_nickname)),
        ):
            matches = [
                member for member in self.members if candidate(member) == normalized_target
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                return None
        return None

    @staticmethod
    def _score_member(key: str, member: Member) -> tuple[float, str]:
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

    @property
    def is_confirmed(self) -> bool:
        return self.member is not None and self.match_method in {
            "room_id_exact",
            "room_nickname_exact",
            "confirmed_alias",
        }

    @property
    def identity_key(self) -> str:
        if self.member:
            return self.member.username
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

    @property
    def participant_signature(self) -> tuple[str, ...]:
        return tuple(sorted(entry.identity_key for entry in self.entries))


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
        return AliasTable(tuple(rows))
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


def write_aliases(path: Path, aliases: AliasTable) -> AliasTable:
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
    if not MENTION_RE.search(unicodedata.normalize("NFKC", source)):
        raise ParseError("missing_required_mention")
    clean_source = MENTION_RE.sub("", unicodedata.normalize("NFKC", source))

    if WEEKEND_HEADER in clean_source:
        entries = _parse_weekend(clean_source, member_index)
        template_type = "weekend_overlay"
    elif WEEKDAY_HEADER in clean_source:
        entries = _parse_weekday(clean_source, member_index)
        template_type = "weekday_ranking"
    else:
        raise ParseError("unknown_template")

    header = _template_header(clean_source)

    identities = [entry.identity_key for entry in entries]
    if len(entries) != 8:
        raise ParseError("participant_count_not_8", [{"count": len(entries)}])
    if len(set(identities)) != 8:
        raise ParseError("duplicate_participant")
    if {entry.rank for entry in entries} != set(range(1, 9)):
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


def _parse_weekend(source: str, member_index: MemberIndex) -> list[ScoreEntry]:
    lines = []
    for raw_line in source.splitlines():
        line = raw_line.strip()
        if not line or WEEKEND_HEADER in line or line.startswith("队长"):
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

    if failures:
        raise ParseError("invalid_pair_lines", failures)
    raw_points = {9 - entry.rank for entry in entries}
    if raw_points != set(range(1, 9)):
        raise ParseError("scores_not_1_to_8", [{"scores": sorted(raw_points)}])
    return entries


def _parse_pair_line(
    line: str,
    member_index: MemberIndex,
) -> tuple[tuple[str, int, MatchResult], tuple[str, int, MatchResult]]:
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


def _parse_weekday(source: str, member_index: MemberIndex) -> list[ScoreEntry]:
    rank_re = re.compile(r"^第\s*([一二三四五六七八1-8])\s*名\s*[:：]\s*(.+?)\s*$")
    entries: list[ScoreEntry] = []
    for line in source.splitlines():
        match = rank_re.match(line.strip())
        if not match:
            continue
        rank_token, input_id = match.groups()
        rank = int(rank_token) if rank_token.isdigit() else RANK_NAMES[rank_token]
        member_match = member_index.resolve(input_id)
        entries.append(
            ScoreEntry(
                input_id=input_id,
                member=member_match.member,
                rank=rank,
                points=9 - rank,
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


def _match_payload(match: MatchResult) -> dict[str, Any]:
    return {
        "input_id": match.input_id,
        "match_method": match.method,
        "confidence": round(match.confidence, 3),
        "candidates": list(match.candidates),
    }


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


def _template_header(source: str) -> tuple[str, str, str] | None:
    def captain_and_car(header: str) -> tuple[str, str]:
        captain_part = header.split("队长", 1)[1] if "队长" in header else ""
        car_match = re.match(r"^(.*?)(\d{3})$", normalize(captain_part))
        if car_match:
            return normalize_identifier(car_match.group(1)), car_match.group(2)
        return normalize_identifier(captain_part), ""

    source = strip_mentions(source)
    lines = [line.strip() for line in source.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if WEEKEND_HEADER in line:
            header = line
            if line == WEEKEND_HEADER and index + 1 < len(lines) and lines[index + 1].startswith("队长"):
                header = f"{line}{lines[index + 1]}"
            captain_id, car_number = captain_and_car(header)
            return normalize(header), captain_id, car_number
        if WEEKDAY_HEADER in line:
            captain_id, car_number = captain_and_car(line)
            return normalize(line), captain_id, car_number
    return None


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
    entry_re = re.compile(r"^\s*\d+\s*[.、]\s*(.+?)\s*$")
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
                entries.append(match.group(1).strip())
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
                or (len(relay.entries) <= 2 and maximum_entries >= 5)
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
        captain_id = header[1] if header else ""
        car_number = header[2] if header else ""
        for index, chain in enumerate(chains):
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


def _relay_completion_timestamp(chain: list[RelaySnapshot]) -> int | None:
    completed = [relay.created_at for relay in chain if len(relay.entries) >= 8]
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
                if sender:
                    evidence.append(
                        (
                            sender,
                            "context_name_introducer",
                            0.82,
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
    return evidence


def enhance_records_with_context(
    records: Iterable[ScoreRecord],
    all_rows: Iterable[sqlite3.Row | dict[str, Any]],
    member_index: MemberIndex,
    progress: Callable[[int, int], None] | None = None,
) -> list[ScoreRecord]:
    rows = list(all_rows)
    revisions = _parse_template_revisions(rows)
    relays = _parse_relay_snapshots(rows, member_index)
    enhanced: list[ScoreRecord] = []
    record_list = list(records)
    relay_chains = _assign_relay_chains(record_list, relays)
    for record_index, record in enumerate(record_list, start=1):
        chain = _related_revision_chain(record, revisions)
        relay_chain = relay_chains.get(record.message_key)
        relay = _chain_roster(relay_chain) if relay_chain else None
        entries: list[ScoreEntry] = []
        for entry in record.entries:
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
        record.entries = entries
        enhanced.append(record)
        if progress:
            progress(record_index, len(record_list))
    return enhanced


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
) -> dict[str, Any]:
    def notify(percent: int, message: str) -> None:
        if progress:
            progress(max(0, min(100, percent)), message)

    notify(2, "Loading group members")
    member_index = MemberIndex.from_database(connection, room_username, aliases)
    aliases = member_index.alias_table
    notify(5, "Loading messages")
    all_rows = connection.execute(
        """
        select message_key, sender_username, sender_room_nickname, created_at,
               content, raw_content, local_type, sort_seq, is_valid, invalid_reason
        from messages
        where room_username = ? and created_at >= ? and created_at < ?
        order by created_at, sort_seq
        """,
        (room_username, start_timestamp, end_timestamp),
    ).fetchall()
    context_rows = connection.execute(
        """
        select message_key, sender_username, sender_room_nickname, created_at,
               content, raw_content, local_type, sort_seq, is_valid, invalid_reason
        from messages
        where room_username = ? and created_at >= ? and created_at < ?
        order by created_at, sort_seq
        """,
        (room_username, max(0, start_timestamp - 7200), end_timestamp),
    ).fetchall()
    rows = [
        row
        for row in all_rows
        if int(row["local_type"]) in (1, 2)
        and "566925" in f"{row['content'] or ''}\n{row['raw_content'] or ''}"
    ]
    notify(
        12,
        f"Loaded {len(all_rows)} messages; {len(rows)} scoring candidates",
    )

    parsed: list[ScoreRecord] = []
    rejected: list[dict[str, Any]] = []
    for row_index, row in enumerate(rows, start=1):
        if not bool(row["is_valid"]):
            rejected.append(_rejected_payload(row, f"message_invalid:{row['invalid_reason']}"))
            continue
        try:
            parsed.append(parse_score_message(row, member_index))
        except ParseError as error:
            rejected.append(_rejected_payload(row, error.reason, error.details))
        if rows and (row_index == len(rows) or row_index % 10 == 0):
            notify(
                12 + int(13 * row_index / len(rows)),
                f"Parsing scoring candidates {row_index}/{len(rows)}",
            )

    notify(25, f"Matching context for {len(parsed)} parsed records")
    parsed = enhance_records_with_context(
        parsed,
        context_rows,
        member_index,
        progress=lambda completed, total: notify(
            25 + int(35 * completed / max(1, total)),
            f"Matching context {completed}/{total}",
        ),
    )
    notify(62, "Deduplicating records")
    structurally_valid, deduplicated = deduplicate_records(parsed, duplicate_window_seconds)

    def accepted(entry: ScoreEntry) -> bool:
        return entry.is_confirmed or (
            trust_context
            and entry.member is not None
            and entry.match_confidence >= 0.75
        )

    pending = [
        record
        for record in structurally_valid
        if any(not accepted(entry) for entry in record.entries)
    ]
    kept = [
        record
        for record in structurally_valid
        if all(accepted(entry) for entry in record.entries)
    ]
    relay_snapshots = _parse_relay_snapshots(context_rows, member_index)
    revision_snapshots = _parse_template_revisions(context_rows)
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
            _relay_completion_timestamp(relay_chain) if relay_chain else None
        ) or first_score_timestamp
    structurally_valid.sort(
        key=lambda record: (record.car_timestamp, record.created_at, record.message_key)
    )
    for index, record in enumerate(structurally_valid, start=1):
        record.column = (
            f"车{index:02d}_{_format_time(record.car_timestamp, timezone, '%m-%d_%H-%M')}"
        )

    rank_table = _build_matrix(kept, "rank")
    points_table = _build_matrix(kept, "points")
    notify(78, "Building rank and points tables")
    for row in rejected:
        row["sent_at"] = _format_time(row["created_at"], timezone)
    all_messages = _all_message_payloads(
        all_rows,
        kept,
        pending,
        deduplicated,
        rejected,
        timezone,
    )
    notify(86, f"Classified {len(all_messages)} messages")
    car_table = _build_car_table_payloads(
        structurally_valid,
        all_rows,
        member_index,
        timezone,
        valid_keys={record.message_key for record in kept},
    )
    notify(96, f"Built {len(car_table)} car rows")
    total_points = sum(int(row.get("合计") or 0) for row in points_table["rows"])
    display_start_timestamp = (
        int(all_rows[0]["created_at"])
        if start_timestamp == 0 and all_rows
        else start_timestamp
    )
    result = {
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
        "all_message_count": len(all_messages),
        "valid_message_count": len(kept),
        "pending_message_count": len(pending),
        "counted_member_count": len(points_table["rows"]),
        "total_points": total_points,
        "deduplicated_message_count": len(deduplicated),
        "rejected_message_count": len(rejected),
        "valid_messages": [_record_payload(record, timezone) for record in kept],
        "pending_messages": [_record_payload(record, timezone) for record in pending],
        "pending_matches": _pending_match_payloads(
            pending,
            timezone,
            trust_context=trust_context,
        ),
        "auto_confirmed_matches": _auto_confirmed_match_payloads(
            kept,
            timezone,
            enabled=trust_context,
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
        "used_aliases": [
            {
                "template_id": row.template_id,
                "room_nickname_id": row.room_nickname_id,
                "battle_id": extract_battle_id(row.battle_id) or row.battle_id,
            }
            for row in _used_alias_rows(kept, aliases)
        ],
        "car_table": car_table,
        "deduplicated_messages": [_record_payload(record, timezone) for record in deduplicated],
        "rejected_messages": rejected,
        "all_messages": all_messages,
        "rank_table": rank_table,
        "points_table": points_table,
    }
    notify(100, "Analysis complete")
    return result


def deduplicate_records(
    records: Iterable[ScoreRecord],
    window_seconds: int = 600,
) -> tuple[list[ScoreRecord], list[ScoreRecord]]:
    active: dict[str, ScoreRecord] = {}
    latest_by_signature: dict[tuple[str, ...], ScoreRecord] = {}
    deduplicated: list[ScoreRecord] = []
    for record in sorted(records, key=lambda item: (item.created_at, item.message_key)):
        previous = latest_by_signature.get(record.participant_signature)
        if previous and record.created_at - previous.created_at <= window_seconds:
            active.pop(previous.message_key, None)
            record.superseded_message_keys = [
                *previous.superseded_message_keys,
                previous.message_key,
            ]
            deduplicated.append(previous)
        active[record.message_key] = record
        latest_by_signature[record.participant_signature] = record
    kept = sorted(active.values(), key=lambda item: (item.created_at, item.message_key))
    return kept, deduplicated


def _record_payload(record: ScoreRecord, timezone: ZoneInfo) -> dict[str, Any]:
    return {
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
                "points": entry.points,
                "pair_index": entry.pair_index,
                "match_method": entry.match_method,
                "match_confidence": round(entry.match_confidence, 3),
                "match_candidates": list(entry.match_candidates),
                "is_confirmed": entry.is_confirmed,
            }
            for entry in record.entries
        ],
        "superseded_message_keys": record.superseded_message_keys,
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
    }


def _pending_match_payloads(
    records: Iterable[ScoreRecord],
    timezone: ZoneInfo,
    *,
    trust_context: bool = False,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in records:
        for entry in record.entries:
            if entry.is_confirmed or (
                trust_context
                and entry.member is not None
                and entry.match_confidence >= 0.75
            ):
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
                    "points_if_confirmed": entry.points,
                    "confirmation_status": "待确认",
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
            if (
                entry.is_confirmed
                or entry.member is None
                or entry.match_confidence < 0.75
            ):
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
                    "points": entry.points,
                    "confirmation_status": "Trust自动确认",
                }
            )
    return rows


def _used_alias_rows(
    records: Iterable[ScoreRecord],
    aliases: AliasTable,
) -> list[AliasRow]:
    used_template_ids: set[str] = set()
    used_room_nickname_ids: set[str] = set()
    for record in records:
        for entry in record.entries:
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
) -> str:
    """Resolve the shorthand a template writes after 队长 to a formal BattleTag."""
    if not captain_id:
        return ""
    match = member_index.resolve(captain_id)
    if match.member and match.member.battle_id:
        return match.member.battle_id
    if relay_chain:
        # The first relay entry is the captain and is usually written in full.
        roster_captain = _chain_roster(relay_chain).captain_id
        if _identifier_similarity(captain_id, roster_captain) >= 0.72:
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
        header = _template_header(record.source_text)
        captain_id = header[1] if header else ""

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
                "scoring_status": "已记分" if record.message_key in valid_keys else "待确认",
                "captain_id": captain_id,
                "captain_battle_id": _captain_battle_id(
                    captain_id,
                    related_relays,
                    member_index,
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
    duplicate_keys = {record.message_key for record in deduplicated_records}
    rejected = {str(row["message_key"]): row["reason"] for row in rejected_messages}
    payloads: list[dict[str, Any]] = []
    for row in rows:
        message_key = str(row["message_key"])
        content = str(row["content"] or "")
        raw_content = str(row["raw_content"] or "")
        combined = f"{content}\n{raw_content}"
        if not bool(row["is_valid"]):
            status = f"无效:{row['invalid_reason'] or 'unknown'}"
        elif message_key in valid_keys:
            status = "有效积分"
        elif message_key in pending_keys:
            status = "积分待确认"
        elif message_key in duplicate_keys:
            status = "十分钟重复"
        elif message_key in rejected:
            status = f"未计入:{rejected[message_key]}"
        elif "#接龙" in combined:
            status = "接龙"
        elif WEEKEND_HEADER in combined or WEEKDAY_HEADER in combined:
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
                "is_valid": bool(row["is_valid"]),
                "invalid_reason": str(row["invalid_reason"] or ""),
                "analysis_status": status,
                "content": content,
            }
        )
    return payloads


def _build_matrix(records: list[ScoreRecord], value_name: str) -> dict[str, Any]:
    columns = [getattr(record, "column") for record in records]
    members: dict[str, Member] = {}
    usernames: dict[str, set[str]] = {}
    values: dict[str, dict[str, int]] = {}
    first_seen: dict[str, tuple[int, int]] = {}
    for game_index, record in enumerate(records):
        for entry_index, entry in enumerate(record.entries):
            if not entry.member:
                continue
            identity = entry.member.score_identity_key
            members.setdefault(identity, entry.member)
            usernames.setdefault(identity, set()).add(entry.member.username)
            first_seen.setdefault(identity, (game_index, entry_index))
            game_values = values.setdefault(identity, {})
            game_column = columns[game_index]
            value = int(getattr(entry, value_name))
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
