from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .online_points import (
    DEFAULT_ALIASES,
    DEFAULT_DB,
    DEFAULT_ONLINE_CONFIG,
    DEFAULT_ROOMS,
    DEFAULT_SEASONS,
    TABLE_BORDER,
    TIMEZONE,
    TITLE_FILL,
    TITLE_FONT,
    KdocsClient,
    KdocsError,
    Season,
    _analyze_rooms,
    _cloud_baseline_is_current,
    _cloud_digest,
    _cloud_publication_path,
    _cloud_daily_matrices,
    _day_bounds,
    _matrix_equal,
    _load_captain_config as _load_config,
    _parse_date,
    _replace_when_output_is_available,
    _record_cloud_baseline,
    _select_rooms,
    load_seasons,
)
from .points import load_aliases
from .recall_sync import reconcile_log_line, request_recall_reconcile
from .rooms import load_room_table
from .stats_cli import connect


CAPTAIN_START = date(2026, 8, 31)
DAILY_NAME_RE = re.compile(r"^(S\d+)\((\d{1,2})\.(\d{1,2})\)$")


def _save_config_url(path: Path, url: str) -> None:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    payload["captain_url"] = url
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _day_name(season: Season, day: date) -> str:
    return f"{season.name}({day.month}.{day.day})"


def _sheet_day(name: str, seasons: Sequence[Season]) -> date | None:
    match = DAILY_NAME_RE.fullmatch(name)
    if not match:
        return None
    season = next((item for item in seasons if item.name == match.group(1)), None)
    if season is None:
        return None
    try:
        result = date(season.start.year, int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None
    return result if season.start <= result <= season.end else None


def _competition_rows(counts: Mapping[str, int]) -> list[list[Any]]:
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    rows: list[list[Any]] = []
    previous_count: int | None = None
    rank = 0
    for position, (battle_id, count) in enumerate(ordered, start=1):
        if count != previous_count:
            rank = position
            previous_count = count
        rows.append([rank, battle_id, count])
    return rows


def _captain_counts(results: Sequence[Mapping[str, Any]]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for result in results:
        for car in result["car_table"]:
            battle_id = str(car.get("captain_battle_id") or "").strip()
            if battle_id:
                counts[battle_id] += 1
                continue
            captain_id = str(car.get("captain_id") or "").strip() or "未知队长"
            counts[f"待确认：{captain_id}"] += 1
    return counts


def _message_label(value: Any) -> str:
    key = str(value or "").strip()
    return key if key.startswith("msg-") else f"msg-{key}" if key else "无消息ID"


def _record_signature(record: Mapping[str, Any]) -> tuple[tuple[Any, ...], ...]:
    """Describe one retained score column without depending on column naming."""
    participants = []
    for item in record.get("participants") or []:
        identity = str(
            item.get("member_username")
            or item.get("room_nickname")
            or item.get("input_id")
            or ""
        ).strip()
        participants.append(
            (
                int(item.get("rank") or 0),
                identity,
                int(item.get("points") or 0),
            )
        )
    return tuple(sorted(participants))


def _collect_anomalies(
    results: Sequence[Mapping[str, Any]],
    day: date,
) -> list[dict[str, str]]:
    """Collect issues that need a human glance after publishing finishes."""
    anomalies: list[dict[str, str]] = []
    for result in results:
        room = str(
            result.get("room_short_name")
            or result.get("room_display_name")
            or result.get("room_username")
            or "未知群"
        )
        cars = list(result.get("car_table") or [])
        columns_by_message = {
            str((car.get("final_message") or {}).get("message_key") or ""): str(
                car.get("car_column") or car.get("car_number") or "未知车次"
            )
            for car in cars
        }
        for car in cars:
            message_key = str((car.get("final_message") or {}).get("message_key") or "")
            location = (
                f"{day.isoformat()} / {room} / "
                f"{car.get('car_column') or car.get('car_number') or '未知车次'} / "
                f"{_message_label(message_key)}"
            )
            status = str(car.get("scoring_status") or "")
            if status.startswith("待确认"):
                anomalies.append(
                    {"type": "报分对象异常" if car.get("scoring_hold_reason") else "待确认车",
                     "location": location, "detail": status}
                )
            captain_id = str(car.get("captain_id") or "").strip()
            captain_battle_id = str(car.get("captain_battle_id") or "").strip()
            if not captain_id:
                anomalies.append(
                    {"type": "队长为空", "location": location, "detail": "没有可用的队长信号"}
                )
            elif not captain_battle_id:
                anomalies.append(
                    {
                        "type": "队长待确认",
                        "location": location,
                        "detail": f"识别到昵称 {captain_id}，但没有唯一战网ID",
                    }
                )

        duplicates: dict[tuple[tuple[Any, ...], ...], list[Mapping[str, Any]]] = defaultdict(list)
        for record in [
            *(result.get("valid_messages") or []),
            *(result.get("pending_messages") or []),
        ]:
            signature = _record_signature(record)
            if signature:
                duplicates[signature].append(record)
        for records in duplicates.values():
            if len(records) < 2:
                continue
            labels = []
            for record in records:
                message_key = str(record.get("message_key") or "")
                labels.append(
                    f"{columns_by_message.get(message_key, record.get('game_column') or '未知车次')}"
                    f" ({_message_label(message_key)})"
                )
            anomalies.append(
                {
                    "type": "重复列",
                    "location": f"{day.isoformat()} / {room}",
                    "detail": "、".join(labels),
                }
            )
    return anomalies


def _print_anomalies(anomalies: Sequence[Mapping[str, str]]) -> None:
    print("", flush=True)
    print("管理核查异常（发布流程最后汇总）", flush=True)
    if not anomalies:
        print("  未发现待确认车、队长异常或重复列。", flush=True)
        return
    counts = Counter(str(item["type"]) for item in anomalies)
    summary = "，".join(f"{kind} {count}" for kind, count in sorted(counts.items()))
    print(f"  合计：{summary}", flush=True)
    for item in anomalies:
        print(
            f"  [{item['type']}] {item['location']} — {item['detail']}",
            flush=True,
        )


def _sheet_counts(sheet: Worksheet) -> Counter[str]:
    counts: Counter[str] = Counter()
    for row in range(3, sheet.max_row + 1):
        identity = str(sheet.cell(row, 2).value or "").strip()
        value = sheet.cell(row, 3).value
        if identity and value not in (None, ""):
            counts[identity] += int(value)
    return counts


def _title(season: Season, day: date | None = None) -> str:
    if day is not None:
        return (
            f"【炉石萌友小酒馆】队长开车统计{season.name}"
            f"（{day.month}月{day.day}日）"
        )
    status = "最终" if season.final else "正在进行"
    scope = "8月31日后·" if season.name.casefold() == "s3" else ""
    return f"【炉石萌友小酒馆】队长开车榜{season.name}（{scope}{status}）"


def _replace_sheet(
    workbook: Workbook,
    name: str,
    title: str,
    rows: Sequence[Sequence[Any]],
) -> Worksheet:
    position = workbook.sheetnames.index(name) if name in workbook.sheetnames else len(workbook.sheetnames)
    if name in workbook.sheetnames:
        del workbook[name]
    sheet = workbook.create_sheet(name, position)
    sheet.append([title, None, None])
    sheet.merge_cells("A1:C1")
    sheet.append(["排名", "战网ID", "车次"])
    for row in rows:
        sheet.append(list(row))

    sheet["A1"].fill = PatternFill("solid", fgColor=TITLE_FILL)
    sheet["A1"].font = Font(name="微软雅黑", size=18, bold=True, color=TITLE_FONT)
    sheet["A1"].alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[1].height = 24.75
    fills = ("D9EAF7", "FCE9DF", "FFE699")
    widths = (8, 28, 12)
    for column, (fill, width) in enumerate(zip(fills, widths, strict=True), start=1):
        sheet.column_dimensions[get_column_letter(column)].width = width
        for row in range(2, sheet.max_row + 1):
            cell = sheet.cell(row, column)
            cell.fill = PatternFill("solid", fgColor=fill)
            cell.border = TABLE_BORDER
            cell.alignment = Alignment(horizontal="center", vertical="center")
    for cell in sheet[2]:
        cell.font = Font(name="微软雅黑", size=11, bold=True)
    for row in range(3, sheet.max_row + 1):
        sheet.row_dimensions[row].height = 16.5
        sheet.cell(row, 2).font = Font(name="微软雅黑", size=10, bold=True)
        if str(sheet.cell(row, 2).value or "").startswith("待确认："):
            for column in range(1, 4):
                sheet.cell(row, column).fill = PatternFill("solid", fgColor="FCE4D6")
    for column in range(1, 4):
        sheet.cell(1, column).border = Border()
    if sheet.max_row >= 3:
        sheet.conditional_formatting.add(
            f"C3:C{sheet.max_row}",
            ColorScaleRule(
                start_type="min",
                start_color="FFF2CC",
                end_type="max",
                end_color="63BE7B",
            ),
        )
    sheet.freeze_panes = "A3"
    sheet.auto_filter.ref = f"A2:C{sheet.max_row}"
    sheet.sheet_view.showGridLines = False
    return sheet


def _desired(title: str, rows: Sequence[Sequence[Any]]) -> list[list[Any]]:
    return [[title, None, None], ["排名", "战网ID", "车次"], *[list(row) for row in rows]]


def _reorder(workbook: Workbook, seasons: Sequence[Season]) -> None:
    order: list[str] = []
    for season in reversed(seasons):
        ranking = f"{season.name}排行榜"
        if ranking in workbook.sheetnames:
            order.append(ranking)
        days = sorted(
            (
                (day, name)
                for name in workbook.sheetnames
                if (day := _sheet_day(name, seasons)) is not None
                and season.start <= day <= season.end
            ),
            reverse=True,
        )
        order.extend(name for _, name in days)
    other = [name for name in workbook.sheetnames if name not in order]
    workbook._sheets = [workbook[name] for name in [*order, *other]]


def _verify(path: Path, expected: Iterable[str]) -> None:
    checked = load_workbook(path, read_only=True, data_only=False)
    try:
        for name in expected:
            if name not in checked.sheetnames or not checked[name]["A1"].value:
                raise RuntimeError(f"队长统计工作簿校验失败：{name}")
            for row in checked[name].iter_rows():
                for cell in row:
                    value = cell.value
                    if cell.data_type == "e" or value in {
                        "#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A",
                        "#NUM!", "#NULL!", "#SPILL!", "#CALC!",
                    }:
                        raise RuntimeError(
                            f"队长统计工作簿校验失败：{name}!{cell.coordinate} = {value}"
                        )
    finally:
        checked.close()


def _sync_captain_daily_from_cloud(
    workbook: Workbook,
    matrices: Mapping[str, Sequence[Sequence[Any]]],
    seasons: Sequence[Season],
) -> tuple[bool, list[str]]:
    """Import published non-target captain counts before rebuilding rankings."""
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
        counts: Counter[str] = Counter()
        for row in matrix[2:]:
            identity = str(row[1] if len(row) > 1 and row[1] is not None else "").strip()
            value = row[2] if len(row) > 2 else None
            if identity and isinstance(value, (int, float)) and not isinstance(value, bool):
                counts[identity] += int(value)
        title = _title(season, day)
        rows = _competition_rows(counts)
        desired = _desired(title, rows)
        existing = workbook[name] if name in workbook.sheetnames else None
        if not _matrix_equal(existing, desired):
            _replace_sheet(workbook, name, title, rows)
            changed = True
            imported.append(name)
    return changed, imported


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="生成并推送队长开车统计表")
    root.add_argument("--date", help="要更新的日期，默认昨天（Asia/Shanghai）")
    root.add_argument(
        "--room",
        action="append",
        default=[],
        help="兼容保留；车夫表固定汇总全部积分群",
    )
    root.add_argument("--trust", action="store_true", help="采用中高可信度匹配")
    root.add_argument("--local-only", action="store_true", help="只生成本地文件，不上传")
    root.add_argument("--force", action="store_true", help="即使内容相同也重新上传")
    root.add_argument("--database", type=Path, default=DEFAULT_DB)
    root.add_argument("--rooms", type=Path, default=DEFAULT_ROOMS)
    root.add_argument("--aliases", type=Path, default=DEFAULT_ALIASES)
    root.add_argument("--seasons", type=Path, default=DEFAULT_SEASONS)
    root.add_argument("--online-config", type=Path, default=DEFAULT_ONLINE_CONFIG)
    root.add_argument("--url", help="临时覆盖队长统计金山文档链接")
    root.add_argument("--output", type=Path, help="本地输出路径")
    root.add_argument("--json", action="store_true", help="额外打印机器可读的 JSON 结果")
    root.add_argument("--no-startup-summary", action="store_true", help=argparse.SUPPRESS)
    root.add_argument("--require-cloud-baseline", action="store_true", help=argparse.SUPPRESS)
    root.add_argument("--local-authoritative", action="store_true", help=argparse.SUPPRESS)
    return root


def run(
    args: argparse.Namespace,
    *,
    precomputed_day_results: Sequence[Mapping[str, Any]] | None = None,
    reconcile: bool = True,
) -> dict[str, Any]:
    today = datetime.now(TIMEZONE).date()
    target_day = _parse_date(args.date, "--date") if args.date else today - timedelta(days=1)
    publication_day = max(today, target_day)
    seasons = load_seasons(args.seasons)
    active = next((item for item in seasons if item.start <= target_day <= item.end), None)
    if active is None:
        raise ValueError(f"{target_day} 不在赛季时间表的任何赛季中")
    configured_url, configured_output = _load_config(args.online_config)
    url = str(args.url or configured_url).strip()
    output = (args.output or configured_output).resolve()
    # A captain starts a car irrespective of whether that car is a single or
    # doubles match.  This is one shared board, so accepting a room filter
    # would silently replace a daily total with a partial result.  Always
    # analyse every configured scoring room (including pending cars).
    if args.room:
        print("  车夫表固定汇总全部积分群；已忽略 --room 筛选。", flush=True)
    rooms = _select_rooms(load_room_table(args.rooms), ())
    aliases = load_aliases(args.aliases)

    if args.no_startup_summary:
        print("[车夫统计] 生成每日表和赛季排行榜（含待确认车）...", flush=True)
    else:
        print("Captain car-count publisher", flush=True)
        print(f"  日期：{target_day}（{active.name}）", flush=True)
        print("  统计：全部车次（含待确认车）", flush=True)
        print(f"  本地：{output}", flush=True)
        print(f"  云端：{url if not args.local_only else '跳过（LocalOnly）'}", flush=True)

    if reconcile:
        reconcile_start, reconcile_end = _day_bounds(target_day)
        for room in rooms:
            reconcile_result = request_recall_reconcile(
                args.database,
                room.room_username,
                reconcile_start,
                reconcile_end,
            )
            print(reconcile_log_line(room.label, reconcile_result), flush=True)

    output.parent.mkdir(parents=True, exist_ok=True)
    workbook = load_workbook(output) if output.is_file() else Workbook()
    if workbook.sheetnames == ["Sheet"] and workbook["Sheet"]["A1"].value is None:
        del workbook["Sheet"]
    client: KdocsClient | None = None
    cloud_matrices: dict[str, list[list[Any]]] = {}
    if args.local_authoritative and not output.is_file():
        workbook.close()
        raise FileNotFoundError(f"本地车夫表不存在，不能作为实时权威基准：{output}")
    if url and args.local_authoritative:
        print("  使用本地车夫表作为权威基准，跳过在线表回读。", flush=True)
    elif url:
        try:
            client = KdocsClient()
            baseline_info = client.file_info(url)
            if _cloud_baseline_is_current(
                output,
                url,
                _cloud_digest((baseline_info.get("hash") or {}).get("sum")),
            ):
                print("  在线基准未变化，复用本地完整车夫表。", flush=True)
            else:
                cloud_matrices = _cloud_daily_matrices(
                    client, url, seasons, exclude_day=target_day
                )
        except KdocsError:
            if args.require_cloud_baseline or not args.local_only:
                workbook.close()
                raise
            client = None
            print(
                "  警告：无法读取在线车夫基准；本次不会上传，较新日期可能只存在于在线文档。",
                flush=True,
            )
    cloud_changed, imported_cloud_sheets = _sync_captain_daily_from_cloud(
        workbook, cloud_matrices, seasons
    )
    if imported_cloud_sheets:
        print(
            "  已从在线文档同步其他日期：" + "、".join(imported_cloud_sheets),
            flush=True,
        )
    changed = cloud_changed
    expected: list[str] = []
    anomalies: list[dict[str, str]] = []
    connection = connect(args.database)
    try:
        for season in seasons:
            start = max(CAPTAIN_START, season.automatic_start, season.start)
            end = min(target_day, season.end)
            if end < start:
                continue
            day = start
            while day <= end:
                name = _day_name(season, day)
                if name not in workbook.sheetnames or day == target_day:
                    if day == target_day and precomputed_day_results is not None:
                        results = list(precomputed_day_results)
                        print(
                            f"  队长统计 {day.month}.{day.day}：复用实时积分分析快照",
                            flush=True,
                        )
                    else:
                        results = _analyze_rooms(
                            connection,
                            rooms,
                            day,
                            day,
                            aliases,
                            args.trust,
                            f"队长统计 {day.month}.{day.day}",
                        )
                    anomalies.extend(_collect_anomalies(results, day))
                    rows = _competition_rows(_captain_counts(results))
                    title = _title(season, day)
                    existing = workbook[name] if name in workbook.sheetnames else None
                    if not _matrix_equal(existing, _desired(title, rows)):
                        _replace_sheet(workbook, name, title, rows)
                        changed = True
                expected.append(name)
                day += timedelta(days=1)

        for season in seasons:
            counts: Counter[str] = Counter()
            for name in workbook.sheetnames:
                day = _sheet_day(name, seasons)
                if day is not None and season.start <= day <= season.end and day >= CAPTAIN_START:
                    counts.update(_sheet_counts(workbook[name]))
            # At the exact season cutover the midnight job still rebuilds the
            # preceding day. Publish an empty current-season board so captain
            # queries say "没有开车记录" instead of "正在初始化" before the
            # first new-season car. Older seasons without captain data remain
            # absent.
            if not counts and not (season.start <= publication_day <= season.end):
                continue
            name = f"{season.name}排行榜"
            rows = _competition_rows(counts)
            title = _title(season)
            existing = workbook[name] if name in workbook.sheetnames else None
            if not _matrix_equal(existing, _desired(title, rows)):
                _replace_sheet(workbook, name, title, rows)
                changed = True
            expected.append(name)
    finally:
        connection.close()

    _reorder(workbook, seasons)
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    if changed or not output.is_file():
        temporary = output.with_name(f".{output.name}.tmp.xlsx")
        try:
            workbook.save(temporary)
            workbook.close()
            _verify(temporary, expected)
            _replace_when_output_is_available(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
    else:
        workbook.close()
        _verify(output, expected)

    cloud_path = _cloud_publication_path(output, seasons, publication_day=publication_day)
    local_digest = hashlib.sha1(cloud_path.read_bytes()).hexdigest()
    uploaded = False
    if args.local_only:
        print("  已跳过上传。", flush=True)
    elif not url:
        client = client or KdocsClient()
        info = client.upload_new(cloud_path, name="炉石萌友小酒馆【开车统计】.xlsx")
        url = str(info.get("link_url") or "").strip()
        _save_config_url(args.online_config, url)
        uploaded = True
        print(f"  已新建在线文档：{url}", flush=True)
    else:
        client = client or KdocsClient()
        # Re-check immediately before replacement.  The earlier baseline
        # lookup may be several seconds old while workbooks were being built.
        info = client.file_info(url)
        remote_digest = str((info.get("hash") or {}).get("sum") or "")
        if args.force or not remote_digest or remote_digest.casefold() != local_digest.casefold():
            client.replace(info, cloud_path)
            uploaded = True
            print("  已覆盖上传。", flush=True)
        else:
            print("  内容没有变化，无需上传。", flush=True)
    if not args.local_only and url:
        # Direct uploads are hash-verified by KdocsClient.replace.  The new
        # document path is verified by ``upload_new`` before this state is
        # recorded, so a later run may safely skip historical sheet reads only
        # when Kdocs still reports this exact digest.
        _record_cloud_baseline(output, url, local_digest, published_path=cloud_path)
    print(f"车夫表完成：{output}", flush=True)
    return {
        "date": target_day.isoformat(),
        "season": active.name,
        "output": str(output),
        "cloud_output": str(cloud_path),
        "url": url,
        "uploaded": uploaded,
        "changed": changed,
        "sheets": expected,
        "anomalies": anomalies,
    }


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        args = parser().parse_args()
        result = run(args)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        _print_anomalies(result["anomalies"])
    except Exception as error:
        print(f"队长开车统计生成失败：{error}", file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
