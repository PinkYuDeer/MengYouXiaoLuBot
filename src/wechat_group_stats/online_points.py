from __future__ import annotations

import argparse
import base64
import copy
import csv
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time as time_module
import unicodedata
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.comments import Comment
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import Alignment, Border, Color, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .points import (
    AliasRow,
    AliasTable,
    MemberIndex,
    _identity_lookup_key,
    analyze_points,
    extract_battle_id,
    load_aliases,
    normalize_identifier,
    read_csv_text,
    write_aliases,
)
from .rooms import RoomRow, load_room_table
from .cloud_workbook import prepare_cloud_workbook
from .recall_sync import reconcile_log_line, request_recall_reconcile
from .stats_cli import connect
from .workbook_cli import _replace_when_output_is_available, combine_results


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = ROOT / "data" / "wechat-ai" / "group_stats" / "group_stats.db"
DEFAULT_ROOMS = ROOT / "config" / "群组简称表.csv"
DEFAULT_ALIASES = ROOT / "config" / "积分别名表.csv"
DEFAULT_SEASONS = ROOT / "config" / "赛季时间表.csv"
DEFAULT_GAME_ADJUSTMENTS = ROOT / "config" / "奖惩表.csv"
DEFAULT_HISTORY_CONFIRMATIONS = ROOT / "data" / "历史积分ID确认表.csv"
DEFAULT_HISTORICAL_BASELINE = ROOT / "data" / "赛季历史积分基线.csv"
DEFAULT_LEGACY_WORKBOOK = ROOT / "data" / "炉石萌友小酒馆【内战积分表】.xlsx"
DEFAULT_ONLINE_CONFIG = ROOT / "config" / "在线积分表.json"
TIMEZONE = ZoneInfo("Asia/Shanghai")
ONLINE_WORKBOOK_SCHEMA_VERSION = 17
LEADERBOARD_HEADERS = [
    "排名", "战网ID", "总分", "分数排名", "局数", "局数排名",
    "场均分(10场以上）", "胜率", "夺冠", "夺冠率",
    "连胜", "连冠", "连八",
]
ACHIEVEMENT_NUMBER_FORMATS = {
    "连胜": "0",
    "连冠": "0",
    "连八": "0",
}
EMPTY_DATA_FILL = PatternFill("solid", fgColor="E7E6E6")
LEADERBOARD_COLUMN_WIDTHS = {
    "排名": 7, "战网ID": 20, "总分": 10, "分数排名": 10,
    "局数": 8, "参与局数": 8, "局数排名": 10,
    "胜率": 9, "夺冠": 8, "夺冠率": 9,
    "连胜": 8, "连冠": 8, "连八": 8,
}
OVERLAY_COMMENT_MARKER = "weekend_overlay"
OVERLAY_COMMENT_TEXT = "weekend_overlay: 个人积分（叠加后积分），场均分按个人积分计算"
OVERLAY_SCORE_RE = re.compile(r"^\s*(\d+)\s*[（(]\s*(\d+)\s*[）)]\s*$")
CONFIRMATION_COLUMNS = [
    "历史ID",
    "确认战网ID",
    "建议战网ID",
    "匹配规则",
    "可信度",
    "出现赛季",
    "状态",
]

TITLE_FILL = "FFC000"
TITLE_FONT = "3C5F21"
USER_FILL = "F8CBAD"
TOTAL_FILL = "ED7D31"
RANK_FILL = "9DC3E6"
GAMES_FILL = "FFE699"
AVERAGE_FILL = "DAE3F3"
GRID_COLOR = "B7B7B7"
WHITE = "FFFFFF"
THIN = Side(style="thin", color=GRID_COLOR)
TABLE_BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
SCORE_FILLS = (
    PatternFill("solid", fgColor="F7FAFC"),
    PatternFill("solid", fgColor="EDF3F7"),
    PatternFill("solid", fgColor="E8F0F5"),
    PatternFill("solid", fgColor="DEE9F0"),
)
SCORE_HEADER_FILLS = (
    PatternFill("solid", fgColor="D9E7F0"),
    PatternFill("solid", fgColor="C9DCE8"),
)
SUMMARY_COLOR_SCALES = {
    # Extend the updated 8/31 example to three stops for points/games so a
    # handful of very large values do not flatten most of the visible scale.
    "total": (
        Color(theme=0),
        Color(theme=5, tint=0.3999755851924192),
        Color(theme=5),
    ),
    "rank": (
        Color(theme=5),
        Color(theme=5, tint=0.3999755851924192),
        Color(theme=0),
    ),
    "games": (
        Color(theme=0),
        Color(theme=8, tint=0.3999755851924192),
        Color(theme=8),
    ),
    "games_rank": (
        Color(theme=8),
        Color(theme=8, tint=0.3999755851924192),
        Color(theme=0),
    ),
    "average": (Color(rgb="FFFCFCFF"), Color(rgb="FF63BE7B")),
    "win_streak": (
        Color(rgb="FFFCFCFF"), Color(rgb="FFB1DFBC"), Color(rgb="FF63BE7B"),
    ),
    "eighth_streak": (
        Color(rgb="FFFFF5F5"), Color(rgb="FFF4CCCC"), Color(rgb="FFC0504D"),
    ),
}


@dataclass(frozen=True)
class Season:
    name: str
    start: date
    end: date  # date.max represents an end date that has not been decided.
    automatic_start: date
    legacy_sheets: tuple[str, ...]
    archived: bool = False

    @property
    def final(self) -> bool:
        return datetime.now(TIMEZONE).date() > self.end

    def day_label(self, day: date) -> str:
        year = f"{day.year}." if day.year != self.start.year else ""
        return f"{year}{day.month}.{day.day}"

    def calendar_day(self, month: int, day: int, year: int | None = None) -> date | None:
        """Resolve month/day sheet labels, including a calendar-year rollover."""
        years = (year,) if year is not None else (self.start.year, self.start.year + 1)
        for candidate_year in years:
            if candidate_year > date.max.year:
                continue
            try:
                candidate = date(candidate_year, month, day)
            except ValueError:
                continue
            if self.start <= candidate <= self.end:
                return candidate
        return None


@dataclass
class LegacyScore:
    points: int = 0
    games: int = 0
    average_points: int = 0
    average_games: int = 0
    seasons: set[str] | None = None

    def __post_init__(self) -> None:
        if self.seasons is None:
            self.seasons = set()


@dataclass(frozen=True)
class PointTotals:
    """Track displayed totals separately from average-score counters.

    Game-count adjustments affect ``games`` only.  ``average_points`` stores
    personal scores: ordinary awarded points plus the value outside
    parentheses for weekend-overlay games.
    """

    points: int = 0
    games: int = 0
    average_points: int = 0
    average_games: int = 0


@dataclass(frozen=True)
class SeasonPerformance:
    """Actual placements, independent of awarded overlay points or penalties."""

    games: int = 0
    ranked_games: int = 0
    wins: int = 0
    championships: int = 0
    longest_win_streak: int = 0
    longest_championship_streak: int = 0
    longest_eighth_streak: int = 0
    complete: bool = True

    def leaderboard_values(self) -> list[Any]:
        return [
            self.wins / self.games if self.complete and self.games else None,
            self.championships if self.complete else None,
            self.championships / self.games if self.complete and self.games else None,
            self.longest_win_streak if self.longest_win_streak > 6 else None,
            self.longest_championship_streak if self.longest_championship_streak > 2 else None,
            self.longest_eighth_streak if self.longest_eighth_streak >= 3 else None,
        ]


@dataclass(frozen=True)
class HistoricalResolution:
    source_id: str
    battle_id: str
    suggestions: tuple[str, ...]
    method: str
    confidence: float
    seasons: tuple[str, ...]

    @property
    def resolved(self) -> bool:
        return bool(self.battle_id)


# The manual legacy workbook is immutable for the normal realtime loop, but
# ``openpyxl.load_workbook(..., read_only=True)`` still costs about a second on
# every scoring event.  Keep parsed values in-process only: a restart or a
# changed source file always takes the normal parsing path, and callers receive
# copies so no request can mutate the cached snapshot for a later request.
_LEGACY_SCORE_CACHE_MAX_ITEMS = 3
_LEGACY_SCORE_CACHE: OrderedDict[
    tuple[str, tuple[int, int, int, int], tuple[tuple[str, tuple[str, ...]], ...]],
    dict[str, dict[str, LegacyScore]],
] = OrderedDict()
_LEGACY_SCORE_CACHE_LOCK = RLock()


def _parse_date(value: str, field: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except ValueError as error:
        raise ValueError(f"{field} 必须为 YYYY-MM-DD：{value!r}") from error


def load_seasons(path: Path) -> tuple[Season, ...]:
    if not path.is_file():
        raise ValueError(f"赛季时间表不存在：{path}")
    reader = csv.DictReader(io.StringIO(read_csv_text(path), newline=""))
    required = {"赛季", "开始日期", "结束日期", "自动统计开始日期", "历史积分工作表"}
    missing = required.difference(reader.fieldnames or ())
    if missing:
        raise ValueError(f"赛季时间表缺少列：{'、'.join(sorted(missing))}")
    seasons: list[Season] = []
    for row in reader:
        name = str(row.get("赛季") or "").strip()
        if not name:
            continue
        start = _parse_date(str(row["开始日期"]), "开始日期")
        end_text = str(row.get("结束日期") or "").strip()
        end = date.max if end_text in {"", "未定"} else _parse_date(end_text, "结束日期")
        automatic_start = _parse_date(str(row["自动统计开始日期"]), "自动统计开始日期")
        if end < start:
            raise ValueError(f"{name} 的结束日期早于开始日期")
        if automatic_start < start:
            raise ValueError(f"{name} 的自动统计开始日期早于赛季开始日期")
        sheets = tuple(
            item.strip()
            for item in str(row.get("历史积分工作表") or "").split("|")
            if item.strip()
        )
        archived_value = normalize_identifier(str(row.get("封档") or ""))
        archived = archived_value in {"是", "true", "yes", "1", "已封档"}
        if end == date.max and archived:
            raise ValueError(f"{name} 的结束日期未定，不能封档")
        seasons.append(Season(name, start, end, automatic_start, sheets, archived))
    if not seasons:
        raise ValueError("赛季时间表没有有效赛季")
    seasons.sort(key=lambda item: item.start)
    for previous, current in zip(seasons, seasons[1:], strict=False):
        if previous.end == date.max:
            raise ValueError(f"只有最新赛季可将结束日期设为未定；请先确定 {previous.name} 的结束日期")
        if current.start <= previous.end:
            raise ValueError(f"赛季日期重叠：{previous.name} 与 {current.name}")
    return tuple(seasons)


def _seasons_started_through(
    seasons: Sequence[Season], cutoff: date,
) -> tuple[Season, ...]:
    """Keep future season configuration dormant until its calendar start."""
    return tuple(season for season in seasons if season.start <= cutoff)


def load_historical_baseline(path: Path) -> dict[str, dict[str, PointTotals]]:
    if not path.is_file():
        return {}
    required = {"赛季", "战网ID", "积分", "局数", "场均积分合计", "场均局数"}
    reader = csv.DictReader(io.StringIO(read_csv_text(path), newline=""))
    missing = required.difference(reader.fieldnames or ())
    if missing:
        raise ValueError(f"赛季历史积分基线缺少列：{'、'.join(sorted(missing))}")
    result: dict[str, dict[str, PointTotals]] = defaultdict(dict)
    for line, row in enumerate(reader, start=2):
        season = str(row.get("赛季") or "").strip()
        battle_id = extract_battle_id(str(row.get("战网ID") or ""))
        if not season and not battle_id:
            continue
        if not season or not battle_id:
            raise ValueError(f"赛季历史积分基线第 {line} 行缺少赛季或有效战网ID")
        try:
            totals = PointTotals(
                int(str(row["积分"]).strip()),
                int(str(row["局数"]).strip()),
                int(str(row["场均积分合计"]).strip()),
                int(str(row["场均局数"]).strip()),
            )
        except (TypeError, ValueError) as error:
            raise ValueError(f"赛季历史积分基线第 {line} 行数值无效") from error
        if battle_id in result[season]:
            raise ValueError(f"赛季历史积分基线重复：{season} / {battle_id}")
        result[season][battle_id] = totals
    return dict(result)


def load_game_adjustments(
    path: Path, seasons: Sequence[Season]
) -> dict[str, dict[str, int]]:
    """Read signed, season-scoped game adjustments; repeated rows add up."""
    if not path.is_file():
        raise ValueError(f"奖惩表不存在：{path}")
    reader = csv.DictReader(io.StringIO(read_csv_text(path), newline=""))
    missing = {"ID", "赛季", "局数"}.difference(reader.fieldnames or ())
    if missing:
        raise ValueError(f"奖惩表缺少列：{'、'.join(sorted(missing))}")
    season_names = {season.name.casefold(): season.name for season in seasons}
    result: dict[str, dict[str, int]] = defaultdict(dict)
    identity_names: dict[tuple[str, str], str] = {}
    for line, row in enumerate(reader, start=2):
        identity, season_text, delta_text = (
            unicodedata.normalize("NFKC", str(row.get(key) or "")).strip()
            for key in ("ID", "赛季", "局数")
        )
        if not any((identity, season_text, delta_text)):
            continue
        if not re.fullmatch(r".+?\s*#\s*\d+", identity):
            raise ValueError(f"奖惩表第 {line} 行 ID 必须为完整战网ID（名称#数字）")
        season = season_names.get(season_text.casefold())
        if season is None:
            raise ValueError(f"奖惩表第 {line} 行赛季不存在：{season_text}")
        if not re.fullmatch(r"[+-]?\d+", delta_text):
            raise ValueError(f"奖惩表第 {line} 行局数必须为整数，例如 +10 或 -10")
        battle_id = extract_battle_id(identity)
        key = (season, battle_id.casefold())
        battle_id = identity_names.setdefault(key, battle_id)
        result[season][battle_id] = result[season].get(battle_id, 0) + int(delta_text)
    return dict(result)


def apply_game_adjustments(
    totals: Mapping[str, PointTotals], adjustments: Mapping[str, int]
) -> dict[str, PointTotals]:
    """Apply to raw season totals, never to daily data or average counters."""
    result = dict(totals)
    identities = {
        _identity_lookup_key(identity): identity for identity in totals
    }
    for battle_id, delta in adjustments.items():
        if not delta:
            continue
        key = _identity_lookup_key(battle_id)
        identity = identities.setdefault(key, battle_id)
        original = result.get(identity, PointTotals())
        result[identity] = PointTotals(
            original.points,
            original.games + delta,
            original.average_points,
            original.average_games,
        )
    return result


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and (match := OVERLAY_SCORE_RE.fullmatch(value)):
        # The second value is the actual award (pair-summed or multiplied). The first is the
        # player's own 1..8 result, retained only for human-readable auditing.
        return float(match.group(2))
    return None


def _personal_score(value: Any, *, overlay: bool) -> float | None:
    """Return the personal score used for averages before any award bonus."""
    if isinstance(value, str) and (match := OVERLAY_SCORE_RE.fullmatch(value)):
        return float(match.group(1))
    if overlay:
        # A legacy numeric overlay award does not contain enough information
        # to recover the player's own score safely.
        return None
    return _as_number(value)


def _infer_overlay_game_indexes(rows: Sequence[Sequence[Any]], game_count: int) -> set[int]:
    """Infer legacy overlay columns from their impossible-for-ranking scores.

    A normal 8-player ranking column contains values 1..8 and totals at most
    36.  A complete overlay column duplicates four pair sums, totals 72, and
    necessarily contains at least one value above 8.
    """
    overlays: set[int] = set()
    for index in range(game_count):
        values = [
            number
            for row in rows
            if index < len(row)
            for number in [_as_number(row[index])]
            if number is not None
        ]
        if any(value > 8 for value in values) or sum(values) > 36:
            overlays.add(index)
    return overlays


def _is_doubles_daily_sheet(sheet: Worksheet) -> bool:
    """Distinguish doubles' legitimate 40-point columns from weekend overlays."""
    return "双打积分表" in str(sheet.cell(1, 1).value or "")


def _legacy_score_cache_key(
    path: Path,
    seasons: Sequence[Season],
) -> tuple[str, tuple[int, int, int, int], tuple[tuple[str, tuple[str, ...]], ...]] | None:
    """Return a content-change-sensitive in-process cache key for legacy scores."""
    try:
        info = path.stat()
    except OSError:
        return None
    signature = (
        int(info.st_size),
        int(getattr(info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000))),
        int(getattr(info, "st_ctime_ns", int(info.st_ctime * 1_000_000_000))),
        int(getattr(info, "st_ino", 0)),
    )
    season_key = tuple(
        (season.name, tuple(season.legacy_sheets)) for season in seasons
    )
    return (str(path.resolve()), signature, season_key)


def _copy_legacy_scores(
    source: Mapping[str, Mapping[str, LegacyScore]],
) -> dict[str, dict[str, LegacyScore]]:
    """Copy mutable ``LegacyScore`` rows before returning a cached snapshot."""
    return {
        season_name: {
            historical_id: LegacyScore(
                points=score.points,
                games=score.games,
                average_points=score.average_points,
                average_games=score.average_games,
                seasons=set(score.seasons or ()),
            )
            for historical_id, score in rows.items()
        }
        for season_name, rows in source.items()
    }


def _read_legacy_scores(path: Path, seasons: Sequence[Season]) -> dict[str, dict[str, LegacyScore]]:
    result: dict[str, dict[str, LegacyScore]] = {season.name: {} for season in seasons}
    needed = {sheet for season in seasons for sheet in season.legacy_sheets}
    if not needed:
        return result
    if not path.is_file():
        raise ValueError(f"历史积分表不存在：{path}")
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        missing = sorted(needed.difference(workbook.sheetnames))
        if missing:
            raise ValueError(f"历史积分表缺少工作表：{'、'.join(missing)}")
        for season in seasons:
            aggregate = result[season.name]
            for sheet_name in season.legacy_sheets:
                sheet = workbook[sheet_name]
                rows = sheet.iter_rows(values_only=True)
                next(rows, None)  # merged title row
                headers = tuple(next(rows, ()))
                summary_column = len(headers)
                for column, value in enumerate(headers[1:], start=1):
                    header = normalize_identifier(str(value or ""))
                    if header in {"总分", "合计"}:
                        summary_column = column
                        break
                else:
                    # S1 only has one summary column at the end.
                    summary_column = max(1, len(headers) - 1)
                data_rows = list(rows)
                game_count = max(0, summary_column - 1)
                overlay_indexes = _infer_overlay_game_indexes(
                    [values[1:summary_column] for values in data_rows],
                    game_count,
                )
                for values in data_rows:
                    historical_id = str((values[0] if values else None) or "").strip()
                    if not historical_id:
                        continue
                    played = [
                        number
                        for number in (_as_number(value) for value in values[1:summary_column])
                        if number is not None
                    ]
                    if not played:
                        continue
                    score = aggregate.setdefault(historical_id, LegacyScore())
                    score.points += int(round(sum(played)))
                    score.games += len(played)
                    average_played = [
                        number
                        for index, value in enumerate(values[1:summary_column])
                        if index not in overlay_indexes
                        and (number := _as_number(value)) is not None
                    ]
                    score.average_points += int(round(sum(average_played)))
                    score.average_games += len(average_played)
                    score.seasons.add(season.name)
    finally:
        workbook.close()
    return result


def load_legacy_scores(path: Path, seasons: Sequence[Season]) -> dict[str, dict[str, LegacyScore]]:
    """Load legacy values, reusing one immutable-in-practice workbook per process.

    The source's size, timestamps, inode, and requested historical sheet list
    form the cache key.  This deliberately does not persist parsed score data:
    a process restart remains conservative and configuration/source edits are
    visible immediately.
    """
    cache_key = _legacy_score_cache_key(path, seasons)
    if cache_key is not None:
        with _LEGACY_SCORE_CACHE_LOCK:
            cached = _LEGACY_SCORE_CACHE.get(cache_key)
            if cached is not None:
                _LEGACY_SCORE_CACHE.move_to_end(cache_key)
                return _copy_legacy_scores(cached)

    parsed = _read_legacy_scores(path, seasons)
    if cache_key is not None:
        with _LEGACY_SCORE_CACHE_LOCK:
            _LEGACY_SCORE_CACHE[cache_key] = _copy_legacy_scores(parsed)
            _LEGACY_SCORE_CACHE.move_to_end(cache_key)
            while len(_LEGACY_SCORE_CACHE) > _LEGACY_SCORE_CACHE_MAX_ITEMS:
                _LEGACY_SCORE_CACHE.popitem(last=False)
    return parsed


def _load_confirmations(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    reader = csv.DictReader(io.StringIO(read_csv_text(path), newline=""))
    confirmations: dict[str, str] = {}
    for row in reader:
        source_id = str(row.get("历史ID") or "").strip()
        battle_id = extract_battle_id(str(row.get("确认战网ID") or ""))
        if source_id and battle_id:
            confirmations[normalize_identifier(source_id)] = battle_id
    return confirmations


def _alias_battle_id(source_id: str, aliases: AliasTable) -> str:
    key = normalize_identifier(source_id)
    matches = {
        extract_battle_id(row.battle_id)
        for row in aliases.rows
        if key
        in {
            normalize_identifier(row.template_id),
            normalize_identifier(row.room_nickname_id),
            normalize_identifier(extract_battle_id(row.room_nickname_id)),
        }
        and extract_battle_id(row.battle_id)
    }
    return next(iter(matches)) if len(matches) == 1 else ""


def resolve_historical_ids(
    legacy: Mapping[str, Mapping[str, LegacyScore]],
    member_indexes: Sequence[MemberIndex],
    aliases: AliasTable,
    confirmations_path: Path,
) -> tuple[dict[str, HistoricalResolution], list[HistoricalResolution]]:
    confirmations = _load_confirmations(confirmations_path)
    occurrences: dict[str, tuple[str, set[str]]] = {}
    for season_name, rows in legacy.items():
        for source_id in rows:
            key = normalize_identifier(source_id)
            if key not in occurrences:
                occurrences[key] = (source_id, set())
            occurrences[key][1].add(season_name)

    resolved: dict[str, HistoricalResolution] = {}
    audit: list[HistoricalResolution] = []
    exact_members: dict[str, set[str]] = defaultdict(set)
    searchable_values: dict[str, set[str]] = defaultdict(set)
    for index in member_indexes:
        for member in index.members:
            battle_id = member.battle_id
            if not battle_id:
                continue
            room_key = normalize_identifier(member.room_nickname.split("#", 1)[0])
            values = {
                normalize_identifier(member.room_nickname),
                room_key,
                normalize_identifier(member.global_nickname),
                normalize_identifier(member.remark),
                normalize_identifier(member.alias),
            }
            for value in values:
                if value:
                    exact_members[value].add(battle_id)
                    searchable_values[battle_id].add(value)

    def indexed_match(key: str) -> tuple[set[str], str, float]:
        exact_candidates = exact_members.get(key, set())
        if exact_candidates:
            return set(exact_candidates), "exact", 0.96
        if len(key) >= 2:
            candidates = {
                battle_id
                for battle_id, values in searchable_values.items()
                if any(key in value for value in values)
            }
            if candidates:
                return candidates, "contains", 0.90
        if len(key) >= 3:
            candidates = {
                battle_id
                for battle_id, values in searchable_values.items()
                if any(len(value) >= 3 and value in key for value in values)
            }
            if candidates:
                return candidates, "reverse_contains", 0.86
        if len(key) >= 4:
            def subsequence(needle: str, haystack: str) -> bool:
                iterator = iter(haystack)
                return all(character in iterator for character in needle)

            candidates = {
                battle_id
                for battle_id, values in searchable_values.items()
                if any(subsequence(key, value) for value in values)
            }
            if candidates:
                return candidates, "subsequence", 0.84
        return set(), "not_found", 0.0

    for key, (source_id, season_names) in sorted(occurrences.items()):
        exact = extract_battle_id(source_id)
        confirmed = confirmations.get(key, "")
        configured = _alias_battle_id(source_id, aliases)
        if confirmed:
            resolution = HistoricalResolution(
                source_id, confirmed, (confirmed,), "人工确认", 1.0, tuple(sorted(season_names))
            )
        elif exact:
            resolution = HistoricalResolution(
                source_id, exact, (exact,), "历史ID已是战网ID", 1.0, tuple(sorted(season_names))
            )
        elif configured:
            resolution = HistoricalResolution(
                source_id, configured, (configured,), "积分别名表", 1.0, tuple(sorted(season_names))
            )
        else:
            candidates, method, confidence = indexed_match(key)
            suggestions = tuple(sorted(candidates))
            if len(candidates) == 1:
                battle_id = next(iter(candidates))
                resolution = HistoricalResolution(
                    source_id,
                    battle_id,
                    suggestions,
                    f"唯一匹配:{method}",
                    confidence,
                    tuple(sorted(season_names)),
                )
            else:
                resolution = HistoricalResolution(
                    source_id,
                    "",
                    suggestions,
                    "多候选" if len(candidates) > 1 else "未匹配",
                    confidence,
                    tuple(sorted(season_names)),
                )
        resolved[key] = resolution
        audit.append(resolution)
    return resolved, audit


def write_confirmation_table(path: Path, audit: Sequence[HistoricalResolution]) -> None:
    previous = _load_confirmations(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=CONFIRMATION_COLUMNS)
    writer.writeheader()
    for item in audit:
        writer.writerow(
            {
                "历史ID": item.source_id,
                "确认战网ID": previous.get(normalize_identifier(item.source_id), ""),
                "建议战网ID": " | ".join(item.suggestions),
                "匹配规则": item.method,
                "可信度": f"{item.confidence:.0%}",
                "出现赛季": "、".join(item.seasons),
                "状态": (
                    "已确认" if item.method == "人工确认"
                    else "自动唯一" if item.resolved
                    else "待确认"
                ),
            }
        )
    payload = ("\ufeff" + buffer.getvalue()).encode("utf-8")
    if path.is_file() and path.read_bytes() == payload:
        return
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(payload)
    os.replace(temporary, path)


def aggregate_legacy(
    legacy: Mapping[str, Mapping[str, LegacyScore]],
    resolutions: Mapping[str, HistoricalResolution],
) -> dict[str, dict[str, PointTotals]]:
    result: dict[str, dict[str, PointTotals]] = {}
    for season_name, rows in legacy.items():
        totals: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
        for source_id, score in rows.items():
            resolution = resolutions[normalize_identifier(source_id)]
            if not resolution.resolved:
                continue
            totals[resolution.battle_id][0] += score.points
            totals[resolution.battle_id][1] += score.games
            totals[resolution.battle_id][2] += score.average_points
            totals[resolution.battle_id][3] += score.average_games
        result[season_name] = {
            battle_id: PointTotals(*values) for battle_id, values in totals.items()
        }
    return result


def _day_bounds(day: date) -> tuple[int, int]:
    start = datetime.combine(day, time.min, TIMEZONE)
    end = start + timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


def _analyze_rooms(
    connection: sqlite3.Connection,
    rooms: Sequence[RoomRow],
    start_day: date,
    end_day: date,
    aliases: AliasTable,
    trust: bool,
    label: str,
    *,
    aliases_path: Path | None = None,
    compact: bool = False,
) -> list[dict[str, Any]]:
    start, _ = _day_bounds(start_day)
    _, end = _day_bounds(end_day)
    results: list[dict[str, Any]] = []
    enriched_aliases = aliases
    for position, room in enumerate(rooms, start=1):
        print(f"  [{position}/{len(rooms)}] {label}：分析 {room.label}", flush=True)
        result = analyze_points(
            connection,
            room.room_username,
            start,
            end,
            timezone=TIMEZONE,
            aliases=enriched_aliases,
            trust_context=trust,
            compact=compact,
        )
        alias_rows = result.get("aliases_table")
        if isinstance(alias_rows, list):
            try:
                candidate_aliases = AliasTable(tuple(
                    AliasRow(
                        str(row["template_id"] or "").strip(),
                        str(row["room_nickname_id"] or "").strip(),
                        str(row["battle_id"] or "").strip(),
                    )
                    for row in alias_rows
                    if isinstance(row, Mapping)
                    and str(row.get("battle_id") or "").strip()
                    and (
                        str(row.get("template_id") or "").strip()
                        or str(row.get("room_nickname_id") or "").strip()
                    )
                ))
                # MemberIndex only enriches existing rows. Treat a row-count
                # mismatch as an analysis contract issue rather than erasing
                # operator-maintained aliases from the CSV.
                if len(candidate_aliases.rows) == len(enriched_aliases.rows):
                    enriched_aliases = candidate_aliases
            except (KeyError, TypeError):
                # Analysis output is validated by downstream workbook builders;
                # an unexpected optional alias payload must not silently rewrite
                # the operator-maintained CSV.
                enriched_aliases = aliases
        result["room_short_name"] = room.short_name
        result["room_display_name"] = room.display_name
        cross_duplicates = result.get("cross_room_deduplicated_message_count", 0)
        if cross_duplicates:
            print(f"    跨群重复报分：{cross_duplicates} 条不计入；来源见核查表“全部消息”。", flush=True)
        results.append(result)
    if aliases_path is not None and enriched_aliases != aliases:
        write_aliases(aliases_path, enriched_aliases)
        print(f"  别名表已同步当前群昵称：{aliases_path}", flush=True)
    return results


def _points_totals(
    points_table: Mapping[str, Any],
) -> dict[str, PointTotals]:
    return {
        str(row["群昵称"]): PointTotals(
            int(row["合计"] or 0),
            int(row["局数"] or 0),
            int(row["合计"] or 0),
            int(row["局数"] or 0),
        )
        for row in points_table["rows"]
    }


def _merge_totals(*sources: Mapping[str, PointTotals]) -> dict[str, PointTotals]:
    aggregate: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    identities: dict[str, str] = {}
    for source in sources:
        for battle_id, totals in source.items():
            # Retain the full #suffix boundary and one display spelling, while
            # combining equivalent tags from every room and historical day.
            key = _identity_lookup_key(battle_id)
            identity = identities.setdefault(key, battle_id)
            aggregate[identity][0] += totals.points
            aggregate[identity][1] += totals.games
            aggregate[identity][2] += totals.average_points
            aggregate[identity][3] += totals.average_games
    return {battle_id: PointTotals(*value) for battle_id, value in aggregate.items()}


def _competition_ranks(values: Sequence[int]) -> list[int]:
    ordered = sorted(set(values), reverse=True)
    ranks = {value: 1 + sum(1 for other in values if other > value) for value in ordered}
    return [ranks[value] for value in values]


def _combined_ordinary_game_columns(results: Sequence[Mapping[str, Any]]) -> set[str]:
    """Return ordinary columns so overlay cells can retain their audit format."""
    columns: set[str] = set()
    for result in results:
        shorthand = result["room_short_name"] or result["room_username"]
        prefix = f"{shorthand}群" if str(shorthand).isdigit() else str(shorthand)
        for record in [*result["valid_messages"], *result["pending_messages"]]:
            if record["template_type"] != "weekend_overlay":
                columns.add(f"{prefix}-{record['game_column']}")
    return columns


def _combined_multiplier_game_points(results: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    columns: dict[str, dict[str, int]] = {}
    for result in results:
        shorthand = result["room_short_name"] or result["room_username"]
        prefix = f"{shorthand}群" if str(shorthand).isdigit() else str(shorthand)
        for record in [*result["valid_messages"], *result["pending_messages"]]:
            if any(int(entry.get("points_multiplier", 1)) > 1 for entry in record["participants"]):
                columns[f"{prefix}-{record['game_column']}"] = {
                    entry["room_nickname"]: int(entry["personal_points"])
                    for entry in record["participants"] if entry.get("room_nickname")
                }
    return columns


def _overlay_records(
    results: Sequence[Mapping[str, Any]],
) -> list[dict[str, tuple[int, int]]]:
    """Build BattleTag -> (raw 1..8 score, awarded pair score) maps."""
    records: list[dict[str, tuple[int, int]]] = []
    for result in results:
        for record in [*result["valid_messages"], *result["pending_messages"]]:
            if record["template_type"] != "weekend_overlay" or record.get("scoring_hold_reason"):
                continue
            values: dict[str, tuple[int, int]] = {}
            for participant in record["participants"]:
                battle_id = extract_battle_id(str(participant["room_nickname"] or ""))
                if not battle_id:
                    values = {}
                    break
                values[normalize_identifier(battle_id)] = (
                    9 - int(participant["rank"]),
                    int(participant["points"]),
                )
            if len(values) == 8:
                records.append(values)
    return records


def leaderboard_rows(
    totals: Mapping[str, PointTotals],
    performance: Mapping[str, SeasonPerformance] | None = None,
) -> list[list[Any]]:
    ordered = sorted(totals.items(), key=lambda item: (-item[1].games, -item[1].points, item[0]))
    points = [value.points for _, value in ordered]
    games = [value.games for _, value in ordered]
    point_ranks = _competition_ranks(points)
    game_ranks = _competition_ranks(games)
    rows: list[list[Any]] = []
    for position, ((battle_id, totals), score_rank, game_rank) in enumerate(
        zip(ordered, point_ranks, game_ranks, strict=True), start=1
    ):
        rows.append(
            [
                position,
                battle_id,
                totals.points,
                score_rank,
                totals.games,
                game_rank,
                (
                    round(totals.average_points / totals.average_games, 2)
                    if totals.average_games >= 10
                    else None
                ),
            ]
        )
        if performance is not None:
            # Missing history is unavailable, not a fabricated zero-win season.
            item = performance.get(battle_id, SeasonPerformance(complete=False))
            rows[-1].extend(item.leaderboard_values())
    return rows


def _daily_game_header(value: Any) -> Any:
    """Format the shared car ID for display without changing the lookup key."""
    match = re.fullmatch(
        r"(.+-车\d+)[_-](?:(\d{4})[-/])?(\d{2})[-/](\d{2})[_-](\d{2})[-:](\d{2})", str(value)
    )
    if not match:
        return value
    prefix, year, month, day, hour, minute = match.groups()
    year_prefix = f"{year}/" if year else ""
    return f"{prefix}-{year_prefix}{month}/{day}-{hour}:{minute}"


def daily_rows(
    points_table: Mapping[str, Any],
    *,
    rank_table: Mapping[str, Any] | None = None,
    ordinary_game_columns: set[str] | None = None,
    multiplier_game_points: Mapping[str, Mapping[str, int]] | None = None,
) -> tuple[list[str], list[list[Any]], set[int]]:
    source_columns = list(points_table["columns"])
    game_columns = source_columns[1:-2]
    if ordinary_game_columns is None:
        inferred_overlay_indexes = _infer_overlay_game_indexes(
            [[row[column] for column in game_columns] for row in points_table["rows"]],
            len(game_columns),
        )
        ordinary_game_columns = {
            column for index, column in enumerate(game_columns) if index not in inferred_overlay_indexes
        }
    overlay_indexes = {
        index for index, column in enumerate(game_columns) if column not in ordinary_game_columns
    }
    ranks_by_identity = {
        str(row["群昵称"]): row for row in (rank_table or {}).get("rows", [])
    }
    ordered = sorted(
        points_table["rows"],
        key=lambda row: (-int(row["合计"] or 0), -int(row["局数"] or 0), str(row["群昵称"])),
    )
    points = [int(row["合计"] or 0) for row in ordered]
    games = [int(row["局数"] or 0) for row in ordered]
    point_ranks = _competition_ranks(points)
    game_ranks = _competition_ranks(games)
    headers = [
        "战网ID",
        *(_daily_game_header(column) for column in game_columns),
        "总分",
        "分数排名",
        "参与局数",
        "局数排名",
        "场均分",
    ]
    rows: list[list[Any]] = []
    for row, point_rank, game_rank in zip(ordered, point_ranks, game_ranks, strict=True):
        games = int(row["局数"] or 0)
        score = int(row["合计"] or 0)
        rank_row = ranks_by_identity.get(str(row["群昵称"]), {})
        displayed_games: list[Any] = []
        average_values: list[int] = []
        for index, column in enumerate(game_columns):
            value = row[column]
            if value is None:
                displayed_games.append(value)
                continue
            personal = (multiplier_game_points or {}).get(column, {}).get(str(row["群昵称"]))
            if personal is not None:
                displayed_games.append(f"{personal}({int(value)})")
                average_values.append(personal)
                continue
            if index not in overlay_indexes:
                displayed_games.append(value)
                average_values.append(int(value))
                continue
            rank = rank_row.get(column)
            if rank is not None:
                average_values.append(9 - int(rank))
            displayed_games.append(
                f"{9 - int(rank)}({int(value)})" if rank is not None else value
            )
        rows.append(
            [
                row["群昵称"],
                *displayed_games,
                score,
                point_rank,
                games,
                game_rank,
                round(sum(average_values) / len(average_values), 2)
                if average_values
                else None,
            ]
        )
    return headers, rows, overlay_indexes


def _daily_values_from_sheet(
    sheet: Worksheet,
    overlay_records: Sequence[Mapping[str, tuple[int, int]]] = (),
) -> tuple[list[str], list[list[Any]], set[int]]:
    header_row = next(
        (
            row
            for row in range(1, min(4, sheet.max_row) + 1)
            if "战网id" in normalize_identifier(str(sheet.cell(row, 1).value or ""))
            or "群昵称" in normalize_identifier(str(sheet.cell(row, 1).value or ""))
        ),
        1,
    )
    headers = [normalize_identifier(str(sheet.cell(header_row, column).value or "")) for column in range(1, sheet.max_column + 1)]
    summary_columns = [
        index
        for index, value in enumerate(headers, start=1)
        if value in {"积分", "总分", "合计", "局数", "参与局数", "分数排名", "局数排名", "场均分", "场均分(10场以上)"}
    ]
    game_end = min(summary_columns, default=sheet.max_column + 1) - 1
    raw_rows: list[tuple[str, list[Any]]] = []
    for row in range(header_row + 1, sheet.max_row + 1):
        raw_id = str(sheet.cell(row, 1).value or "").strip()
        battle_id = extract_battle_id(raw_id)
        if not battle_id:
            continue
        values = [sheet.cell(row, column).value for column in range(2, game_end + 1)]
        raw_rows.append((battle_id, values))
    raw_rows.sort(
        key=lambda item: (
            -sum(
                number
                for value in item[1]
                if (number := _as_number(value)) is not None
            ),
            -sum(1 for value in item[1] if _as_number(value) is not None),
            item[0],
        )
    )
    points = [
        int(
            round(
                sum(
                    number
                    for value in values
                    if (number := _as_number(value)) is not None
                )
            )
        )
        for _, values in raw_rows
    ]
    games = [sum(1 for value in values if _as_number(value) is not None) for _, values in raw_rows]
    overlay_indexes = _infer_overlay_game_indexes(
        [values for _, values in raw_rows],
        max(0, game_end - 1),
    )
    for index in overlay_indexes:
        actual = {
            normalize_identifier(battle_id): int(round(number))
            for battle_id, values in raw_rows
            if index < len(values)
            and (number := _as_number(values[index])) is not None
        }
        matches = [
            record
            for record in overlay_records
            if actual
            and all(key in record and record[key][1] == points for key, points in actual.items())
        ]
        if len(matches) != 1:
            continue
        matched = matches[0]
        for battle_id, values in raw_rows:
            key = normalize_identifier(battle_id)
            if index < len(values) and key in matched and _as_number(values[index]) is not None:
                raw_score, awarded = matched[key]
                values[index] = f"{raw_score}({awarded})"
    point_ranks = _competition_ranks(points)
    game_ranks = _competition_ranks(games)
    result_headers = [
        "战网ID",
        *(
            _daily_game_header(sheet.cell(header_row, column).value)
            for column in range(2, game_end + 1)
        ),
        "总分",
        "分数排名",
        "参与局数",
        "局数排名",
        "场均分",
    ]
    result_rows = [
        [
            battle_id,
            *values,
            score,
            point_rank,
            game_count,
            game_rank,
            (
                round(sum(average_values) / len(average_values), 2)
                if (
                    average_values := [
                        number
                        for index, value in enumerate(values)
                        if (
                            number := _personal_score(
                                value, overlay=index in overlay_indexes
                            )
                        )
                        is not None
                    ]
                )
                else None
            ),
        ]
        for (battle_id, values), score, point_rank, game_count, game_rank in zip(
            raw_rows, points, point_ranks, games, game_ranks, strict=True
        )
    ]
    return result_headers, result_rows, overlay_indexes


def _daily_sheet_name(season: Season, day: date) -> str:
    return f"{season.name}({season.day_label(day)})"


def _halfwidth_sheet_name(name: str) -> str:
    return name.replace("（", "(").replace("）", ")")


def _normalize_sheet_names(workbook: Workbook) -> None:
    for sheet in workbook.worksheets:
        normalized = _halfwidth_sheet_name(sheet.title)
        if normalized == sheet.title:
            continue
        if normalized in workbook.sheetnames:
            raise ValueError(f"工作表括号规范化后重名：{sheet.title} / {normalized}")
        sheet.title = normalized


def _sheet_day(name: str, seasons: Sequence[Season]) -> date | None:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", name):
        candidate = date.fromisoformat(name)
        return candidate if any(season.start <= candidate <= season.end for season in seasons) else None
    match = re.fullmatch(r"(S\d+)[（(](?:(\d{4})\.)?(\d{1,2})\.(\d{1,2})[）)]", name)
    if not match:
        return None
    season = next((item for item in seasons if item.name.casefold() == match.group(1).casefold()), None)
    if season is None:
        return None
    return season.calendar_day(
        int(match.group(3)), int(match.group(4)), int(match.group(2)) if match.group(2) else None,
    )


def _copy_worksheet(source: Worksheet, target_workbook: Workbook, name: str) -> Worksheet:
    """Copy a process/daily sheet between workbooks without flattening formulas or styles."""
    if name in target_workbook.sheetnames:
        del target_workbook[name]
    target = target_workbook.create_sheet(name)
    for row in source.iter_rows():
        for source_cell in row:
            target_cell = target.cell(source_cell.row, source_cell.column, source_cell.value)
            if source_cell.has_style:
                # Internal _style objects contain workbook-local table IDs.
                # Assign public style components so openpyxl registers them in
                # the target workbook instead of leaving dangling references.
                target_cell.font = copy.copy(source_cell.font)
                target_cell.fill = copy.copy(source_cell.fill)
                target_cell.border = copy.copy(source_cell.border)
                target_cell.alignment = copy.copy(source_cell.alignment)
                target_cell.protection = copy.copy(source_cell.protection)
                target_cell.number_format = source_cell.number_format
            if source_cell.hyperlink:
                target_cell._hyperlink = copy.copy(source_cell.hyperlink)
            if source_cell.comment:
                target_cell.comment = copy.copy(source_cell.comment)
    for key, dimension in source.row_dimensions.items():
        target.row_dimensions[key] = copy.copy(dimension)
    for key, dimension in source.column_dimensions.items():
        target.column_dimensions[key] = copy.copy(dimension)
    for merged in source.merged_cells.ranges:
        target.merge_cells(str(merged))
    for conditional in source.conditional_formatting:
        for rule in conditional.rules:
            target.conditional_formatting.add(
                str(conditional.sqref),
                copy.deepcopy(rule),
            )
    target.sheet_format = copy.copy(source.sheet_format)
    target.sheet_properties = copy.copy(source.sheet_properties)
    target.sheet_state = source.sheet_state
    target.freeze_panes = source.freeze_panes
    target.auto_filter.ref = source.auto_filter.ref
    target.sheet_view.showGridLines = source.sheet_view.showGridLines
    target.page_margins = copy.copy(source.page_margins)
    target.page_setup = copy.copy(source.page_setup)
    target.print_options = copy.copy(source.print_options)
    return target


def _legacy_state_path(output_path: Path) -> Path:
    return output_path.with_suffix(".state.json")


def _read_legacy_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_persistent_state(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically persist local workbook metadata without touching the workbook."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(dict(payload), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _cloud_digest(value: Any) -> str:
    digest = str(value or "").strip().casefold()
    return digest if re.fullmatch(r"[0-9a-f]{40}", digest) else ""


def _cloud_baseline_is_current(
    output_path: Path,
    url: str,
    remote_digest: Any,
    *,
    state: Mapping[str, Any] | None = None,
) -> bool:
    """Whether complete local data and its verified cloud view are current.

    Normal Linux publishing first writes locally and then replaces the Kdocs
    file.  Once that replacement is confirmed, the persistent output and its
    remote hash form a complete cross-machine baseline.  A later run only
    needs ``file_info`` to prove nothing changed remotely; re-reading every
    historical daily sheet adds several independent Kdocs calls without
    improving reconciliation.
    """
    digest = _cloud_digest(remote_digest)
    if not digest or not output_path.is_file():
        return False
    payload = (state if state is not None else _read_legacy_state(
        _legacy_state_path(output_path)
    )).get("cloud_baseline")
    if not isinstance(payload, Mapping):
        return False
    if str(payload.get("url") or "").strip() != str(url or "").strip():
        return False
    if _cloud_digest(payload.get("remote_sha1")) != digest:
        return False
    signature = _legacy_source_signature(output_path)
    return bool(signature is not None and payload.get("output_signature") == signature)


def _record_cloud_baseline(
    output_path: Path,
    url: str,
    remote_digest: Any,
    *,
    published_path: Path | None = None,
) -> None:
    """Record full local data alongside its verified compact cloud view."""
    digest = _cloud_digest(remote_digest)
    if not digest or not output_path.is_file():
        return
    local_digest = hashlib.sha1((published_path or output_path).read_bytes()).hexdigest()
    if local_digest.casefold() != digest:
        raise RuntimeError("云端文件哈希与本地文件不一致，不能缓存在线基准")
    signature = _legacy_source_signature(output_path)
    if signature is None:
        return
    path = _legacy_state_path(output_path)
    payload = _read_legacy_state(path)
    payload["cloud_baseline"] = {
        "url": str(url or "").strip(),
        "remote_sha1": digest,
        "output_signature": signature,
    }
    _write_persistent_state(path, payload)


def _cloud_publication_path(
    output_path: Path, seasons: Sequence[Season], *,
    publication_day: date | None = None,
    legacy_groups: Mapping[str, Sequence[str]] | None = None,
) -> Path:
    day = publication_day or datetime.now(TIMEZONE).date()
    started = [season for season in seasons if season.start <= day]
    if not started:
        raise ValueError("没有已开始的赛季，无法生成云端积分表")
    current = max(started, key=lambda season: season.start)
    cloud_path = prepare_cloud_workbook(
        output_path, season_names=[season.name for season in seasons],
        current_season=current.name, legacy_groups=legacy_groups,
    )
    print(f"  云端精简版：保留 {current.name} 明细及历史排行榜；本地完整历史不变。", flush=True)
    return cloud_path


def _legacy_source_signature(path: Path) -> list[int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return [
        int(info.st_size),
        int(getattr(info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000))),
        int(getattr(info, "st_ctime_ns", int(info.st_ctime * 1_000_000_000))),
        int(getattr(info, "st_ino", 0)),
    ]


def _legacy_source_sha1(path: Path, state: Mapping[str, Any]) -> tuple[str, list[int] | None]:
    """Avoid re-hashing an unchanged manual workbook in the realtime path."""
    signature = _legacy_source_signature(path)
    cached_sha1 = str(state.get("legacy_sha1") or "").casefold()
    if (
        signature is not None
        and state.get("legacy_signature") == signature
        and re.fullmatch(r"[0-9a-f]{40}", cached_sha1)
    ):
        return cached_sha1, signature
    return hashlib.sha1(path.read_bytes()).hexdigest(), signature


def _season_signature(seasons: Sequence[Season]) -> list[dict[str, Any]]:
    """Return the config fields that determine legacy-sheet grouping.

    ``legacy_groups`` is an optimization-only cache.  It is unsafe to reuse
    it after a season boundary, automatic cutover, archive flag, or legacy
    sheet mapping changes: all of those influence which source sheets are
    retained and where they appear in the published workbook.  Store an
    explicit, JSON-stable snapshot alongside the cached grouping rather than
    trusting the source workbook hash alone.
    """
    return [
        {
            "name": season.name,
            "start": season.start.isoformat(),
            "end": season.end.isoformat(),
            "automatic_start": season.automatic_start.isoformat(),
            "legacy_sheets": list(season.legacy_sheets),
            "archived": season.archived,
        }
        for season in seasons
    ]


def _cached_legacy_groups(
    state: Mapping[str, Any], seasons: Sequence[Season]
) -> dict[str, list[str]] | None:
    if state.get("season_signature") != _season_signature(seasons):
        return None
    source = state.get("legacy_groups")
    if not isinstance(source, Mapping):
        return None
    result: dict[str, list[str]] = {}
    for season in seasons:
        values = source.get(season.name)
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            return None
        result[season.name] = list(values)
    return result


def _legacy_groups_from_source(
    source: Workbook, seasons: Sequence[Season]
) -> dict[str, list[str]]:
    legacy_groups: dict[str, list[str]] = {season.name: [] for season in seasons}
    current_season = seasons[-1].name
    for name in source.sheetnames:
        matched_season = next(
            (season for season in seasons if name.startswith(season.name)),
            None,
        )
        if matched_season:
            current_season = matched_season.name
        day = _sheet_day(name, seasons)
        is_automatic_day = bool(
            day is not None
            and matched_season is not None
            and day >= matched_season.automatic_start
        )
        if "排行榜" not in name and not is_automatic_day:
            legacy_groups.setdefault(current_season, []).append(name)
    return legacy_groups


def _write_legacy_state(
    path: Path,
    sha1: str,
    *,
    legacy_signature: Sequence[int] | None = None,
    legacy_groups: Mapping[str, Sequence[str]] | None = None,
    seasons: Sequence[Season] | None = None,
) -> None:
    payload = _read_legacy_state(path)
    payload.update({
        "legacy_sha1": sha1,
        "workbook_schema_version": ONLINE_WORKBOOK_SCHEMA_VERSION,
    })
    if legacy_signature is not None:
        payload["legacy_signature"] = list(legacy_signature)
    if legacy_groups is not None:
        payload["legacy_groups"] = {
            str(name): list(values) for name, values in legacy_groups.items()
        }
    if seasons is not None:
        payload["season_signature"] = _season_signature(seasons)
    _write_persistent_state(path, payload)


def _prepare_persistent_workbook(
    output_path: Path,
    legacy_path: Path,
    seasons: Sequence[Season],
    *,
    state: Mapping[str, Any] | None = None,
) -> tuple[Workbook, bool, str, dict[str, list[str]]]:
    """Use the latest manual workbook as the process-data base.

    A changed manual source is imported once. Existing generated daily sheets
    not present in the manual source are carried forward, so a later migration
    never discards days already published by this program.
    """
    state = state or _read_legacy_state(_legacy_state_path(output_path))
    legacy_sha1, _ = _legacy_source_sha1(legacy_path, state)
    source_changed = (
        not output_path.is_file()
        or state.get("legacy_sha1") != legacy_sha1
        or state.get("workbook_schema_version") != ONLINE_WORKBOOK_SCHEMA_VERSION
    )
    cached_groups = _cached_legacy_groups(state, seasons)
    if not source_changed and cached_groups is not None:
        return load_workbook(output_path), False, legacy_sha1, cached_groups

    source = load_workbook(legacy_path, data_only=False)
    _normalize_sheet_names(source)
    legacy_groups = _legacy_groups_from_source(source, seasons)

    if not source_changed:
        source.close()
        return load_workbook(output_path), False, legacy_sha1, legacy_groups

    previous = load_workbook(output_path) if output_path.is_file() else None
    workbook = source
    for name in list(workbook.sheetnames):
        if "排行榜" in name:
            season = next((item for item in seasons if name.startswith(item.name)), None)
            if season is None or not season.archived:
                del workbook[name]
            continue
        day = _sheet_day(name, seasons)
        season = next(
            (item for item in seasons if day is not None and item.start <= day <= item.end),
            None,
        )
        if season is not None and day >= season.automatic_start:
            # Automatic days belong to this program, never to the mutable
            # manual source. Otherwise a later source-file update silently
            # restores an old temporary style/data snapshot such as S3(8.31).
            del workbook[name]
    source_days = {
        day for name in workbook.sheetnames if (day := _sheet_day(name, seasons)) is not None
    }
    if previous is not None:
        try:
            for name in previous.sheetnames:
                day = _sheet_day(name, seasons)
                if day is not None and day not in source_days:
                    _copy_worksheet(previous[name], workbook, _halfwidth_sheet_name(name))
        finally:
            previous.close()
    return workbook, True, legacy_sha1, legacy_groups


def _daily_sheet_totals(sheet: Worksheet) -> dict[str, PointTotals]:
    header_row = next(
        (
            row
            for row in range(1, min(4, sheet.max_row) + 1)
            if "战网id" in normalize_identifier(str(sheet.cell(row, 1).value or ""))
            or "群昵称" in normalize_identifier(str(sheet.cell(row, 1).value or ""))
        ),
        1,
    )
    headers = [normalize_identifier(str(sheet.cell(header_row, column).value or "")) for column in range(1, sheet.max_column + 1)]
    games_column = next(
        (index for index, value in enumerate(headers, start=1) if value in {"局数", "参与局数"}),
        0,
    )
    points_column = next(
        (index for index, value in enumerate(headers, start=1) if value in {"积分", "总分", "合计"}),
        0,
    )
    game_end = min(
        (column for column in (games_column, points_column) if column),
        default=sheet.max_column + 1,
    ) - 1
    game_count = max(0, game_end - 1)
    game_rows = [
        [sheet.cell(row, column).value for column in range(2, game_end + 1)]
        for row in range(header_row + 1, sheet.max_row + 1)
    ]
    overlay_indexes = (
        set()
        if _is_doubles_daily_sheet(sheet)
        else _infer_overlay_game_indexes(game_rows, game_count)
    )
    overlay_indexes.update(
        index
        for index in range(game_count)
        if (
            sheet.cell(header_row, index + 2).comment
            and OVERLAY_COMMENT_MARKER
            in str(sheet.cell(header_row, index + 2).comment.text or "")
        )
    )
    sources: list[dict[str, PointTotals]] = []
    for row in range(header_row + 1, sheet.max_row + 1):
        raw_id = str(sheet.cell(row, 1).value or "").strip()
        battle_id = extract_battle_id(raw_id)
        if not battle_id:
            continue
        game_values = [
            sheet.cell(row, column).value for column in range(2, game_end + 1)
        ]
        if games_column and points_column:
            games_value = _as_number(sheet.cell(row, games_column).value)
            points_value = _as_number(sheet.cell(row, points_column).value)
            games = int(round(games_value or 0))
            points = int(round(points_value or 0))
        else:
            values = [
                number
                for number in (
                    _as_number(sheet.cell(row, column).value)
                    for column in range(2, sheet.max_column + 1)
                )
                if number is not None
            ]
            games = len(values)
            points = int(round(sum(values)))
        average_values = [
            number
            for index, value in enumerate(game_values)
            if (number := _personal_score(value, overlay=index in overlay_indexes))
            is not None
        ]
        if games or points:
            sources.append({battle_id: PointTotals(
                points,
                games,
                int(round(sum(average_values))),
                len(average_values),
            )})
    return _merge_totals(*sources)


def _refresh_detail_average_column(
    sheet: Worksheet,
) -> tuple[dict[str, PointTotals], bool]:
    """Recalculate a detail sheet's average from every played game."""
    header_row = next(
        (
            row
            for row in range(1, min(4, sheet.max_row) + 1)
            if any(
                normalize_identifier(str(sheet.cell(row, column).value or ""))
                in {"用户", "战网id", "战网id/群昵称", "群昵称"}
                for column in range(1, min(3, sheet.max_column) + 1)
            )
        ),
        2,
    )
    headers = [
        normalize_identifier(str(sheet.cell(header_row, column).value or ""))
        for column in range(1, sheet.max_column + 1)
    ]
    id_column = next(
        (
            index
            for index, value in enumerate(headers, start=1)
            if value in {"用户", "战网id", "战网id/群昵称", "群昵称"}
        ),
        0,
    )
    total_column = next(
        (
            index
            for index, value in enumerate(headers, start=1)
            if value in {"积分", "总分", "合计"}
        ),
        0,
    )
    average_column = next(
        (
            index
            for index, value in enumerate(headers, start=1)
            if value.startswith("场均分")
        ),
        0,
    )
    if not id_column or not total_column or not average_column:
        return {}, False

    game_start = id_column + 1
    game_end = total_column - 1
    game_count = max(0, game_end - game_start + 1)
    game_rows = [
        [sheet.cell(row, column).value for column in range(game_start, game_end + 1)]
        for row in range(header_row + 1, sheet.max_row + 1)
    ]
    overlay_indexes = (
        set()
        if _is_doubles_daily_sheet(sheet)
        else _infer_overlay_game_indexes(game_rows, game_count)
    )
    overlay_indexes.update(
        index
        for index in range(game_count)
        if (
            sheet.cell(header_row, game_start + index).comment
            and OVERLAY_COMMENT_MARKER
            in str(sheet.cell(header_row, game_start + index).comment.text or "")
        )
    )
    for index in overlay_indexes:
        sheet.cell(header_row, game_start + index).comment = Comment(
            OVERLAY_COMMENT_TEXT,
            "wechat-points",
        )
    for column in range(game_start, game_end + 1):
        sheet.column_dimensions[get_column_letter(column)].width = 5

    minimum_games = 10 if "10场" in headers[average_column - 1] else 1
    totals: dict[str, PointTotals] = {}
    changed = False
    for row in range(header_row + 1, sheet.max_row + 1):
        raw_id = str(sheet.cell(row, id_column).value or "").strip()
        if not raw_id:
            continue
        average_values = [
            number
            for index, column in enumerate(range(game_start, game_end + 1))
            if (
                number := _personal_score(
                    sheet.cell(row, column).value,
                    overlay=index in overlay_indexes,
                )
            )
            is not None
        ]
        key = normalize_identifier(extract_battle_id(raw_id) or raw_id)
        totals[key] = PointTotals(
            average_points=int(round(sum(average_values))),
            average_games=len(average_values),
        )
        value = (
            round(sum(average_values) / len(average_values), 2)
            if len(average_values) >= minimum_games
            else None
        )
        cell = sheet.cell(row, average_column)
        if cell.value != value:
            cell.value = value
            changed = True
    return totals, changed


def _refresh_leaderboard_average_column(
    sheet: Worksheet,
    totals: Mapping[str, PointTotals],
) -> bool:
    """Apply recalculated legacy detail averages to an archived leaderboard."""
    headers = [
        normalize_identifier(str(sheet.cell(2, column).value or ""))
        for column in range(1, sheet.max_column + 1)
    ]
    id_column = next(
        (
            index
            for index, value in enumerate(headers, start=1)
            if value in {"用户", "战网id", "战网id/群昵称", "群昵称"}
        ),
        0,
    )
    average_column = next(
        (
            index
            for index, value in enumerate(headers, start=1)
            if value.startswith("场均分")
        ),
        0,
    )
    if not id_column or not average_column:
        return False
    minimum_games = 10 if "10场" in headers[average_column - 1] else 1
    changed = False
    for row in range(3, sheet.max_row + 1):
        raw_id = str(sheet.cell(row, id_column).value or "").strip()
        key = normalize_identifier(extract_battle_id(raw_id) or raw_id)
        item = totals.get(key)
        if item is None:
            continue
        value = (
            round(item.average_points / item.average_games, 2)
            if item.average_games >= minimum_games
            else None
        )
        cell = sheet.cell(row, average_column)
        if cell.value != value:
            cell.value = value
            changed = True
    return changed


def _season_daily_totals(
    workbook: Workbook, season: Season, seasons: Sequence[Season]
) -> dict[str, PointTotals]:
    sources = [
        _daily_sheet_totals(workbook[name])
        for name in workbook.sheetnames
        if (day := _sheet_day(name, seasons)) is not None
        and season.start <= day <= season.end
        and day >= season.automatic_start
    ]
    return _merge_totals(*sources)


def _game_order_key(header: Any, day: date, sheet_name: str, column: int) -> tuple:
    match = re.search(
        r"车\d+[_-](\d{2})[-/](\d{2})[_-](\d{2})[-:](\d{2})", str(header)
    )
    if match:
        month, day_number, hour, minute = map(int, match.groups())
        try:
            instant = datetime(day.year, month, day_number, hour, minute)
        except ValueError:
            instant = datetime.combine(day, time.min)
    else:
        instant = datetime.combine(day, time.min)
    return instant, sheet_name, column


def _detail_sheets_performance(
    workbook: Workbook,
    sheet_days: Sequence[tuple[str, date]],
    totals: Mapping[str, PointTotals],
    *,
    doubles: bool = False,
    game_time: Callable[[Any], datetime] | None = None,
) -> dict[str, SeasonPerformance]:
    """Read existing game cells once; do not rescan the message database.

    Unknown personal results interrupt streaks. Missing fixed historical games
    suppress full-season ratios/counts, but a verified automatic-period streak
    is still a genuine achievement. Non-participation never interrupts a streak.
    """
    identities = {_identity_lookup_key(key): key for key in totals}
    events: dict[str, list[tuple[tuple, int | None]]] = defaultdict(list)
    for name, day in sheet_days:
        sheet = workbook[name]
        header_row = next(
            (
                row for row in range(1, min(4, sheet.max_row) + 1)
                if "战网id" in normalize_identifier(str(sheet.cell(row, 1).value or ""))
                or "群昵称" in normalize_identifier(str(sheet.cell(row, 1).value or ""))
            ),
            1,
        )
        game_end = next(
            (
                column - 1 for column in range(2, sheet.max_column + 1)
                if normalize_identifier(str(sheet.cell(header_row, column).value or ""))
                in {"积分", "总分", "合计", "局数", "参与局数", "分数排名", "局数排名"}
            ),
            sheet.max_column,
        )
        rows = [
            [cell.value for cell in row]
            for row in sheet.iter_rows(
                min_row=header_row + 1, max_row=sheet.max_row,
                min_col=1, max_col=game_end,
            )
        ]
        overlay_indexes = (
            set() if doubles
            else _infer_overlay_game_indexes([row[1:] for row in rows], max(0, game_end - 1))
        )
        overlay_indexes.update(
            column - 2 for column in range(2, game_end + 1)
            if sheet.cell(header_row, column).comment
            and OVERLAY_COMMENT_MARKER in str(sheet.cell(header_row, column).comment.text or "")
        )
        keys = [
            (game_time(sheet.cell(header_row, column).value), name, column)
            if game_time is not None
            else _game_order_key(sheet.cell(header_row, column).value, day, name, column)
            for column in range(2, game_end + 1)
        ]
        for row in rows:
            battle_id = extract_battle_id(str(row[0] or "")) if row else ""
            canonical = identities.get(_identity_lookup_key(battle_id)) if battle_id else None
            if canonical is None:
                continue
            for index, value in enumerate(row[1:]):
                if _as_number(value) is None:
                    continue
                personal = _personal_score(value, overlay=index in overlay_indexes)
                valid = personal in ({2, 4, 6, 8} if doubles else range(1, 9))
                events[canonical].append((keys[index], int(personal) if valid else None))

    result = {}
    for battle_id, expected in totals.items():
        ordered = sorted(events.get(battle_id, ()), key=lambda item: item[0])
        ranked = wins = championships = streak = crown_streak = best = best_crown = 0
        eighth_streak = best_eighth = 0
        for _, personal in ordered:
            if personal is None:
                streak = crown_streak = eighth_streak = 0
                continue
            ranked += 1
            won = personal >= (6 if doubles else 5)
            crowned = personal == 8
            wins += int(won)
            championships += int(crowned)
            streak = streak + 1 if won else 0
            crown_streak = crown_streak + 1 if crowned else 0
            eighth_streak = eighth_streak + 1 if personal == (2 if doubles else 1) else 0
            best, best_crown = max(best, streak), max(best_crown, crown_streak)
            best_eighth = max(best_eighth, eighth_streak)
        result[battle_id] = SeasonPerformance(
            games=expected.games,
            ranked_games=ranked,
            wins=wins,
            championships=championships,
            longest_win_streak=best,
            longest_championship_streak=best_crown,
            longest_eighth_streak=best_eighth,
            complete=ranked == len(ordered) == expected.games,
        )
    return result


def _season_daily_performance(
    workbook: Workbook, season: Season, seasons: Sequence[Season],
    totals: Mapping[str, PointTotals],
) -> dict[str, SeasonPerformance]:
    sheet_days = [
        (name, day) for name in workbook.sheetnames
        if (day := _sheet_day(name, seasons)) is not None
        and season.automatic_start <= day <= season.end
        and day >= season.start
    ]
    return _detail_sheets_performance(workbook, sheet_days, totals)


def _log_incomplete_performance(season: Season, performance: Mapping[str, SeasonPerformance]) -> None:
    missing = sum(not item.complete for item in performance.values())
    if missing:
        print(
            f"  {season.name}：{missing} 人的历史个人名次不完整；胜率、夺冠、夺冠率留空，"
            "成就仅展示已核实的连续对局。", flush=True,
        )


def _cell_matrix(sheet: Worksheet) -> list[list[Any]]:
    return [
        [sheet.cell(row, column).value for column in range(1, sheet.max_column + 1)]
        for row in range(1, sheet.max_row + 1)
    ]


def _leaderboard_header_rows(headers: Sequence[Any]) -> list[list[Any]]:
    """Keep the three achievement counts under one compact group heading."""
    if tuple(headers[-3:]) != tuple(ACHIEVEMENT_NUMBER_FORMATS):
        return [list(headers)]
    top = list(headers)
    for column, header in enumerate(top):
        match = re.fullmatch(r"(场均分)\s*([（(].*)", str(header), re.DOTALL)
        if match:
            top[column] = f"{match.group(1)}\n{match.group(2)}"
    top[-3:] = ["成就", None, None]
    return [top, [None] * (len(headers) - 3) + list(headers[-3:])]


def _desired_matrix(
    title: str, headers: Sequence[Any], rows: Sequence[Sequence[Any]],
    *, leaderboard: bool = False,
) -> list[list[Any]]:
    header_rows = _leaderboard_header_rows(headers) if leaderboard else [list(headers)]
    return [[title, *([None] * (len(headers) - 1))], *header_rows, *[list(row) for row in rows]]


def _grouped_leaderboard_headers(sheet: Worksheet) -> bool:
    return (
        sheet.max_column >= 3
        and sheet.cell(2, sheet.max_column - 2).value == "成就"
        and tuple(sheet.cell(3, column).value for column in range(sheet.max_column - 2, sheet.max_column + 1))
        == tuple(ACHIEVEMENT_NUMBER_FORMATS)
    )


def _summary_header_value(sheet: Worksheet, column: int, header_row: int = 2) -> Any:
    if header_row == 2 and _grouped_leaderboard_headers(sheet) and column >= sheet.max_column - 2:
        return sheet.cell(3, column).value
    return sheet.cell(header_row, column).value


def _matrix_equal(sheet: Worksheet | None, desired: Sequence[Sequence[Any]]) -> bool:
    if sheet is None:
        return False
    current = _cell_matrix(sheet)
    if len(current) != len(desired) or any(len(row) != len(desired[0]) for row in current):
        return False
    for left_row, right_row in zip(current, desired, strict=True):
        for left, right in zip(left_row, right_row, strict=True):
            if left in (None, "") and right in (None, ""):
                continue
            if isinstance(left, float) or isinstance(right, float):
                if left is None or right is None or abs(float(left) - float(right)) > 1e-9:
                    return False
            elif left != right:
                return False
    return True


def _matrices_equal(
    left: Sequence[Sequence[Any]], right: Sequence[Sequence[Any]]
) -> bool:
    if len(left) != len(right):
        return False
    for left_row, right_row in zip(left, right, strict=True):
        if len(left_row) != len(right_row):
            return False
        for left_value, right_value in zip(left_row, right_row, strict=True):
            if left_value in (None, "") and right_value in (None, ""):
                continue
            if left_value != right_value:
                return False
    return True


def _apply_common_style(sheet: Worksheet, columns: int, rows: int) -> None:
    sheet.freeze_panes = "A3"
    sheet.row_dimensions[1].height = 24.75
    for row in range(2, rows + 1):
        sheet.row_dimensions[row].height = 16.5
    for row in sheet.iter_rows(min_row=2, max_row=rows, min_col=1, max_col=columns):
        for cell in row:
            cell.border = TABLE_BORDER
            cell.alignment = Alignment(horizontal="center", vertical="center")
    for column in range(1, columns + 1):
        sheet.cell(1, column).border = Border()


def _summary_scale_kind(value: Any) -> str | None:
    header = normalize_identifier(str(value or ""))
    if header in {"积分", "总分", "合计"}:
        return "total"
    if header in {"积分排名", "分数排名"}:
        return "rank"
    if header in {"参与局数", "局数", "夺冠", "夺冠率", "连冠"}:
        return "games"
    if header == "局数排名":
        return "games_rank"
    if header.startswith("场均分") or header == "胜率":
        return "average"
    if header == "连胜":
        return "win_streak"
    if header == "连八":
        return "eighth_streak"
    return None


def _apply_summary_color_scales(sheet: Worksheet, header_row: int = 2) -> bool:
    """Layer real conditional color scales over the summary-column base fills."""
    if sheet.max_row <= header_row:
        return False
    changed = False
    for column in range(1, sheet.max_column + 1):
        kind = _summary_scale_kind(_summary_header_value(sheet, column, header_row))
        if kind is None:
            continue
        colours = SUMMARY_COLOR_SCALES[kind]
        letter = get_column_letter(column)
        kwargs: dict[str, Any] = {
            "start_type": "min",
            "start_color": colours[0],
            "end_type": "max",
            "end_color": colours[-1],
        }
        if len(colours) == 3:
            kwargs.update(
                mid_type="percentile",
                mid_value=50,
                mid_color=colours[1],
            )
        target = f"{letter}1:{letter}1048576"
        rule = ColorScaleRule(**kwargs)
        try:
            existing = sheet.conditional_formatting[target]
        except KeyError:
            existing = []
        # Reuse equal rules and refresh only the generated summary range.
        # Ignore priority, which openpyxl assigns when each rule is added.
        if (len(existing) == 1 and existing[0].type == "colorScale"
                and existing[0].colorScale == rule.colorScale):
            continue
        if existing:
            del sheet.conditional_formatting[target]
        sheet.conditional_formatting.add(target, rule)
        changed = True
    return changed


def _summary_header_fill(kind: str, *, deepest: bool = False) -> PatternFill:
    colours = SUMMARY_COLOR_SCALES[kind]
    # Rank scales run from darkest to lightest. Daily average headers keep
    # their legacy minimum colour; leaderboard headers use the darkest endpoint.
    colour = colours[0] if kind in {"rank", "games_rank"} or (kind == "average" and not deepest) else colours[-1]
    return PatternFill("solid", fgColor=copy.copy(colour))


def _refresh_leaderboard_summary_style(sheet: Worksheet) -> bool:
    """Refresh styles even when the leaderboard values have not changed."""
    changed = False
    grouped = _grouped_leaderboard_headers(sheet)
    header_end = 3 if grouped else 2
    data_start = header_end + 1
    for row in range(2, header_end + 1):
        height = 16.5 if grouped else 32
        if sheet.row_dimensions[row].height != height:
            sheet.row_dimensions[row].height = height
            changed = True
    freeze = f"A{data_start}"
    if sheet.freeze_panes != freeze:
        sheet.freeze_panes = freeze
        changed = True
    filter_range = f"A{header_end}:{get_column_letter(sheet.max_column)}{sheet.max_row}"
    if sheet.auto_filter.ref != filter_range:
        sheet.auto_filter.ref = filter_range
        changed = True
    header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for column in range(1, sheet.max_column + 1):
        cells = [sheet.cell(row, column) for row in range(2, header_end + 1)]
        for cell in cells:
            if isinstance(cell, MergedCell):
                continue
            if cell.alignment != header_alignment:
                cell.alignment = copy.copy(header_alignment)
                changed = True
        header = str(_summary_header_value(sheet, column) or "")
        width = LEADERBOARD_COLUMN_WIDTHS.get(header, 13 if header.startswith("场均分") else None)
        dimension = sheet.column_dimensions[get_column_letter(column)]
        if width is not None and dimension.width != width:
            dimension.width = width
            changed = True
        kind = _summary_scale_kind(header)
        if kind is not None:
            fill = _summary_header_fill(kind, deepest=True)
            for cell in cells:
                if isinstance(cell, MergedCell):
                    continue
                # The merged achievement heading has one colour; each child
                # heading retains the colour of its own numerical scale.
                header_fill = (
                    _summary_header_fill("win_streak", deepest=True)
                    if grouped and column >= sheet.max_column - 2 and cell.row == 2
                    else fill
                )
                if cell.fill != header_fill:
                    cell.fill = copy.copy(header_fill)
                    changed = True
        number_format = ACHIEVEMENT_NUMBER_FORMATS.get(header)
        for row in range(data_start, sheet.max_row + 1):
            body = sheet.cell(row, column)
            if number_format is not None and body.number_format != number_format:
                body.number_format = number_format
                changed = True
            if body.value in (None, "") and body.fill != EMPTY_DATA_FILL:
                body.fill = EMPTY_DATA_FILL
                changed = True
    return _apply_summary_color_scales(sheet) or changed


def _hide_leaderboard_total_column(sheet: Worksheet) -> bool:
    """Hide, do not remove, the total column in the whole-file publish source."""
    changed = False
    for cell in sheet[2]:
        if str(cell.value or "").strip() not in {"总分", "积分", "总积分", "合计"}:
            continue
        dimension = sheet.column_dimensions[get_column_letter(cell.column)]
        if not dimension.hidden:
            dimension.hidden = True
            changed = True
    return changed


def _replace_sheet(
    workbook: Workbook,
    name: str,
    title: str,
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    leaderboard: bool,
) -> Worksheet:
    position = workbook.sheetnames.index(name) if name in workbook.sheetnames else len(workbook.sheetnames)
    if name in workbook.sheetnames:
        del workbook[name]
    sheet = workbook.create_sheet(name, position)
    columns = len(headers)
    sheet.append([title, *([None] * (columns - 1))])
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=columns)
    header_rows = _leaderboard_header_rows(headers) if leaderboard else [list(headers)]
    header_end = 1 + len(header_rows)
    data_start = header_end + 1
    for header_row in header_rows:
        sheet.append(header_row)
    for row in rows:
        sheet.append(list(row))
    if len(header_rows) == 2:
        for column in range(1, columns - 2):
            sheet.merge_cells(start_row=2, start_column=column, end_row=3, end_column=column)
        sheet.merge_cells(start_row=2, start_column=columns - 2, end_row=2, end_column=columns)

    title_cell = sheet.cell(1, 1)
    title_cell.fill = PatternFill("solid", fgColor=TITLE_FILL)
    title_cell.font = Font(name="微软雅黑", size=18, bold=True, color=TITLE_FONT)
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    for header_row in range(2, header_end + 1):
        for cell in sheet[header_row]:
            cell.font = Font(name="微软雅黑", size=11, bold=True)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for row in range(data_start, sheet.max_row + 1):
        sheet.cell(row, 2 if leaderboard else 1).font = Font(name="微软雅黑", size=10, bold=True)

    _apply_common_style(sheet, columns, max(header_end, sheet.max_row))
    if leaderboard:
        fills = [TITLE_FILL, USER_FILL, TOTAL_FILL, RANK_FILL, GAMES_FILL, GAMES_FILL, AVERAGE_FILL]
        widths = [8, 20, 12, 12, 12, 12, 18]
        for header in headers[7:]:
            fills.append(
                GAMES_FILL if header in {"夺冠", "夺冠率", "连冠"}
                else "FCE4D6" if header == "连八" else "E2EFDA"
            )
            widths.append(8 if header in ACHIEVEMENT_NUMBER_FORMATS else 12)
        for column, (fill, width) in enumerate(zip(fills, widths, strict=True), start=1):
            sheet.column_dimensions[get_column_letter(column)].width = width
            for row in range(2, sheet.max_row + 1):
                sheet.cell(row, column).fill = PatternFill("solid", fgColor=fill)
        for row in range(data_start, sheet.max_row + 1):
            sheet.cell(row, 7).number_format = "0.00"
            for column in range(8, columns + 1):
                if headers[column - 1] in {"胜率", "夺冠率"}:
                    sheet.cell(row, column).number_format = "0.0%"
                elif headers[column - 1] == "夺冠":
                    sheet.cell(row, column).number_format = "0"
    else:
        sheet.column_dimensions["A"].width = 20
        summary_start = max(2, columns - 2)
        for column in range(2, summary_start):
            sheet.column_dimensions[get_column_letter(column)].width = 20
        summary_fills = {summary_start: TOTAL_FILL, summary_start + 1: GAMES_FILL, summary_start + 2: AVERAGE_FILL}
        for row in range(2, sheet.max_row + 1):
            sheet.cell(row, 1).fill = PatternFill("solid", fgColor=USER_FILL)
        for column, fill in summary_fills.items():
            sheet.column_dimensions[get_column_letter(column)].width = 12 if column < columns else 14
            for row in range(2, sheet.max_row + 1):
                sheet.cell(row, column).fill = PatternFill("solid", fgColor=fill)
        for row in range(3, sheet.max_row + 1):
            sheet.cell(row, columns).number_format = "0.00"
    sheet.auto_filter.ref = f"A{header_end}:{get_column_letter(columns)}{sheet.max_row}"
    if leaderboard:
        _refresh_leaderboard_summary_style(sheet)
        _hide_leaderboard_total_column(sheet)
    sheet.sheet_view.showGridLines = False
    for column in range(1, columns + 1):
        sheet.cell(1, column).border = Border()
    return sheet


def _apply_daily_car_header_layout(sheet: Worksheet) -> bool:
    """Keep rotated car labels compact, anchoring the time suffix at the top."""
    cells = [cell for cell in sheet[2] if "-车" in str(cell.value or "")]
    if not cells:
        return False
    changed = sheet.row_dimensions[2].height != 40
    sheet.row_dimensions[2].height = 40
    alignment = Alignment(
        horizontal="center", vertical="top", textRotation=90, wrap_text=False
    )
    for cell in cells:
        if cell.alignment != alignment:
            cell.alignment = copy.copy(alignment)
            changed = True
    return changed


def _replace_daily_sheet(
    workbook: Workbook,
    name: str,
    headers: Sequence[Any],
    rows: Sequence[Sequence[Any]],
    seasons: Sequence[Season],
    overlay_game_indexes: set[int] | None = None,
    *,
    product_name: str = "积分表",
    title_override: str | None = None,
) -> Worksheet:
    position = workbook.sheetnames.index(name) if name in workbook.sheetnames else len(workbook.sheetnames)
    if name in workbook.sheetnames:
        del workbook[name]
    sheet = workbook.create_sheet(name, position)
    day = _sheet_day(name, seasons)
    season = next(
        (item for item in seasons if day is not None and item.start <= day <= item.end),
        seasons[-1],
    )
    title = title_override or (
        f"【炉石萌友小酒馆】{product_name}{season.name}（{day.month}月{day.day}日）"
        if day is not None
        else f"【炉石萌友小酒馆】{product_name}{season.name}"
    )
    columns = len(headers)
    sheet.append([title, *([None] * (columns - 1))])
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=columns)
    sheet.append(list(headers))
    for row in rows:
        sheet.append(list(row))

    game_end = max(1, columns - 5)
    title_cell = sheet.cell(1, 1)
    title_cell.fill = PatternFill("solid", fgColor=TITLE_FILL)
    title_cell.font = Font(name="微软雅黑", size=18, bold=True, color=TITLE_FONT)
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[1].height = 24.75
    sheet.row_dimensions[2].height = 18

    sheet.cell(2, 1).fill = PatternFill("solid", fgColor=USER_FILL)
    for column in range(2, game_end + 1):
        sheet.cell(2, column).fill = SCORE_HEADER_FILLS[(column - 2) % 2]
    summary_fills = [TOTAL_FILL, RANK_FILL, GAMES_FILL, GAMES_FILL, "FCFCFF"]
    for offset, fill in enumerate(summary_fills, start=1):
        column = game_end + offset
        kind = _summary_scale_kind(sheet.cell(2, column).value)
        sheet.cell(2, column).fill = (
            _summary_header_fill(kind)
            if kind is not None
            else PatternFill("solid", fgColor=fill)
        )
    for cell in sheet[2]:
        cell.font = Font(name="微软雅黑", size=10, bold=True, color="203040")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = TABLE_BORDER
    _apply_daily_car_header_layout(sheet)
    for index in overlay_game_indexes or set():
        if 0 <= index < max(0, game_end - 1):
            sheet.cell(2, index + 2).comment = Comment(
                OVERLAY_COMMENT_TEXT,
                "wechat-points",
            )

    user_fills = (
        PatternFill("solid", fgColor="FCE9DF"),
        PatternFill("solid", fgColor="F8D8C7"),
    )
    summary_body_fills = [TOTAL_FILL, RANK_FILL, GAMES_FILL, GAMES_FILL, "FCFCFF"]
    for row in range(3, sheet.max_row + 1):
        sheet.row_dimensions[row].height = 16.5
        user_cell = sheet.cell(row, 1)
        user_cell.fill = user_fills[(row - 3) % 2]
        user_cell.font = Font(name="微软雅黑", size=10, bold=True, color="3F302A")
        user_cell.alignment = Alignment(horizontal="left", vertical="center")
        user_cell.border = TABLE_BORDER
        for column in range(2, game_end + 1):
            cell = sheet.cell(row, column)
            palette = ((row - 3) % 2) * 2 + ((column - 2) % 2)
            cell.fill = SCORE_FILLS[palette]
            cell.font = Font(name="微软雅黑", size=9, color="2F4554")
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = TABLE_BORDER
            cell.number_format = "0"
        for offset, fill in enumerate(summary_body_fills, start=1):
            cell = sheet.cell(row, game_end + offset)
            cell.fill = PatternFill("solid", fgColor=fill)
            cell.font = Font(name="微软雅黑", size=10, bold=offset in {1, 2})
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = TABLE_BORDER
        sheet.cell(row, columns).number_format = "0.00"

    for column in range(1, columns + 1):
        sheet.cell(1, column).border = Border()

    sheet.column_dimensions["A"].width = 20
    for column in range(2, game_end + 1):
        # openpyxl/Excel column widths are measured in the width of the
        # workbook's default "0" glyph, i.e. character units rather than px.
        game_index = column - 2
        sheet.column_dimensions[get_column_letter(column)].width = (
            5 if game_index in (overlay_game_indexes or set()) else 2
        )
    for column in range(game_end + 1, columns + 1):
        sheet.column_dimensions[get_column_letter(column)].width = 12 if column < columns else 14
    sheet.freeze_panes = "B3"
    sheet.auto_filter.ref = f"A2:{get_column_letter(columns)}{sheet.max_row}"
    _apply_summary_color_scales(sheet)
    sheet.sheet_view.showGridLines = False
    return sheet


def _remove_history_pending_sheet(workbook: Workbook) -> bool:
    """Keep the historical ID audit in its local CSV, not the published file."""
    name = "历史ID待确认"
    if name not in workbook.sheetnames:
        return False
    del workbook[name]
    return True


def _remove_empty_default_sheet(workbook: Workbook) -> None:
    for name in list(workbook.sheetnames):
        sheet = workbook[name]
        if len(workbook.sheetnames) > 1 and name in {"Sheet", "Sheet1", "工作表1"}:
            if sheet.max_row == 1 and sheet.max_column == 1 and sheet["A1"].value is None:
                del workbook[name]


def _reorder_generated_sheets(
    workbook: Workbook,
    seasons: Sequence[Season],
    legacy_groups: Mapping[str, Sequence[str]],
) -> None:
    generated_order: list[str] = []
    for season in reversed(seasons):
        ranking_name = f"{season.name}排行榜"
        if ranking_name in workbook.sheetnames:
            generated_order.append(ranking_name)
        season_days = sorted(
            (
                (day, name)
                for name in workbook.sheetnames
                if (day := _sheet_day(name, seasons)) is not None
                and season.start <= day <= season.end
            ),
            reverse=True,
        )
        generated_order.extend(name for _, name in season_days)
        generated_order.extend(
            name
            for name in legacy_groups.get(season.name, ())
            if name in workbook.sheetnames and name not in generated_order
        )
    generated = set(generated_order)
    other = [name for name in workbook.sheetnames if name not in generated]
    workbook._sheets = [workbook[name] for name in [*generated_order, *other]]


def _verify_workbook(path: Path, expected_sheets: Iterable[str]) -> None:
    checked = load_workbook(path, read_only=True, data_only=False)
    try:
        if "历史ID待确认" in checked.sheetnames:
            raise RuntimeError("工作簿校验失败，发布文件不得包含“历史ID待确认”工作表")
        for name in expected_sheets:
            if name not in checked.sheetnames:
                raise RuntimeError(f"工作簿校验失败，缺少工作表：{name}")
            if checked[name]["A1"].value in (None, ""):
                raise RuntimeError(f"工作簿校验失败，{name}!A1 为空")
            for row in checked[name].iter_rows():
                for cell in row:
                    value = cell.value
                    if cell.data_type == "e" or value in {
                        "#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A",
                        "#NUM!", "#NULL!", "#SPILL!", "#CALC!",
                    }:
                        raise RuntimeError(
                            f"工作簿校验失败，{name}!{cell.coordinate} 包含公式错误 {value}"
                        )
    finally:
        checked.close()


class KdocsError(RuntimeError):
    pass


KDOCS_TRANSIENT_ERROR_RE = re.compile(
    r"context deadline exceeded|timed? out|timeout|connection reset|connection refused|"
    r"temporarily unavailable|service unavailable|bad gateway|gateway timeout|"
    r"\bHTTP\s*(?:502|503|504)\b",
    re.I,
)
KDOCS_REPLACE_RETRY_DELAYS = (2.0, 5.0)


def _is_transient_kdocs_error(error: BaseException) -> bool:
    """Return whether a failed KDocs request is safe to retry after verification."""
    return isinstance(error, KdocsError) and bool(
        KDOCS_TRANSIENT_ERROR_RE.search(str(error))
    )


class KdocsClient:
    def __init__(self, executable: Path | None = None):
        self.executable = executable or self.find_executable()

    @staticmethod
    def find_executable() -> Path:
        candidates = []
        if os.environ.get("KDOCS_CLI"):
            candidates.append(Path(os.environ["KDOCS_CLI"]))
        on_path = shutil.which("kdocs-cli") or shutil.which("kdocs-cli.exe")
        if on_path:
            candidates.append(Path(on_path))
        if os.environ.get("LOCALAPPDATA"):
            candidates.append(Path(os.environ["LOCALAPPDATA"]) / "kdocs-cli" / "kdocs-cli.exe")
        candidates.append(Path.home() / "AppData" / "Local" / "kdocs-cli" / "kdocs-cli.exe")
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        raise KdocsError(
            "未找到 kdocs-cli。Linux 请运行 bash tools/linux/setup.sh 和 bash tools/linux/kdocs_login.sh；"
            "Windows 请运行 .\\lib\\kdocs\\scripts\\setup.ps1，然后运行 kdocs-cli auth login。"
        )

    def call(self, service: str, action: str, payload: Mapping[str, Any]) -> Any:
        descriptor = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", delete=False
        )
        try:
            with descriptor:
                json.dump(payload, descriptor, ensure_ascii=False, separators=(",", ":"))
            completed = subprocess.run(
                [str(self.executable), service, action, "--file", descriptor.name, "--compact"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=180,
            )
        except subprocess.TimeoutExpired as error:
            raise KdocsError(f"金山文档调用超时（{service}.{action}）；请核对云端实际结果，勿盲目重试上传") from error
        finally:
            Path(descriptor.name).unlink(missing_ok=True)
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            if any(word in detail for word in ("登录", "unauthorized", "401")):
                detail += f"\n请执行：{self.executable} auth login"
            raise KdocsError(f"金山文档调用失败（{service}.{action}）：{detail}")
        try:
            response = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise KdocsError(f"金山文档返回了无法解析的结果：{completed.stdout[:300]}") from error
        current = response
        for _ in range(3):
            if not isinstance(current, dict):
                break
            code = current.get("code", 0)
            if code not in (0, "0", None):
                raise KdocsError(str(current.get("message") or current.get("msg") or current))
            if "data" not in current:
                break
            current = current["data"]
        return current

    def file_info(self, url: str) -> Mapping[str, Any]:
        result = self.call("drive", "get-file-info", {"url": url})
        if not isinstance(result, dict):
            raise KdocsError("无法读取在线文档信息")
        if not str(result.get("name") or "").casefold().endswith(".xlsx"):
            raise KdocsError("目标在线文档必须是 .xlsx，原生 .ksheet 不能整文件覆盖")
        return result

    def replace(self, info: Mapping[str, Any], source: Path) -> str:
        payload = source.read_bytes()
        digest = hashlib.sha1(payload).hexdigest()
        request = {
            "file_id": str(info["id"]),
            "content_base64": base64.b64encode(payload).decode("ascii"),
        }
        link_url = str(info.get("link_url") or "")
        for attempt in range(len(KDOCS_REPLACE_RETRY_DELAYS) + 1):
            try:
                self.call("drive", "upload-replace-file", request)
                break
            except KdocsError as error:
                if not _is_transient_kdocs_error(error):
                    raise
                # The gateway can time out after accepting the upload.  Read
                # the remote hash before retrying so a completed request is
                # never sent again just because its response was lost.
                if link_url:
                    try:
                        observed = self.file_info(link_url)
                    except KdocsError as verify_error:
                        if not _is_transient_kdocs_error(verify_error):
                            raise
                    else:
                        remote_digest = _cloud_digest(
                            (observed.get("hash") or {}).get("sum")
                        )
                        if remote_digest and remote_digest == digest:
                            return digest
                # Even the last upload attempt can have succeeded upstream
                # before its response timed out. Verify it before exhaustion.
                if attempt >= len(KDOCS_REPLACE_RETRY_DELAYS):
                    raise
                time_module.sleep(KDOCS_REPLACE_RETRY_DELAYS[attempt])
        verified = self.file_info(str(info.get("link_url") or ""))
        cloud_digest = str((verified.get("hash") or {}).get("sum") or "")
        if cloud_digest and cloud_digest.casefold() != digest.casefold():
            raise KdocsError("上传后的云端文件哈希与本地文件不一致")
        return digest

    def upload_new(self, source: Path, *, name: str | None = None) -> Mapping[str, Any]:
        """Upload a local workbook as a new cloud document and verify it."""
        payload = source.read_bytes()
        result = self.call(
            "drive",
            "upload-new-file",
            {
                "name": name or source.name,
                "content_base64": base64.b64encode(payload).decode("ascii"),
            },
        )
        if not isinstance(result, dict):
            raise KdocsError("新建在线文档没有返回文件信息")
        link_url = str(result.get("link_url") or "").strip()
        if not link_url:
            raise KdocsError("新建在线文档没有返回可访问链接")
        verified = self.file_info(link_url)
        if int(verified.get("size") or 0) not in (0, len(payload)):
            raise KdocsError("新建在线文档后的文件大小与本地文件不一致")
        cloud_digest = _cloud_digest((verified.get("hash") or {}).get("sum"))
        if cloud_digest and cloud_digest != hashlib.sha1(payload).hexdigest():
            raise KdocsError("新建在线文档后的文件哈希与本地文件不一致")
        return verified


def _cloud_cell_value(cell: Mapping[str, Any]) -> Any:
    """Return a typed value from sheet.get_range_data without trusting display text."""
    typed = cell.get("understandableType")
    if isinstance(typed, Mapping):
        kind = str(typed.get("type") or "").casefold()
        value = typed.get("value")
        if kind in {"double", "number", "integer"} and isinstance(value, (int, float)):
            number = float(value)
            return int(number) if number.is_integer() else number
        if kind in {"bool", "boolean"} and isinstance(value, bool):
            return value
        if kind == "string":
            return str(value or "")
    value = cell.get("originalCellValue")
    return value if isinstance(value, (str, int, float, bool)) else None


def _cloud_daily_matrices(
    client: KdocsClient,
    url: str,
    seasons: Sequence[Season],
    *,
    exclude_day: date,
) -> dict[str, list[list[Any]]]:
    """Read authoritative non-target automatic daily sheets from the cloud workbook.

    The publisher can run on the Windows collector or the Linux collector. Their
    local output files are caches, not a shared database, so the cloud document is
    the common baseline for days that have already been published.
    """
    response = client.call("sheet", "get-sheets-info", {"url": url})
    detail = response.get("detail") if isinstance(response, Mapping) else None
    sheets = detail.get("sheetsInfo") if isinstance(detail, Mapping) else None
    if not isinstance(sheets, list):
        raise KdocsError("无法读取在线文档工作表列表")

    result: dict[str, list[list[Any]]] = {}
    for item in sheets:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("sheetName") or "").strip()
        day = _sheet_day(name, seasons)
        season = next(
            (candidate for candidate in seasons if day is not None and candidate.start <= day <= candidate.end),
            None,
        )
        if (
            day is None
            or day == exclude_day
            or season is None
            or season.archived
            or day < season.automatic_start
        ):
            continue
        try:
            row_to = int(item["rowTo"])
            col_to = int(item["colTo"])
            worksheet_id = int(item["sheetId"])
        except (KeyError, TypeError, ValueError) as error:
            raise KdocsError(f"在线文档工作表元数据无效：{name}") from error
        if row_to < 0 or col_to < 0 or (row_to + 1) * (col_to + 1) > 250_000:
            raise KdocsError(f"在线文档工作表范围异常：{name}")
        payload = client.call(
            "sheet",
            "get-range-data",
            {
                "url": url,
                "worksheet_id": worksheet_id,
                "range": {"rowFrom": 0, "rowTo": row_to, "colFrom": 0, "colTo": col_to},
            },
        )
        payload_detail = payload.get("detail") if isinstance(payload, Mapping) else None
        cells = payload_detail.get("rangeData") if isinstance(payload_detail, Mapping) else None
        if not isinstance(cells, list):
            raise KdocsError(f"无法读取在线文档工作表内容：{name}")
        matrix: list[list[Any]] = [
            [None for _ in range(col_to + 1)] for _ in range(row_to + 1)
        ]
        for cell in cells:
            if not isinstance(cell, Mapping):
                continue
            try:
                row = int(cell.get("originRow", cell.get("rowFrom")))
                column = int(cell.get("originCol", cell.get("colFrom")))
            except (TypeError, ValueError):
                continue
            if 0 <= row <= row_to and 0 <= column <= col_to:
                matrix[row][column] = _cloud_cell_value(cell)
        result[name] = matrix
    return result


def _sync_points_daily_from_cloud(
    workbook: Workbook,
    matrices: Mapping[str, Sequence[Sequence[Any]]],
    seasons: Sequence[Season],
) -> tuple[bool, list[str]]:
    """Rebuild cloud daily matrices locally using the current canonical style."""
    changed = False
    imported: list[str] = []
    for name, matrix in sorted(
        matrices.items(), key=lambda item: (_sheet_day(item[0], seasons) or date.min, item[0])
    ):
        day = _sheet_day(name, seasons)
        season = next(
            (candidate for candidate in seasons if day is not None and candidate.start <= day <= candidate.end),
            None,
        )
        if day is None or season is None:
            continue
        temporary = Workbook()
        sheet = temporary.active
        for row in matrix:
            sheet.append(list(row))
        try:
            headers, rows, overlay_indexes = _daily_values_from_sheet(sheet)
        finally:
            temporary.close()
        title = f"【炉石萌友小酒馆】积分表{season.name}（{day.month}月{day.day}日）"
        desired = _desired_matrix(title, headers, rows)
        existing = workbook[name] if name in workbook.sheetnames else None
        if not _matrix_equal(existing, desired):
            _replace_daily_sheet(workbook, name, headers, rows, seasons, overlay_indexes)
            changed = True
            imported.append(name)
    return changed, imported


def _load_online_config(path: Path) -> tuple[str, Path]:
    if not path.is_file():
        raise ValueError(f"在线积分表配置不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    url = str(payload.get("url") or "").strip()
    output = Path(str(payload.get("output") or "").strip())
    if not url or not output:
        raise ValueError("在线积分表配置必须包含 url 和 output")
    if not output.is_absolute():
        output = ROOT / output
    return url, output


def _load_captain_config(path: Path) -> tuple[str, Path]:
    """Share captain targets between the startup summary and actual publisher."""
    if not path.is_file():
        raise ValueError(f"在线积分表配置不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    url = str(payload.get("captain_url") or "").strip()
    output = Path(str(
        payload.get("captain_output")
        or "outputs/online/炉石萌友小酒馆队长开车统计-发布源.xlsx"
    ).strip())
    if not output.is_absolute():
        output = path.resolve().parents[1] / output
    return url, output.resolve()


def _select_rooms(
    rows: Sequence[RoomRow],
    requested: Sequence[str],
    *,
    mode: str | None = None,
) -> tuple[RoomRow, ...]:
    eligible = tuple(row for row in rows if mode is None or row.mode == mode)
    if not requested:
        return eligible
    selected: list[RoomRow] = []
    for value in requested:
        key = normalize_identifier(value.removesuffix("群"))
        matches = [
            row for row in eligible
            if key in {normalize_identifier(row.short_name), normalize_identifier(row.room_username)}
        ]
        if len(matches) != 1:
            raise ValueError(f"无法唯一识别群：{value}")
        if matches[0] not in selected:
            selected.append(matches[0])
    return tuple(selected)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="生成并推送金山文档积分表")
    root.add_argument("--date", help="要更新的日期，默认昨天（Asia/Shanghai）")
    root.add_argument("--room", action="append", default=[], help="群简称；可重复，默认全部群")
    root.add_argument("--trust", action="store_true", help="采用中高可信度匹配")
    root.add_argument("--local-only", action="store_true", help="只生成本地文件，不上传")
    root.add_argument("--force", action="store_true", help="即使内容相同也重新上传")
    root.add_argument("--database", type=Path, default=DEFAULT_DB)
    root.add_argument("--rooms", type=Path, default=DEFAULT_ROOMS)
    root.add_argument("--aliases", type=Path, default=DEFAULT_ALIASES)
    root.add_argument("--seasons", type=Path, default=DEFAULT_SEASONS)
    root.add_argument("--game-adjustments", type=Path, default=DEFAULT_GAME_ADJUSTMENTS)
    root.add_argument("--history-confirmations", type=Path, default=DEFAULT_HISTORY_CONFIRMATIONS)
    root.add_argument("--historical-baseline", type=Path, default=DEFAULT_HISTORICAL_BASELINE)
    root.add_argument("--legacy-workbook", type=Path, default=DEFAULT_LEGACY_WORKBOOK)
    root.add_argument("--online-config", type=Path, default=DEFAULT_ONLINE_CONFIG)
    root.add_argument("--url", help="临时覆盖配置中的金山文档链接")
    root.add_argument("--output", type=Path, help="本地输出路径")
    root.add_argument("--json", action="store_true", help="额外打印机器可读的 JSON 结果")
    root.add_argument("--with-captain-summary", action="store_true", help=argparse.SUPPRESS)
    root.add_argument("--require-cloud-baseline", action="store_true", help=argparse.SUPPRESS)
    root.add_argument("--local-authoritative", action="store_true", help=argparse.SUPPRESS)
    return root


def run(
    args: argparse.Namespace,
    *,
    day_result_callback: Callable[[date, Sequence[Mapping[str, Any]]], None] | None = None,
    leaderboard_result_callback: Callable[[Season, Mapping[str, PointTotals]], None] | None = None,
    performance_result_callback: Callable[[Season, Mapping[str, SeasonPerformance]], None] | None = None,
) -> dict[str, Any]:
    today = datetime.now(TIMEZONE).date()
    target_day = _parse_date(args.date, "--date") if args.date else today - timedelta(days=1)
    seasons = load_seasons(args.seasons)
    publication_seasons = _seasons_started_through(seasons, max(today, target_day))
    game_adjustments = load_game_adjustments(args.game_adjustments, seasons)
    active_season = next((season for season in seasons if season.start <= target_day <= season.end), None)
    if active_season is None:
        raise ValueError(f"{target_day} 不在 config/赛季时间表.csv 的任何赛季中")
    configured_url, configured_output = _load_online_config(args.online_config)
    url = args.url or configured_url
    output_path = (args.output or configured_output).resolve()
    room_rows = _select_rooms(load_room_table(args.rooms), args.room, mode="single")
    if not room_rows:
        raise ValueError("群组简称表中没有可统计的群")

    print("Online points publisher", flush=True)
    print(f"  日期：{target_day}（{active_season.name}）", flush=True)
    print(f"  群聊：{'、'.join(room.label for room in room_rows)}", flush=True)
    print(f"  模式：{'Trust' if args.trust else 'Strict'}", flush=True)
    print("  排序：局数排名（同局数按总分、战网ID排序）", flush=True)
    for season in seasons:
        adjustments = game_adjustments.get(season.name, {})
        if adjustments:
            detail = "已封档，奖惩不应用" if season.archived else "仅调整排行榜局数，不影响场均分"
            print(f"  奖惩：{season.name} / {len(adjustments)} 个ID / {detail}", flush=True)
    print(f"  积分本地：{output_path}", flush=True)
    print(f"  积分云端：{url if not args.local_only else '跳过（LocalOnly）'}", flush=True)
    if args.with_captain_summary:
        captain_url, captain_output = _load_captain_config(args.online_config)
        captain_cloud = captain_url or "首次上传时新建文档"
        print(f"  车夫本地：{captain_output}", flush=True)
        print(f"  车夫云端：{captain_cloud if not args.local_only else '跳过（LocalOnly）'}", flush=True)
        print("  车夫统计：全部车次（含待确认车）", flush=True)

    reconcile_start, reconcile_end = _day_bounds(target_day)
    for room in room_rows:
        reconcile_result = request_recall_reconcile(
            args.database,
            room.room_username,
            reconcile_start,
            reconcile_end,
        )
        print(reconcile_log_line(room.label, reconcile_result), flush=True)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if args.local_authoritative and not output_path.is_file():
        raise RuntimeError("本地权威模式要求目标工作簿已由实时快照初始化")
    online_info: Mapping[str, Any] | None = None
    client: KdocsClient | None = None
    persistent_state_path = _legacy_state_path(output_path)
    persistent_state = _read_legacy_state(persistent_state_path)
    workbook, source_changed, legacy_sha1, legacy_groups = _prepare_persistent_workbook(
        output_path,
        args.legacy_workbook,
        seasons,
        state=persistent_state,
    )
    cloud_matrices: dict[str, list[list[Any]]] = {}
    if args.local_only:
        print("[1/5] 同步在线已发布日期并使用本地工作簿（LocalOnly）...", flush=True)
        if args.local_authoritative:
            # Realtime keeps a verified persistent workbook. During a cloud
            # quota cooldown, LocalOnly must be genuinely offline: even one
            # harmless file-info request would keep hammering the exhausted
            # daily bucket and delay recovery.
            print("  实时模式：沿用本地完整快照，不调用金山接口。", flush=True)
        else:
            try:
                client = KdocsClient()
                baseline_info = client.file_info(url)
                baseline_digest = _cloud_digest((baseline_info.get("hash") or {}).get("sum"))
                if _cloud_baseline_is_current(
                    output_path, url, baseline_digest, state=persistent_state,
                ):
                    print("  在线基准未变化，复用本地完整工作簿。", flush=True)
                else:
                    cloud_matrices = _cloud_daily_matrices(
                        client, url, seasons, exclude_day=target_day
                    )
            except KdocsError:
                if args.require_cloud_baseline:
                    workbook.close()
                    raise
                client = None
                print(
                    "  警告：无法读取在线基准；本次不会上传，较新日期可能只存在于在线文档。",
                    flush=True,
                )
    else:
        print("[1/5] 校验在线目标和替换权限...", flush=True)
        client = KdocsClient()
        online_info = client.file_info(url)
        if args.local_authoritative:
            print("  实时模式：沿用本地完整快照，跳过逐日读取云端工作表。", flush=True)
        elif _cloud_baseline_is_current(
            output_path,
            url,
            _cloud_digest((online_info.get("hash") or {}).get("sum")),
            state=persistent_state,
        ):
            print("  在线基准未变化，复用本地完整工作簿。", flush=True)
        else:
            cloud_matrices = _cloud_daily_matrices(
                client, url, seasons, exclude_day=target_day
            )

    cloud_changed, imported_cloud_sheets = _sync_points_daily_from_cloud(
        workbook, cloud_matrices, seasons
    )
    if imported_cloud_sheets:
        print(
            "  已从在线文档同步其他日期：" + "、".join(imported_cloud_sheets),
            flush=True,
        )

    print("[2/5] 读取已固化历史基线...", flush=True)
    aliases = load_aliases(args.aliases)
    fixed_baseline = load_historical_baseline(args.historical_baseline)
    unfixed_seasons = {
        season.name
        for season in publication_seasons
        if not season.archived and season.name not in fixed_baseline
    }
    legacy = load_legacy_scores(args.legacy_workbook, seasons) if unfixed_seasons else {}
    open_legacy = {
        season.name: legacy.get(season.name, {})
        for season in seasons
        if season.name in unfixed_seasons
    }
    connection = connect(args.database)
    try:
        if open_legacy:
            member_indexes = [
                MemberIndex.from_database(connection, room.room_username, aliases)
                for room in room_rows
            ]
            resolutions, audit = resolve_historical_ids(
                open_legacy, member_indexes, aliases, args.history_confirmations
            )
            write_confirmation_table(args.history_confirmations, audit)
            calculated_legacy = aggregate_legacy(open_legacy, resolutions)
        else:
            audit = []
            calculated_legacy = {}
        legacy_totals = {
            season_name: dict(rows) for season_name, rows in fixed_baseline.items()
        }
        for season_name, rows in calculated_legacy.items():
            legacy_totals[season_name] = _merge_totals(
                legacy_totals.get(season_name, {}), rows
            )
        unresolved = [item for item in audit if not item.resolved]
        if unresolved:
            print(
                f"  历史ID待确认：{len(unresolved)} 项，仅保留在本地 {args.history_confirmations}",
                flush=True,
            )

        print("[3/5] 生成每日表和赛季排行榜...", flush=True)
        changed = source_changed or cloud_changed
        expected_sheets: list[str] = []
        day_name = _daily_sheet_name(active_season, target_day)
        manual_daily_names = {
            name
            for names in legacy_groups.values()
            for name in names
            if _sheet_day(name, seasons) is not None
        }
        if (
            target_day < active_season.automatic_start
            and day_name in manual_daily_names
            and day_name in workbook.sheetnames
        ):
            # The manually completed migration sheet is authoritative for its
            # data only. Normalize it to the established title/header/summary
            # layout instead of inheriting the temporary sheet's visual style.
            day_headers, day_values, overlay_game_indexes = _daily_values_from_sheet(
                workbook[day_name]
            )
            if overlay_game_indexes:
                overlay_results = _analyze_rooms(
                    connection,
                    room_rows,
                    target_day,
                    target_day,
                    aliases,
                    args.trust,
                    "叠加日个人分",
                    aliases_path=args.aliases,
                )
                day_headers, day_values, overlay_game_indexes = _daily_values_from_sheet(
                    workbook[day_name],
                    _overlay_records(overlay_results),
                )
            day_title = (
                f"【炉石萌友小酒馆】积分表{active_season.name}"
                f"（{target_day.month}月{target_day.day}日）"
            )
            desired = _desired_matrix(day_title, day_headers, day_values)
            if source_changed or not _matrix_equal(workbook[day_name], desired):
                _replace_daily_sheet(
                    workbook,
                    day_name,
                    day_headers,
                    day_values,
                    seasons,
                    overlay_game_indexes,
                )
                changed = True
            print(
                f"  每日积分：{day_name} 是历史迁移日，采用源工作簿中的完整手工数据；"
                "最终积分未从消息库重算，叠加日个人分由原消息补充",
                flush=True,
            )
        else:
            # The leaderboard is rebuilt from the daily sheets already present in
            # the persistent workbook.  If one scheduled run was missed, updating
            # only the target day would silently leave the whole season short.
            # Rebuild the requested day and backfill only missing automatic days;
            # existing historical daily sheets stay untouched.
            refresh_days: list[date] = []
            day = max(active_season.start, active_season.automatic_start)
            while day <= target_day:
                name = _daily_sheet_name(active_season, day)
                if day == target_day or name not in workbook.sheetnames:
                    refresh_days.append(day)
                day += timedelta(days=1)
            missing_days = [day for day in refresh_days if day != target_day]
            if missing_days:
                labels = "、".join(f"{day.month}.{day.day}" for day in missing_days)
                print(f"  补齐缺失每日表：{labels}", flush=True)

            for refresh_day in refresh_days:
                refresh_name = _daily_sheet_name(active_season, refresh_day)
                day_results = _analyze_rooms(
                    connection,
                    room_rows,
                    refresh_day,
                    refresh_day,
                    aliases,
                    args.trust,
                    "每日积分",
                    aliases_path=args.aliases,
                )
                if day_result_callback is not None:
                    day_result_callback(refresh_day, day_results)
                day_ranks, day_points = combine_results(day_results)
                day_headers, day_values, overlay_game_indexes = daily_rows(
                    day_points,
                    rank_table=day_ranks,
                    ordinary_game_columns=_combined_ordinary_game_columns(day_results),
                    multiplier_game_points=_combined_multiplier_game_points(day_results),
                )
                day_title = (
                    f"【炉石萌友小酒馆】积分表{active_season.name}"
                    f"（{refresh_day.month}月{refresh_day.day}日）"
                )
                desired = _desired_matrix(day_title, day_headers, day_values)
                existing = (
                    workbook[refresh_name]
                    if refresh_name in workbook.sheetnames
                    else None
                )
                if not _matrix_equal(existing, desired):
                    _replace_daily_sheet(
                        workbook,
                        refresh_name,
                        day_headers,
                        day_values,
                        seasons,
                        overlay_game_indexes,
                    )
                    changed = True
                expected_sheets.append(refresh_name)
        if day_name not in expected_sheets:
            expected_sheets.append(day_name)

        publication_names = {season.name for season in publication_seasons}
        for season in seasons:
            if season.name in publication_names:
                continue
            future_ranking = f"{season.name}排行榜"
            if future_ranking in workbook.sheetnames:
                del workbook[future_ranking]
                changed = True

        for season in publication_seasons:
            name = f"{season.name}排行榜"
            if season.archived:
                if name not in workbook.sheetnames:
                    raise ValueError(
                        f"{season.name} 已封档，但历史积分表中不存在 {name}"
                    )
                changed = _hide_leaderboard_total_column(workbook[name]) or changed
                expected_sheets.append(name)
                continue
            automatic = _season_daily_totals(workbook, season, seasons)
            totals = _merge_totals(legacy_totals.get(season.name, {}), automatic)
            performance = _season_daily_performance(workbook, season, seasons, totals)
            _log_incomplete_performance(season, performance)
            if performance_result_callback is not None:
                performance_result_callback(season, performance)
            totals = apply_game_adjustments(totals, game_adjustments.get(season.name, {}))
            if leaderboard_result_callback is not None:
                leaderboard_result_callback(season, totals)
            rows = leaderboard_rows(totals, performance)
            status = "最终" if season.final else "正在进行"
            title = f"【炉石萌友小酒馆】积分榜{season.name}（{status}）"
            headers = LEADERBOARD_HEADERS
            desired = _desired_matrix(title, headers, rows, leaderboard=True)
            existing = workbook[name] if name in workbook.sheetnames else None
            if not _matrix_equal(existing, desired):
                _replace_sheet(workbook, name, title, headers, rows, leaderboard=True)
                changed = True
            changed = _refresh_leaderboard_summary_style(workbook[name]) or changed
            changed = _hide_leaderboard_total_column(workbook[name]) or changed
            expected_sheets.append(name)

        changed = _remove_history_pending_sheet(workbook) or changed
    finally:
        connection.close()

    # A style-only change must also update cached automatic daily sheets when
    # their values are unchanged. Do not rebuild days or touch archived data.
    for sheet in workbook.worksheets:
        day = _sheet_day(sheet.title, seasons)
        if day is not None and any(
            not season.archived
            and season.automatic_start <= day <= season.end
            for season in seasons
        ):
            changed = _apply_daily_car_header_layout(sheet) or changed

    _remove_empty_default_sheet(workbook)
    order_before = list(workbook.sheetnames)
    _reorder_generated_sheets(workbook, seasons, legacy_groups)
    changed = changed or order_before != workbook.sheetnames
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True

    print("[4/5] 保存并校验本地工作簿...", flush=True)
    published_sheets = list(workbook.sheetnames)
    if changed or not output_path.is_file():
        temporary = output_path.with_name(f".{output_path.name}.tmp.xlsx")
        try:
            workbook.save(temporary)
            workbook.close()
            _verify_workbook(temporary, expected_sheets)
            _replace_when_output_is_available(temporary, output_path)
        finally:
            temporary.unlink(missing_ok=True)
    else:
        workbook.close()
        _verify_workbook(output_path, expected_sheets)

    # Local schema metadata describes the verified file, even if the separate
    # cloud upload times out. Retrying must not re-import the entire source.
    _write_legacy_state(
        persistent_state_path, legacy_sha1,
        legacy_signature=_legacy_source_signature(args.legacy_workbook),
        legacy_groups=legacy_groups, seasons=seasons,
    )
    cloud_path = _cloud_publication_path(
        output_path, seasons, publication_day=max(today, target_day),
        legacy_groups=legacy_groups,
    )
    uploaded = False
    local_digest = hashlib.sha1(cloud_path.read_bytes()).hexdigest()
    remote_digest = str(((online_info or {}).get("hash") or {}).get("sum") or "")
    if args.local_only:
        print("[5/5] 已跳过上传。", flush=True)
    elif args.force or not remote_digest or remote_digest.casefold() != local_digest.casefold():
        print("[5/5] 覆盖上传并创建云端新版本...", flush=True)
        assert online_info is not None and client is not None
        client.replace(online_info, cloud_path)
        uploaded = True
    else:
        print("[5/5] 内容没有变化，无需上传。", flush=True)
    print(f"完成：{output_path}", flush=True)
    if not args.local_only:
        # ``replace`` verifies the returned Kdocs hash before this point; when
        # the remote file was already identical, the comparison above proves
        # the same fact.  Persisting this pair lets the next publish avoid
        # downloading every historical daily sheet merely to rediscover it.
        _record_cloud_baseline(output_path, url, local_digest, published_path=cloud_path)
    return {
        "date": target_day.isoformat(),
        "season": active_season.name,
        "output": str(output_path),
        "cloud_output": str(cloud_path),
        "url": url,
        "uploaded": uploaded,
        "changed": changed,
        "unresolved_history_ids": len(unresolved),
        "sheets": published_sheets,
    }


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
    try:
        args = parser().parse_args()
        result = run(args)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
    except KeyboardInterrupt:
        print("已取消，未上传在线文档。", file=sys.stderr)
        raise SystemExit(130) from None
    except (KdocsError, OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"在线积分表生成失败：{error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
