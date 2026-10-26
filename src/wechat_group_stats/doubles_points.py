"""Persistent points workbook for the eight-player doubles room."""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import re
import sqlite3
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from openpyxl import Workbook, load_workbook

from . import online_points
from .points import (
    CAPTAIN_CONFIRMATIONS,
    SCORE_CONFIRMATIONS,
    SCORE_INVALIDATIONS,
    load_aliases,
)
from .recall_sync import reconcile_log_line, request_recall_reconcile
from .stats_cli import connect
from .workbook_cli import _replace_when_output_is_available, combine_results


DEFAULT_START = date(2026, 9, 12)
DEFAULT_OUTPUT = online_points.ROOT / "outputs/online/炉石萌友小酒馆双打积分表-测试发布源.xlsx"
DEFAULT_NAME = "炉石萌友小酒馆【双打积分表】（小鹿测试版）.xlsx"
GAMES_PER_SHEET = 50
# The cache is deliberately a small metadata sidecar, not a second copy of all
# analysis rows.  Bump this whenever the scoring algorithm or workbook layout
# changes so a stale sidecar can never suppress a rebuild.
DOUBLES_ANALYSIS_CACHE_SCHEMA = 2


def _slice_matrix(
    matrix: Mapping[str, Any], start: int, end: int,
) -> dict[str, Any]:
    game_columns = list(matrix["columns"])[1:-2][start:end]
    tail_name = str(matrix["columns"][-1])
    rows: list[dict[str, Any]] = []
    for source in matrix["rows"]:
        values = [source[column] for column in game_columns]
        present = [value for value in values if value is not None]
        if not present:
            continue
        row = {
            "群昵称": source["群昵称"],
            "member_username": source["member_username"],
            **dict(zip(game_columns, values, strict=True)),
            "局数": len(present),
            tail_name: (
                sum(present)
                if tail_name == "合计"
                else round(sum(present) / len(present), 2)
            ),
        }
        rows.append(row)
    return {
        "columns": ["群昵称", *game_columns, "局数", tail_name],
        "rows": rows,
    }


def _game_column_datetime(column: Any, season: online_points.Season) -> datetime:
    match = re.search(
        r"(?:(\d{4})[-/])?(\d{2})[-/](\d{2})[_-](\d{2})[-:](\d{2})$",
        str(column),
    )
    if not match:
        raise ValueError(f"双打车次列缺少日期：{column}")
    year = int(match.group(1)) if match.group(1) else None
    month, day, hour, minute = (int(value) for value in match.groups()[1:])
    candidate = season.calendar_day(month, day, year)
    if candidate is None:
        raise ValueError(f"双打车次日期不在 {season.name} 内：{column}")
    return datetime(candidate.year, candidate.month, candidate.day, hour, minute)


def _game_column_day(column: Any, season: online_points.Season) -> date:
    return _game_column_datetime(column, season).date()


def _sort_matrix_game_columns(
    matrix: Mapping[str, Any], season: online_points.Season,
) -> dict[str, Any]:
    """Order mixed-room car columns chronologically before making batches."""
    source_columns = list(matrix["columns"])
    game_columns = source_columns[1:-2]
    ordered_columns = sorted(
        game_columns,
        key=lambda column: (_game_column_datetime(column, season), str(column)),
    )
    if ordered_columns == game_columns:
        return dict(matrix)
    tail_columns = source_columns[-2:]
    return {
        "columns": [source_columns[0], *ordered_columns, *tail_columns],
        "rows": [
            {
                "群昵称": row["群昵称"],
                "member_username": row["member_username"],
                **{column: row[column] for column in ordered_columns},
                **{column: row[column] for column in tail_columns},
            }
            for row in matrix["rows"]
        ],
    }


def _detail_sheet_identity(
    season: online_points.Season,
    columns: Sequence[Any],
    occurrence: int,
) -> tuple[str, str]:
    first = _game_column_day(columns[0], season)
    last = _game_column_day(columns[-1], season)
    first_label = season.day_label(first)
    last_label = season.day_label(last)
    if first == last:
        range_name = first_label
        range_title = f"{first.month}月{first.day}日"
    else:
        range_name = f"{first_label}-{last_label}"
        range_title = f"{first.month}月{first.day}日-{last.month}月{last.day}日"
    suffix = f"-{occurrence}" if occurrence > 1 else ""
    batch = f"（第{occurrence}批）" if occurrence > 1 else ""
    return (
        f"{season.name}({range_name}){suffix}",
        f"【炉石萌友小酒馆】双打积分表{season.name}（{range_title}）{batch}",
    )


def _is_generated_detail(name: str, seasons: Sequence[online_points.Season]) -> bool:
    return any(
        name.startswith(f"{season.name}(") or name.startswith(f"{season.name}（")
        for season in seasons
    ) and "排行榜" not in name


def _seasons_through(
    seasons: Sequence[online_points.Season], until: date,
) -> tuple[online_points.Season, ...]:
    """Return every configured doubles season that has begun by ``until``."""
    return tuple(season for season in seasons if season.start <= until)


def _existing_scored_game_count(
    workbook: Workbook,
    season: online_points.Season,
) -> int:
    """Count actual recorded cars; ignore old publisher's blank daily shells."""
    names = [
        name for name in workbook.sheetnames
        if _is_generated_detail(name, (season,))
    ]
    count = 0
    for name in names:
        headers, rows, _overlay_indexes = online_points._daily_values_from_sheet(workbook[name])
        game_count = max(0, len(headers) - 6)
        for index in range(1, game_count + 1):
            if any(row[index] not in (None, "") for row in rows):
                count += 1
    return count


def _reject_suspicious_history_drop(
    workbook: Workbook,
    season: online_points.Season,
    game_columns: Sequence[Any],
) -> None:
    """Refuse a likely incomplete history read before pruning old detail pages."""
    existing_count = _existing_scored_game_count(workbook, season)
    current_count = len(game_columns)
    if existing_count and not current_count:
        raise RuntimeError(
            f"{season.name} 双打赛季分析未发现任何车次；"
            "为防止意外清空现有明细，已停止发布"
        )
    if existing_count >= 4 and current_count * 2 < existing_count:
        raise RuntimeError(
            f"{season.name} 双打赛季本次仅识别 {current_count} 车，"
            f"低于现有 {existing_count} 车的一半；已停止发布以防历史读取不完整"
        )


def _load_config(path: Path) -> tuple[str, Path, date, str]:
    if not path.is_file():
        raise ValueError(f"在线积分表配置不存在：{path}")
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    url = str(payload.get("doubles_url") or "").strip()
    output = Path(str(payload.get("doubles_output") or DEFAULT_OUTPUT).strip())
    if not output.is_absolute():
        output = path.resolve().parents[1] / output
    raw_start = str(payload.get("doubles_start") or DEFAULT_START.isoformat())
    start = online_points._parse_date(raw_start, "doubles_start")
    name = str(payload.get("doubles_name") or DEFAULT_NAME).strip() or DEFAULT_NAME
    return url, output.resolve(), start, name


def _analysis_cache_path(output: Path) -> Path:
    return output.with_suffix(".analysis-cache.json")


def _read_analysis_cache(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema": DOUBLES_ANALYSIS_CACHE_SCHEMA, "seasons": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {"schema": DOUBLES_ANALYSIS_CACHE_SCHEMA, "seasons": {}}
    if not isinstance(payload, dict) or payload.get("schema") != DOUBLES_ANALYSIS_CACHE_SCHEMA:
        return {"schema": DOUBLES_ANALYSIS_CACHE_SCHEMA, "seasons": {}}
    seasons = payload.get("seasons")
    if not isinstance(seasons, dict):
        return {"schema": DOUBLES_ANALYSIS_CACHE_SCHEMA, "seasons": {}}
    return {"schema": DOUBLES_ANALYSIS_CACHE_SCHEMA, "seasons": seasons}


def _write_analysis_cache(path: Path, payload: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _file_digest(path: Path) -> str:
    if not path.is_file():
        return "missing"
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _database_analysis_signature(
    connection: sqlite3.Connection, start: date, end: date,
) -> dict[str, int]:
    """Return a cheap, season-scoped change marker for the read-only database.

    New messages outside this season do not invalidate its cache. Recall events
    and member-roster changes are included because either can alter old matches.
    Manual void/confirmation CSVs are covered by the input-file digest below.
    """
    start_at, _ = online_points._day_bounds(start)
    _, end_at = online_points._day_bounds(end)
    start_at -= 2 * 60 * 60
    end_at += 2 * 60 * 60
    message = connection.execute(
        """
        select count(*), coalesce(max(rowid), 0), coalesce(max(collected_at), 0),
               coalesce(sum(is_valid), 0), coalesce(sum(length(raw_content)), 0)
        from messages where created_at >= ? and created_at < ?
        """, (start_at, end_at),
    ).fetchone()
    recalls = connection.execute(
        """
        select count(*), coalesce(max(rowid), 0), coalesce(max(collected_at), 0)
        from recall_events where occurred_at >= ? and occurred_at < ?
        """, (start_at, end_at),
    ).fetchone()
    members = connection.execute(
        """
        select count(*), coalesce(max(last_seen_at), 0),
               coalesce(sum(length(room_nickname) + length(global_nickname) +
                           length(remark) + length(alias) + active), 0)
        from group_members
        """,
    ).fetchone()
    return {
        "message_count": int(message[0]),
        "message_rowid": int(message[1]),
        "message_collected_at": int(message[2]),
        "message_valid_sum": int(message[3]),
        "message_text_size": int(message[4]),
        "recall_count": int(recalls[0]),
        "recall_rowid": int(recalls[1]),
        "recall_collected_at": int(recalls[2]),
        "member_count": int(members[0]),
        "member_last_seen_at": int(members[1]),
        "member_text_size": int(members[2]),
    }


def _season_analysis_key(
    connection: sqlite3.Connection,
    season: online_points.Season,
    analysis_end: date,
    rooms: Sequence[online_points.RoomRow],
    aliases_path: Path,
    args: argparse.Namespace,
) -> str:
    input_paths = (
        args.rooms,
        aliases_path,
        args.seasons,
        online_points.DEFAULT_GAME_ADJUSTMENTS,
        SCORE_CONFIRMATIONS,
        SCORE_INVALIDATIONS,
        CAPTAIN_CONFIRMATIONS,
    )
    payload = {
        "schema": DOUBLES_ANALYSIS_CACHE_SCHEMA,
        "season": [season.name, season.start.isoformat(), season.end.isoformat(), analysis_end.isoformat()],
        "rooms": [room.room_username for room in rooms],
        "trust": bool(args.trust),
        "inputs": {str(path.resolve()): _file_digest(path) for path in input_paths},
        "database": _database_analysis_signature(connection, season.start, analysis_end),
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _save_url(path: Path, url: str) -> None:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    payload["doubles_url"] = url
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _effective_seasons(
    seasons: Sequence[online_points.Season], start: date,
) -> tuple[online_points.Season, ...]:
    return tuple(
        replace(
            season,
            start=max(season.start, start),
            automatic_start=max(season.automatic_start, start),
            legacy_sheets=(),
            archived=False,
        )
        for season in seasons
        if season.end >= start
    )


def _select_rooms(path: Path) -> tuple[online_points.RoomRow, ...]:
    rooms = tuple(row for row in online_points.load_room_table(path) if row.mode == "doubles")
    if not rooms:
        raise ValueError("群组简称表中没有配置双打群")
    return rooms


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="生成并推送双打积分表")
    root.add_argument("--date", help="要更新的日期，默认昨天（Asia/Shanghai）")
    root.add_argument("--trust", action="store_true", help="采用中高可信度匹配")
    root.add_argument("--local-only", action="store_true", help="只生成本地文件，不上传")
    root.add_argument("--force", action="store_true", help="即使内容相同也重新上传")
    root.add_argument("--database", type=Path, default=online_points.DEFAULT_DB)
    root.add_argument("--rooms", type=Path, default=online_points.DEFAULT_ROOMS)
    root.add_argument("--aliases", type=Path, default=online_points.DEFAULT_ALIASES)
    root.add_argument("--seasons", type=Path, default=online_points.DEFAULT_SEASONS)
    root.add_argument("--online-config", type=Path, default=online_points.DEFAULT_ONLINE_CONFIG)
    root.add_argument("--url", help="临时覆盖测试金山文档链接")
    root.add_argument("--output", type=Path, help="本地输出路径")
    root.add_argument("--json", action="store_true", help="额外打印机器可读结果")
    return root


def run(
    args: argparse.Namespace,
    *,
    day_result_callback: Callable[[date, Sequence[Mapping[str, Any]]], None] | None = None,
    leaderboard_result_callback: Callable[
        [online_points.Season, Mapping[str, online_points.PointTotals]], None
    ] | None = None,
    performance_result_callback: Callable[
        [online_points.Season, Mapping[str, online_points.SeasonPerformance]], None
    ] | None = None,
) -> dict[str, Any]:
    today = datetime.now(online_points.TIMEZONE).date()
    target_day = (
        online_points._parse_date(args.date, "--date")
        if args.date else today - timedelta(days=1)
    )
    configured_url, configured_output, doubles_start, cloud_name = _load_config(
        args.online_config
    )
    url = str(args.url or configured_url).strip()
    output = (args.output or configured_output).resolve()
    seasons = _effective_seasons(online_points.load_seasons(args.seasons), doubles_start)
    active_season = next(
        (season for season in seasons if season.start <= target_day <= season.end), None
    )
    if active_season is None:
        raise ValueError(f"{target_day} 不在双打统计日期 {doubles_start} 之后的赛季中")
    # A historic correction must never trim detail batches already published
    # for later dates. Rebuild every season that has started by today (or a
    # deliberately supplied future target), while retaining target_day only
    # for event feedback and recall reconciliation.
    analysis_end = max(today, target_day)
    publication_seasons = _seasons_through(seasons, analysis_end)
    rooms = _select_rooms(args.rooms)

    print("Doubles points publisher", flush=True)
    print(f"  日期：{target_day}（{active_season.name}）", flush=True)
    print(f"  群聊：{'、'.join(room.label for room in rooms)}", flush=True)
    print(f"  模式：{'Trust' if args.trust else 'Strict'}", flush=True)
    print(f"  本地：{output}", flush=True)
    print(f"  云端：{url or '首次上传时新建测试文档'}", flush=True)

    start_at, end_at = online_points._day_bounds(target_day)
    for room in rooms:
        result = request_recall_reconcile(
            args.database, room.room_username, start_at, end_at,
        )
        print(reconcile_log_line(room.label, result), flush=True)

    output.parent.mkdir(parents=True, exist_ok=True)
    workbook = load_workbook(output) if output.is_file() else Workbook()
    cache_path = _analysis_cache_path(output)
    analysis_cache = _read_analysis_cache(cache_path)
    next_cache: dict[str, Any] = {
        "schema": DOUBLES_ANALYSIS_CACHE_SCHEMA,
        "seasons": {},
    }
    changed = not output.is_file()
    expected_sheets: list[str] = []
    aliases = load_aliases(args.aliases)
    connection = connect(args.database)
    try:
        print("[1/3] 按每 50 场生成双打明细表...", flush=True)
        day_results = online_points._analyze_rooms(
            connection,
            rooms,
            target_day,
            target_day,
            aliases,
            args.trust,
            "双打当日积分",
            aliases_path=args.aliases,
        )
        if day_result_callback is not None:
            day_result_callback(target_day, day_results)
        # The day pass may learn a new room-nickname alias.  Season analysis
        # must use that enriched table, and the cache key must describe the
        # actual inputs used rather than the object loaded before the day pass.
        aliases = load_aliases(args.aliases)
        expected_details: list[str] = []
        for season in publication_seasons:
            season_end = min(season.end, analysis_end)
            cache_key = _season_analysis_key(
                connection, season, season_end, rooms, args.aliases, args,
            )
            cached = analysis_cache["seasons"].get(season.name)
            cached_names = (
                cached.get("detail_sheets")
                if isinstance(cached, dict) and cached.get("key") == cache_key
                else None
            )
            cache_hit = (
                output.is_file()
                and isinstance(cached_names, list)
                and all(isinstance(name, str) and name in workbook.sheetnames for name in cached_names)
                and (f"{season.name}排行榜" in workbook.sheetnames)
            )
            if cache_hit:
                print(
                    f"  {season.name}：输入未变化，复用现有 {len(cached_names)} 个明细页，"
                    "跳过全赛季分析。",
                    flush=True,
                )
                detail_names = list(cached_names)
                expected_details.extend(detail_names)
                expected_sheets.extend(detail_names)
                next_cache["seasons"][season.name] = {
                    "key": cache_key, "detail_sheets": detail_names,
                }
                continue

            season_results = online_points._analyze_rooms(
                connection,
                rooms,
                season.start,
                season_end,
                aliases,
                args.trust,
                f"双打{season.name}赛季积分",
                aliases_path=args.aliases,
                compact=True,
            )
            ranks, points = combine_results(season_results)
            ranks = _sort_matrix_game_columns(ranks, season)
            points = _sort_matrix_game_columns(points, season)
            game_columns = list(points["columns"])[1:-2]
            _reject_suspicious_history_drop(workbook, season, game_columns)
            range_occurrences: defaultdict[tuple[date, date], int] = defaultdict(int)
            season_detail_names: list[str] = []
            for start_index in range(0, len(game_columns), GAMES_PER_SHEET):
                end_index = min(start_index + GAMES_PER_SHEET, len(game_columns))
                chunk_columns = game_columns[start_index:end_index]
                first_day = _game_column_day(chunk_columns[0], season)
                last_day = _game_column_day(chunk_columns[-1], season)
                range_key = (first_day, last_day)
                range_occurrences[range_key] += 1
                name, title = _detail_sheet_identity(
                    season, chunk_columns, range_occurrences[range_key],
                )
                chunk_ranks = _slice_matrix(ranks, start_index, end_index)
                chunk_points = _slice_matrix(points, start_index, end_index)
                headers, rows, overlay_indexes = online_points.daily_rows(
                    chunk_points,
                    rank_table=chunk_ranks,
                    ordinary_game_columns=set(chunk_columns),
                    multiplier_game_points=online_points._combined_multiplier_game_points(season_results),
                )
                desired = online_points._desired_matrix(title, headers, rows)
                existing = workbook[name] if name in workbook.sheetnames else None
                if not online_points._matrix_equal(existing, desired):
                    online_points._replace_daily_sheet(
                        workbook,
                        name,
                        headers,
                        rows,
                        seasons,
                        overlay_indexes,
                        product_name="双打积分表",
                        title_override=title,
                    )
                    changed = True
                season_detail_names.append(name)
                expected_details.append(name)
                expected_sheets.append(name)
            next_cache["seasons"][season.name] = {
                "key": _season_analysis_key(
                    connection, season, season_end, rooms, args.aliases, args,
                ),
                "detail_sheets": season_detail_names,
            }
            # Drop the largest temporary matrices before the next season.  The
            # scoring result has already been materialized into workbook cells.
            del season_results, ranks, points
        stale_details = [
            name for name in workbook.sheetnames
            if _is_generated_detail(name, publication_seasons)
            and name not in expected_details
        ]
        for name in stale_details:
            del workbook[name]
            changed = True

        print("[2/3] 重算双打赛季排行榜...", flush=True)
        for season in publication_seasons:
            detail_names = [
                name for name in expected_details
                if name.startswith(f"{season.name}(")
            ]
            totals = online_points._merge_totals(*(
                online_points._daily_sheet_totals(workbook[name])
                for name in detail_names
            ))
            performance = online_points._detail_sheets_performance(
                workbook, [(name, season.start) for name in detail_names], totals,
                doubles=True,
                game_time=lambda header: _game_column_datetime(header, season),
            )
            online_points._log_incomplete_performance(season, performance)
            if performance_result_callback is not None:
                performance_result_callback(season, performance)
            if leaderboard_result_callback is not None:
                leaderboard_result_callback(season, totals)
            name = f"{season.name}排行榜"
            status = "最终" if season.final else "正在进行"
            title = f"【炉石萌友小酒馆】双打积分榜{season.name}（{status}）"
            headers = online_points.LEADERBOARD_HEADERS
            rows = online_points.leaderboard_rows(totals, performance)
            desired = online_points._desired_matrix(title, headers, rows, leaderboard=True)
            existing = workbook[name] if name in workbook.sheetnames else None
            if not online_points._matrix_equal(existing, desired):
                online_points._replace_sheet(
                    workbook, name, title, headers, rows, leaderboard=True,
                )
                changed = True
            changed = online_points._refresh_leaderboard_summary_style(workbook[name]) or changed
            changed = online_points._hide_leaderboard_total_column(workbook[name]) or changed
            expected_sheets.append(name)
    finally:
        connection.close()

    online_points._remove_empty_default_sheet(workbook)
    order_before = list(workbook.sheetnames)
    generated_order: list[str] = []
    for season in reversed(seasons):
        ranking_name = f"{season.name}排行榜"
        if ranking_name in workbook.sheetnames:
            generated_order.append(ranking_name)
        generated_order.extend(
            reversed([
                name for name in expected_sheets
                if name.startswith(f"{season.name}(")
            ])
        )
    remaining = [name for name in workbook.sheetnames if name not in generated_order]
    workbook._sheets = [workbook[name] for name in [*generated_order, *remaining]]
    changed = changed or order_before != workbook.sheetnames
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    published_sheets = list(workbook.sheetnames)

    print("[3/3] 保存、校验并上传...", flush=True)
    if changed or not output.is_file():
        temporary = output.with_name(f".{output.name}.tmp.xlsx")
        try:
            workbook.save(temporary)
            workbook.close()
            online_points._verify_workbook(temporary, expected_sheets)
            _replace_when_output_is_available(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
    else:
        workbook.close()
        online_points._verify_workbook(output, expected_sheets)
    _write_analysis_cache(cache_path, next_cache)
    cloud_path = online_points._cloud_publication_path(
        output, seasons, publication_day=max(today, target_day),
    )

    uploaded = False
    client: online_points.KdocsClient | None = None
    if args.local_only:
        print("  已跳过上传。", flush=True)
    else:
        client = online_points.KdocsClient()
        local_digest = hashlib.sha1(cloud_path.read_bytes()).hexdigest()
        if not url:
            created = client.upload_new(cloud_path, name=cloud_name)
            url = str(created["link_url"])
            _save_url(args.online_config, url)
            uploaded = True
        else:
            info = client.file_info(url)
            remote_digest = str((info.get("hash") or {}).get("sum") or "")
            if args.force or not remote_digest or remote_digest.casefold() != local_digest.casefold():
                client.replace(info, cloud_path)
                uploaded = True
        online_points._record_cloud_baseline(output, url, local_digest, published_path=cloud_path)
    print(f"完成：{output}", flush=True)
    return {
        "date": target_day.isoformat(),
        "season": active_season.name,
        "output": str(output),
        "cloud_output": str(cloud_path),
        "url": url,
        "uploaded": uploaded,
        "changed": changed,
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
        print("已取消，未上传双打积分表。", file=sys.stderr)
        raise SystemExit(130) from None
    except (online_points.KdocsError, OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"双打积分表生成失败：{error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
