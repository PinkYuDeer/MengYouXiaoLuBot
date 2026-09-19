"""Persistent points workbook for the eight-player doubles room."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from openpyxl import Workbook, load_workbook

from . import online_points
from .points import load_aliases
from .recall_sync import reconcile_log_line, request_recall_reconcile
from .stats_cli import connect
from .workbook_cli import _replace_when_output_is_available, combine_results


DEFAULT_START = date(2026, 9, 12)
DEFAULT_OUTPUT = online_points.ROOT / "outputs/online/炉石萌友小酒馆双打积分表-测试发布源.xlsx"
DEFAULT_NAME = "炉石萌友小酒馆【双打积分表】（小鹿测试版）.xlsx"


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
    changed = not output.is_file()
    expected_sheets: list[str] = []
    aliases = load_aliases(args.aliases)
    connection = connect(args.database)
    try:
        print("[1/3] 生成双打每日表...", flush=True)
        refresh_days: list[date] = []
        cursor = active_season.start
        while cursor <= target_day:
            name = online_points._daily_sheet_name(active_season, cursor)
            if cursor == target_day or name not in workbook.sheetnames:
                refresh_days.append(cursor)
            cursor += timedelta(days=1)
        for refresh_day in refresh_days:
            results = online_points._analyze_rooms(
                connection,
                rooms,
                refresh_day,
                refresh_day,
                aliases,
                args.trust,
                "双打每日积分",
                aliases_path=args.aliases,
            )
            if day_result_callback is not None:
                day_result_callback(refresh_day, results)
            ranks, points = combine_results(results)
            headers, rows, overlay_indexes = online_points.daily_rows(
                points,
                rank_table=ranks,
                ordinary_game_columns=online_points._combined_ordinary_game_columns(results),
            )
            name = online_points._daily_sheet_name(active_season, refresh_day)
            title = (
                f"【炉石萌友小酒馆】双打积分表{active_season.name}"
                f"（{refresh_day.month}月{refresh_day.day}日）"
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
                )
                changed = True
            expected_sheets.append(name)

        print("[2/3] 重算双打赛季排行榜...", flush=True)
        for season in seasons:
            if season.start > target_day:
                continue
            totals = online_points._season_daily_totals(workbook, season, seasons)
            if leaderboard_result_callback is not None:
                leaderboard_result_callback(season, totals)
            name = f"{season.name}排行榜"
            status = "最终" if season.final else "正在进行"
            title = f"【炉石萌友小酒馆】双打积分榜{season.name}（{status}）"
            headers = [
                "排名", "战网ID", "总分", "分数排名", "参与局数", "局数排名",
                "场均分(10场以上）",
            ]
            rows = online_points.leaderboard_rows(totals)
            desired = online_points._desired_matrix(title, headers, rows)
            existing = workbook[name] if name in workbook.sheetnames else None
            if not online_points._matrix_equal(existing, desired):
                online_points._replace_sheet(
                    workbook, name, title, headers, rows, leaderboard=True,
                )
                changed = True
            changed = online_points._hide_leaderboard_total_column(workbook[name]) or changed
            expected_sheets.append(name)
    finally:
        connection.close()

    online_points._remove_empty_default_sheet(workbook)
    order_before = list(workbook.sheetnames)
    online_points._reorder_generated_sheets(workbook, seasons, {})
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

    uploaded = False
    client: online_points.KdocsClient | None = None
    if args.local_only:
        print("  已跳过上传。", flush=True)
    else:
        client = online_points.KdocsClient()
        local_digest = hashlib.sha1(output.read_bytes()).hexdigest()
        if not url:
            created = client.upload_new(output, name=cloud_name)
            url = str(created["link_url"])
            _save_url(args.online_config, url)
            uploaded = True
        else:
            info = client.file_info(url)
            remote_digest = str((info.get("hash") or {}).get("sum") or "")
            if args.force or not remote_digest or remote_digest.casefold() != local_digest.casefold():
                client.replace(info, output)
                uploaded = True
        online_points._record_cloud_baseline(output, url, local_digest)
    print(f"完成：{output}", flush=True)
    return {
        "date": target_day.isoformat(),
        "season": active_season.name,
        "output": str(output),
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
