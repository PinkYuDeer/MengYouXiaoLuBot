from __future__ import annotations

import argparse
import csv
import io
import os
from collections import defaultdict
from datetime import timedelta
from pathlib import Path

from openpyxl import load_workbook

from wechat_group_stats.online_points import (
    CONFIRMATION_COLUMNS,
    DEFAULT_ALIASES,
    DEFAULT_DB,
    DEFAULT_HISTORICAL_BASELINE,
    DEFAULT_HISTORY_CONFIRMATIONS,
    DEFAULT_LEGACY_WORKBOOK,
    DEFAULT_ROOMS,
    DEFAULT_SEASONS,
    HistoricalResolution,
    MemberIndex,
    PointTotals,
    _load_confirmations,
    aggregate_legacy,
    extract_battle_id,
    load_aliases,
    load_legacy_scores,
    load_seasons,
    normalize_identifier,
    resolve_historical_ids,
)
from wechat_group_stats.rooms import load_room_table
from wechat_group_stats.stats_cli import connect


def _write_csv(path: Path, columns: list[str], rows: list[dict[str, object]]) -> None:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)
    payload = ("\ufeff" + buffer.getvalue()).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_bytes(payload)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_decisions(path: Path) -> dict[str, tuple[str, str]]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        headers = [str(cell.value or "").strip() for cell in sheet[1]]
        try:
            source_column = headers.index("历史ID") + 1
            battle_column = headers.index("确认战网ID") + 1
        except ValueError as error:
            raise ValueError("确认工作簿必须包含“历史ID”和“确认战网ID”列") from error
        decisions: dict[str, tuple[str, str]] = {}
        for row in range(2, sheet.max_row + 1):
            source_id = str(sheet.cell(row, source_column).value or "").strip()
            raw_battle_id = str(sheet.cell(row, battle_column).value or "").strip()
            if not source_id:
                continue
            key = normalize_identifier(source_id)
            if key in decisions:
                raise ValueError(f"确认工作簿中历史ID重复：{source_id}")
            battle_id = extract_battle_id(raw_battle_id)
            if raw_battle_id and not battle_id:
                raise ValueError(f"{source_id} 的确认战网ID格式无效：{raw_battle_id}")
            decisions[key] = (source_id, battle_id)
        return decisions
    finally:
        workbook.close()


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="一次性固化赛季历史积分基线")
    result.add_argument("confirmations_xlsx", type=Path)
    result.add_argument("--season", default="S3")
    result.add_argument("--database", type=Path, default=DEFAULT_DB)
    result.add_argument("--rooms", type=Path, default=DEFAULT_ROOMS)
    result.add_argument("--aliases", type=Path, default=DEFAULT_ALIASES)
    result.add_argument("--seasons", type=Path, default=DEFAULT_SEASONS)
    result.add_argument("--legacy-workbook", type=Path, default=DEFAULT_LEGACY_WORKBOOK)
    result.add_argument("--history-confirmations", type=Path, default=DEFAULT_HISTORY_CONFIRMATIONS)
    result.add_argument("--output", type=Path, default=DEFAULT_HISTORICAL_BASELINE)
    result.add_argument(
        "--decisions-output",
        type=Path,
        default=DEFAULT_HISTORICAL_BASELINE.parent / "S3历史积分迁移决策.csv",
    )
    return result


def main() -> None:
    args = parser().parse_args()
    seasons = load_seasons(args.seasons)
    season = next((item for item in seasons if item.name == args.season), None)
    if season is None:
        raise ValueError(f"赛季不存在：{args.season}")
    decisions = _read_decisions(args.confirmations_xlsx)
    legacy = load_legacy_scores(args.legacy_workbook, (season,))
    season_scores = legacy.get(season.name, {})
    known = {normalize_identifier(source_id) for source_id in season_scores}
    unknown = sorted(source for key, (source, _) in decisions.items() if key not in known)
    if unknown:
        raise ValueError(f"确认表含有历史积分中不存在的ID：{'、'.join(unknown)}")

    aliases = load_aliases(args.aliases)
    connection = connect(args.database)
    try:
        indexes = [
            MemberIndex.from_database(connection, room.room_username, aliases)
            for room in load_room_table(args.rooms)
        ]
        resolutions, _ = resolve_historical_ids(
            {season.name: season_scores}, indexes, aliases, args.history_confirmations
        )
    finally:
        connection.close()

    for key, (source_id, battle_id) in decisions.items():
        resolutions[key] = HistoricalResolution(
            source_id=source_id,
            battle_id=battle_id,
            suggestions=(battle_id,) if battle_id else (),
            method="人工确认" if battle_id else "人工排除:已退群",
            confidence=1.0,
            seasons=(season.name,),
        )
    unresolved = [
        item.source_id
        for key, item in resolutions.items()
        if not item.resolved and key not in decisions
    ]
    if unresolved:
        raise ValueError(f"仍有未处理历史ID：{'、'.join(sorted(unresolved))}")

    totals = aggregate_legacy({season.name: season_scores}, resolutions)[season.name]
    baseline_rows = [
        {
            "赛季": season.name,
            "截止日期": (season.automatic_start - timedelta(days=1)).isoformat(),
            "战网ID": battle_id,
            "积分": item.points,
            "局数": item.games,
            "场均积分合计": item.average_points,
            "场均局数": item.average_games,
        }
        for battle_id, item in sorted(totals.items(), key=lambda row: (-row[1].points, row[0]))
    ]
    _write_csv(
        args.output,
        ["赛季", "截止日期", "战网ID", "积分", "局数", "场均积分合计", "场均局数"],
        baseline_rows,
    )
    _write_csv(
        args.decisions_output,
        ["赛季", "历史ID", "确认战网ID", "处理结果"],
        [
            {
                "赛季": season.name,
                "历史ID": source_id,
                "确认战网ID": battle_id,
                "处理结果": "计入" if battle_id else "不统计（已退群）",
            }
            for source_id, battle_id in sorted(
                decisions.values(), key=lambda value: normalize_identifier(value[0])
            )
        ],
    )

    previous = _load_confirmations(args.history_confirmations)
    confirmation_rows: list[dict[str, object]] = []
    for item in sorted(resolutions.values(), key=lambda value: normalize_identifier(value.source_id)):
        key = normalize_identifier(item.source_id)
        excluded = key in decisions and not decisions[key][1]
        manually_confirmed = key in decisions and bool(decisions[key][1])
        confirmation_rows.append(
            {
                "历史ID": item.source_id,
                "确认战网ID": (
                    decisions[key][1]
                    if manually_confirmed
                    else "" if excluded
                    else previous.get(key, "")
                ),
                "建议战网ID": " | ".join(item.suggestions),
                "匹配规则": item.method,
                "可信度": f"{item.confidence:.0%}",
                "出现赛季": "、".join(item.seasons),
                "状态": (
                    "不统计（已退群）"
                    if excluded
                    else "已确认" if manually_confirmed or item.method == "人工确认"
                    else "自动唯一"
                ),
            }
        )
    confirmation_warning = ""
    try:
        _write_csv(args.history_confirmations, CONFIRMATION_COLUMNS, confirmation_rows)
    except PermissionError:
        confirmation_warning = (
            f"\n警告：{args.history_confirmations} 正被占用，未更新审计状态；"
            "固定基线和迁移决策文件不受影响。"
        )

    confirmed = sum(bool(value[1]) for value in decisions.values())
    excluded = len(decisions) - confirmed
    print(
        f"已固化 {season.name}：{len(totals)} 个战网ID；"
        f"本次人工确认 {confirmed} 项，排除退群 {excluded} 项。"
        f"{confirmation_warning}"
    )


if __name__ == "__main__":
    main()
