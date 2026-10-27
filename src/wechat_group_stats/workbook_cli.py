from __future__ import annotations

import argparse
import errno
import json
import math
import os
import sys
import time
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

from .points import ANALYSIS_SCHEMA_VERSION, _identity_lookup_key, extract_battle_id


COLORS = {
    "navy": "123047",
    "teal": "0F766E",
    "teal_light": "CCFBF1",
    "blue_light": "DBEAFE",
    "text": "17202A",
    "muted": "5F6B76",
    "line": "D8E1E8",
    "white": "FFFFFF",
    "green": "DCFCE7",
    "green_text": "166534",
    "yellow": "FEF3C7",
    "yellow_text": "92400E",
    "orange": "FFEDD5",
    "orange_text": "9A3412",
    "red": "FEE2E2",
    "red_text": "991B1B",
    "gray": "F3F4F6",
}
DUPLICATE_GAME_PALETTE = (
    "E0E7FF",
    "FCE7F3",
    "EDE9FE",
    "CFFAFE",
    "FEF3C7",
    "DCFCE7",
    "FFEDD5",
    "DBEAFE",
)
THIN_SIDE = Side(style="thin", color=COLORS["line"])
MAX_EXCEL_ROWS = 1_048_576
MAX_CELL_TEXT = 32_767


class ContractError(ValueError):
    pass


def _actual_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _require_mapping(value: Any, location: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ContractError(
            f"分析 JSON 契约错误：{location} 应为 object，实际为 {_actual_type(value)}"
        )
    return value


def _require_array(value: Any, location: str) -> list[Any]:
    if not isinstance(value, list):
        raise ContractError(
            f"分析 JSON 契约错误：{location} 应为 array，实际为 {_actual_type(value)}"
        )
    return value


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _require_type(value: Any, expected: str, location: str) -> None:
    valid = {
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "number": _is_number(value),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
    }.get(expected, False)
    if not valid:
        raise ContractError(
            f"分析 JSON 契约错误：{location} 应为 {expected}，实际为 {_actual_type(value)}"
        )


def _require_fields(
    row: Any,
    location: str,
    fields: Mapping[str, str],
) -> Mapping[str, Any]:
    value = _require_mapping(row, location)
    for field, expected in fields.items():
        if field not in value:
            raise ContractError(f"分析 JSON 契约错误：缺少 {location}.{field}")
        field_value = value[field]
        if expected.endswith("|null") and field_value is None:
            continue
        _require_type(field_value, expected.removesuffix("|null"), f"{location}.{field}")
    return value


def _require_rows(rows: Any, location: str, fields: Mapping[str, str]) -> list[Any]:
    values = _require_array(rows, location)
    for index, row in enumerate(values):
        _require_fields(row, f"{location}[{index}]", fields)
    return values


def _require_message(message: Any, location: str) -> None:
    if message is None:
        return
    _require_fields(
        message,
        location,
        {
            "message_key": "string",
            "sender_room_nickname": "string",
            "content": "string",
            "created_at": "number",
        },
    )


def _require_matrix(matrix: Any, location: str, expected_tail: list[str]) -> Mapping[str, Any]:
    value = _require_fields(matrix, location, {"columns": "array", "rows": "array"})
    columns = value["columns"]
    if len(columns) < 3 or any(not isinstance(column, str) for column in columns):
        raise ContractError(f"分析 JSON 契约错误：{location}.columns 必须至少包含 3 个字符串列")
    if len(set(columns)) != len(columns):
        raise ContractError(f"分析 JSON 契约错误：{location}.columns 中存在重名列")
    if columns[0] != "群昵称" or columns[-len(expected_tail) :] != expected_tail:
        raise ContractError(
            f"分析 JSON 契约错误：{location}.columns 应以“群昵称”开始并以"
            f"“{'、'.join(expected_tail)}”结束，实际为 {columns}"
        )
    for index, row in enumerate(value["rows"]):
        item = _require_mapping(row, f"{location}.rows[{index}]")
        _require_type(item.get("member_username"), "string", f"{location}.rows[{index}].member_username")
        for column in columns:
            if column not in item:
                raise ContractError(f"分析 JSON 契约错误：缺少 {location}.rows[{index}].{column}")
            cell_value = item[column]
            if column == "群昵称":
                _require_type(cell_value, "string", f"{location}.rows[{index}].{column}")
            elif cell_value is not None:
                _require_type(cell_value, "number", f"{location}.rows[{index}].{column}")
        for column in expected_tail:
            _require_type(item[column], "number", f"{location}.rows[{index}].{column}")
    return value


def assert_analysis_contract(payload: Any) -> Mapping[str, Any]:
    result = _require_mapping(payload, "result")
    version = result.get("analysis_schema_version")
    if version != ANALYSIS_SCHEMA_VERSION:
        raise ContractError(
            f"不支持的分析 JSON 版本：需要 {ANALYSIS_SCHEMA_VERSION}，实际为 {version!r}"
        )
    scalar_types = {
        "room_username": "string",
        "room_short_name": "string",
        "room_display_name": "string",
        "timezone": "string",
        "start": "string",
        "end": "string",
        "period_scope": "string",
        "trust_context": "boolean",
        "all_message_count": "number",
        "car_count": "number",
        "valid_message_count": "number",
        "pending_message_count": "number",
        "counted_member_count": "number",
        "total_points": "number",
    }
    for field, expected in scalar_types.items():
        if field not in result:
            raise ContractError(f"分析 JSON 契约错误：缺少 result.{field}")
        _require_type(result[field], expected, f"result.{field}")
    if result["period_scope"] not in {"all", "selected"}:
        raise ContractError(f"分析 JSON 契约错误：period_scope={result['period_scope']!r}")

    all_messages = _require_rows(
        result.get("all_messages"),
        "result.all_messages",
        {
            "message_key": "string",
            "sender_username": "string",
            "sender_room_nickname": "string",
            "sent_at": "string",
            "local_type": "number",
            "is_valid": "boolean",
            "invalid_reason": "string",
            "analysis_status": "string",
            "content": "string",
        },
    )
    car_table = _require_rows(
        result.get("car_table"),
        "result.car_table",
        {
            "car_number": "string",
            "sent_at": "string",
            "scoring_status": "string",
            "pending_ids": "array",
            "captain_id": "string",
            "captain_battle_id": "string",
            "relay_duration_seconds": "number|null",
            "relay_messages": "array",
            "score_messages": "array",
        },
    )
    for index, row in enumerate(car_table):
        pending_ids = row["pending_ids"]
        if not all(isinstance(value, str) and value for value in pending_ids):
            raise ContractError(
                f"分析 JSON 契约错误：result.car_table[{index}].pending_ids 必须为非空字符串数组"
            )
        expected_pending_status = f"待确认：{'、'.join(pending_ids)}"
        hold_reason = row.get("scoring_hold_reason", "")
        if not isinstance(hold_reason, str):
            raise ContractError("scoring_hold_reason 必须为字符串")
        if hold_reason:
            expected_pending_status = f"待确认：{hold_reason}"
        valid_statuses = (
            {expected_pending_status}
            if pending_ids
            else {"已记分", "已记分（X名次作废）"}
        )
        if row["scoring_status"] not in valid_statuses:
            raise ContractError(
                f"分析 JSON 契约错误：result.car_table[{index}].scoring_status="
                f"{row['scoring_status']!r}"
            )
        if "final_message" not in row:
            raise ContractError(f"分析 JSON 契约错误：缺少 result.car_table[{index}].final_message")
        _require_message(row["final_message"], f"result.car_table[{index}].final_message")
        for message_index, message in enumerate(row["relay_messages"]):
            _require_message(
                message,
                f"result.car_table[{index}].relay_messages[{message_index}]",
            )
        for message_index, message in enumerate(row["score_messages"]):
            _require_message(
                message,
                f"result.car_table[{index}].score_messages[{message_index}]",
            )

    rank_table = _require_matrix(result.get("rank_table"), "result.rank_table", ["局数", "平均名次"])
    points_table = _require_matrix(result.get("points_table"), "result.points_table", ["局数", "合计"])
    if rank_table["columns"][1:-2] != points_table["columns"][1:-2]:
        raise ContractError("分析 JSON 契约错误：名次表和积分表的车次列不一致")
    car_columns = [row["car_number"] for row in car_table]
    if rank_table["columns"][1:-2] != car_columns:
        raise ContractError("分析 JSON 契约错误：名次/积分表车次列与车次表不一致")
    if result["all_message_count"] != len(all_messages):
        raise ContractError("分析 JSON 契约错误：all_message_count 与全部消息行数不一致")
    if result["car_count"] != len(car_table):
        raise ContractError("分析 JSON 契约错误：car_count 与车次表行数不一致")
    if result["counted_member_count"] != len(points_table["rows"]):
        raise ContractError("分析 JSON 契约错误：counted_member_count 与积分表人数不一致")
    calculated_total = sum(row["合计"] for row in points_table["rows"])
    if result["total_points"] != calculated_total:
        raise ContractError("分析 JSON 契约错误：total_points 与积分表合计不一致")

    _require_rows(
        result.get("pending_matches"),
        "result.pending_matches",
        {
            "car_number": "string",
            "message_key": "string",
            "sender_room_nickname": "string",
            "sent_at": "string",
            "template_type": "string",
            "input_id": "string",
            "base_suggestion": "string",
            "suggested_room_nickname": "string",
            "suggested_member_username": "string",
            "match_method": "string",
            "match_methods": "string",
            "match_rule_details": "string",
            "confidence": "number",
            "confidence_level": "string",
            "context_evidence": "string",
            "candidates": "string",
            "rank": "number",
            "points_if_confirmed": "number",
            "confirmation_status": "string",
        },
    )
    _require_rows(
        result.get("auto_confirmed_matches"),
        "result.auto_confirmed_matches",
        {
            "car_number": "string",
            "message_key": "string",
            "sender_room_nickname": "string",
            "sent_at": "string",
            "template_type": "string",
            "input_id": "string",
            "suggested_room_nickname": "string",
            "suggested_member_username": "string",
            "match_method": "string",
            "match_methods": "string",
            "match_rule_details": "string",
            "confidence": "number",
            "confidence_level": "string",
            "base_suggestion": "string",
            "context_evidence": "string",
            "rank": "number",
            "points": "number",
            "confirmation_status": "string",
        },
    )
    _require_rows(
        result.get("used_aliases"),
        "result.used_aliases",
        {"template_id": "string", "room_nickname_id": "string", "battle_id": "string"},
    )
    return result


def _fill(color: str) -> PatternFill:
    return PatternFill(fill_type="solid", fgColor=COLORS[color])


def _solid_fill(color: str) -> PatternFill:
    return PatternFill(fill_type="solid", fgColor=color)


def duplicate_game_colors(points_matrix: Mapping[str, Any]) -> dict[str, str]:
    """Assign one pastel color to every group of identical scored cars.

    The participant identity is part of the signature. Otherwise every weekday
    game would look identical merely because its numeric scores are always 8–1.
    """
    game_columns = points_matrix["columns"][1:-2]
    signatures: dict[tuple[tuple[str, int | float], ...], list[str]] = {}
    for column in game_columns:
        signature = tuple(
            sorted(
                (str(row["群昵称"]), row[column])
                for row in points_matrix["rows"]
                if row[column] is not None
            )
        )
        if signature:
            signatures.setdefault(signature, []).append(column)

    result: dict[str, str] = {}
    duplicate_groups = [columns for columns in signatures.values() if len(columns) > 1]
    duplicate_groups.sort(key=lambda columns: game_columns.index(columns[0]))
    for index, columns in enumerate(duplicate_groups):
        color = DUPLICATE_GAME_PALETTE[index % len(DUPLICATE_GAME_PALETTE)]
        for column in columns:
            result[column] = color
    return result


def _safe_text(value: str) -> str:
    cleaned = ILLEGAL_CHARACTERS_RE.sub("", value)
    if len(cleaned) > MAX_CELL_TEXT:
        return cleaned[: MAX_CELL_TEXT - 8] + "…[截断]"
    return cleaned


def _set_cell(cell: Any, value: Any) -> None:
    if isinstance(value, str):
        value = _safe_text(value)
    cell.value = value
    # User messages may legitimately start with '='. They are data, never formulas.
    if isinstance(value, str) and value.startswith("="):
        cell.data_type = "s"


def _parse_datetime(value: str) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _as_text_id(value: Any) -> str:
    return f"msg-{value}" if value not in (None, "") else ""


def _format_message(message: Mapping[str, Any] | None) -> str:
    if not message:
        return ""
    return "\n".join(
        [
            _as_text_id(message["message_key"]),
            str(message["sender_room_nickname"]),
            str(message["content"]),
        ]
    )


def _style_base(sheet: Any) -> None:
    sheet.sheet_view.showGridLines = False
    sheet.freeze_panes = "A5"


def _add_title(sheet: Any, title: str, subtitle: str, column_count: int) -> None:
    last_column = get_column_letter(max(1, column_count))
    sheet.merge_cells(f"A1:{last_column}1")
    _set_cell(sheet["A1"], title)
    sheet["A1"].fill = _fill("navy")
    sheet["A1"].font = Font(bold=True, color=COLORS["white"], size=16)
    sheet["A1"].alignment = Alignment(vertical="center")
    sheet.row_dimensions[1].height = 32
    sheet.merge_cells(f"A2:{last_column}2")
    _set_cell(sheet["A2"], subtitle)
    sheet["A2"].fill = _fill("blue_light")
    sheet["A2"].font = Font(color=COLORS["muted"], size=10)
    sheet["A2"].alignment = Alignment(wrap_text=True, vertical="center")
    sheet.row_dimensions[2].height = 30


def _write_tabular_sheet(
    workbook: Workbook,
    *,
    name: str,
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[Any]],
    widths: list[float],
    table_name: str,
) -> Any:
    if len(rows) + 4 > MAX_EXCEL_ROWS:
        raise ValueError(f"{name} 超过 Excel 最大行数：{len(rows)}")
    sheet = workbook.create_sheet(name)
    _style_base(sheet)
    _add_title(sheet, title, subtitle, len(headers))
    for column_index, header in enumerate(headers, start=1):
        cell = sheet.cell(4, column_index)
        _set_cell(cell, header)
        cell.fill = _fill("teal")
        cell.font = Font(bold=True, color=COLORS["white"])
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(bottom=Side(style="thin", color=COLORS["teal"]))
    sheet.row_dimensions[4].height = 28
    if rows:
        for row_index, row in enumerate(rows, start=5):
            for column_index, value in enumerate(row, start=1):
                cell = sheet.cell(row_index, column_index)
                _set_cell(cell, value)
                cell.font = Font(color=COLORS["text"], size=10)
                cell.alignment = Alignment(vertical="top")
                cell.border = Border(bottom=THIN_SIDE)
        last_column = get_column_letter(len(headers))
        table = Table(displayName=table_name, ref=f"A4:{last_column}{4 + len(rows)}")
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=True,
            showColumnStripes=False,
        )
        sheet.add_table(table)
    else:
        _set_cell(sheet["A5"], "暂无记录")
        sheet["A5"].fill = _fill("gray")
        sheet["A5"].font = Font(italic=True, color=COLORS["muted"])
    for column_index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(column_index)].width = width
    return sheet


def _build_matrix_sheet(
    workbook: Workbook,
    *,
    name: str,
    matrix: Mapping[str, Any],
    is_points: bool,
    title: str | None = None,
    subtitle: str | None = None,
    table_name: str | None = None,
    duplicate_colors: Mapping[str, str] | None = None,
) -> Any:
    game_columns = matrix["columns"][1:-2]
    trailing = matrix["columns"][-2:]
    headers = ["战网ID/群昵称", "微信ID", *game_columns, *trailing]
    rows = [
        [
            row["群昵称"],
            row["member_username"],
            *(row[column] for column in game_columns),
            *(row[column] for column in trailing),
        ]
        for row in matrix["rows"]
    ]
    duplicate_colors = duplicate_colors or {}
    resolved_subtitle = subtitle or (
        "周末同一行两人的原始分相加，作为两人的本局积分；工作日按名次直接换算。"
        if is_points
        else "周末模板中的 1–8 分换算为 8–1 名；每一列是一局有效记录。"
    )
    if duplicate_colors:
        resolved_subtitle += " 积分完全相同（含玩家身份）的车次列使用同色标识。"
    sheet = _write_tabular_sheet(
        workbook,
        name=name,
        title=title or name,
        subtitle=resolved_subtitle,
        headers=headers,
        rows=rows,
        widths=[30, 24, *(16 for _ in game_columns), 10, 12],
        table_name=table_name or ("PointsTable" if is_points else "RanksTable"),
    )
    if rows:
        last_row = 4 + len(rows)
        for row_index in range(5, last_row + 1):
            for column_index in range(3, len(headers) + 1):
                sheet.cell(row_index, column_index).number_format = (
                    "0.00" if not is_points and column_index == len(headers) else "0"
                )
        sheet.freeze_panes = "C5"
    last_row = max(4, 4 + len(rows))
    for column_offset, game_column in enumerate(game_columns, start=3):
        color = duplicate_colors.get(game_column)
        if not color:
            continue
        for row_index in range(4, last_row + 1):
            sheet.cell(row_index, column_offset).fill = _solid_fill(color)
        sheet.cell(4, column_offset).font = Font(bold=True, color=COLORS["text"])
    return sheet


def _build_overview(workbook: Workbook, result: Mapping[str, Any]) -> None:
    sheet = workbook.active
    sheet.title = "概览"
    sheet.sheet_view.showGridLines = False
    sheet.merge_cells("A1:H1")
    _set_cell(
        sheet["A1"],
        f"{result['room_display_name']} 积分统计"
        if result["room_display_name"]
        else "炉石萌友小酒馆积分统计",
    )
    sheet["A1"].fill = _fill("navy")
    sheet["A1"].font = Font(bold=True, color=COLORS["white"], size=18)
    sheet["A1"].alignment = Alignment(vertical="center")
    sheet.row_dimensions[1].height = 36
    sheet.merge_cells("A2:H2")
    scope = "全部历史" if result["period_scope"] == "all" else "所选时段"
    mode = "Trust（接受中高可信度）" if result["trust_context"] else "严格"
    _set_cell(
        sheet["A2"],
        f"统计区间：{scope}（{result['start']} — {result['end']}，{result['timezone']}）；匹配模式：{mode}",
    )
    sheet["A2"].fill = _fill("blue_light")
    sheet["A2"].font = Font(color=COLORS["muted"])
    metrics = [
        ("车次", len(result["car_table"])),
        ("已记分车次", sum(row["scoring_status"].startswith("已记分") for row in result["car_table"])),
        ("待确认车次", sum(row["scoring_status"].startswith("待确认") for row in result["car_table"])),
        ("人数", len(result["points_table"]["rows"])),
        ("总积分", result["total_points"]),
    ]
    _set_cell(sheet["A4"], "指标")
    _set_cell(sheet["B4"], "数量")
    for cell in sheet[4][0:2]:
        cell.fill = _fill("teal")
        cell.font = Font(bold=True, color=COLORS["white"])
    for row_index, (label, value) in enumerate(metrics, start=5):
        _set_cell(sheet.cell(row_index, 1), label)
        _set_cell(sheet.cell(row_index, 2), value)
        sheet.cell(row_index, 1).fill = _fill("teal_light")
        sheet.cell(row_index, 1).font = Font(bold=True, color=COLORS["text"])
        sheet.cell(row_index, 2).font = Font(bold=True, color=COLORS["navy"], size=14)
        for column_index in (1, 2):
            sheet.cell(row_index, column_index).border = Border(bottom=THIN_SIDE)
    sheet.merge_cells("D4:H4")
    _set_cell(sheet["D4"], "计分与质量控制规则")
    sheet["D4"].fill = _fill("teal")
    sheet["D4"].font = Font(bold=True, color=COLORS["white"])
    rules = [
        "1. 包含 @萌友小鹿机器人 或 @隐蔽之裤#566925 的完整模板才进入候选。",
        "2. 已撤回消息不计分；统计始终读取消息当前有效状态。",
        "3. 同一参与者集合在十分钟内重复时，只保留最后一条。",
        (
            "4. Trust 模式：精确/别名匹配，以及可归属到具体成员且可信度不低于 75% 的上下文或模糊匹配正式计分。"
            if result["trust_context"]
            else "4. 严格模式：只有群昵称 # 前 ID 精确匹配或别名表命中才正式计分。"
        ),
        "5. 周末：1–8 分映射为 8–1 名；同行两人的分相加为两人本局积分。",
        "6. 工作日：第一至第八名直接获得 8–1 分，不叠加。",
    ]
    for row_index, rule in enumerate(rules, start=5):
        sheet.merge_cells(start_row=row_index, start_column=4, end_row=row_index, end_column=8)
        cell = sheet.cell(row_index, 4)
        _set_cell(cell, rule)
        cell.fill = PatternFill(fill_type="solid", fgColor="F8FAFC")
        cell.font = Font(color=COLORS["text"])
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        cell.border = Border(bottom=THIN_SIDE)
        sheet.row_dimensions[row_index].height = 28
    for column, width in {"A": 22, "B": 14, "C": 4, "D": 18, "E": 18, "F": 18, "G": 18, "H": 18}.items():
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = "A3"


def build_room_workbook(result: Mapping[str, Any]) -> Workbook:
    sheet_names = [
        "概览", "全部消息", "车次表", "名次表", "积分表", "待确认",
        *(["自动确认"] if result["trust_context"] else []),
        "使用到的别名记录",
    ]
    render_index = 0

    def rendering(name: str) -> None:
        nonlocal render_index
        render_index += 1
        print(
            f"[Workbook {render_index}/{len(sheet_names)}] Rendering {name}...",
            file=sys.stderr,
        )

    duplicate_colors = duplicate_game_colors(result["points_table"])
    workbook = Workbook()
    rendering("概览")
    _build_overview(workbook, result)
    all_message_rows = [
        [
            _as_text_id(row["message_key"]),
            row["sender_username"],
            row["sender_room_nickname"],
            _parse_datetime(row["sent_at"]),
            row["local_type"],
            "有效" if row["is_valid"] else "无效",
            row["invalid_reason"],
            row["analysis_status"],
            row["content"],
        ]
        for row in result["all_messages"]
    ]
    rendering("全部消息")
    all_sheet = _write_tabular_sheet(
        workbook,
        name="全部消息",
        title="全部群消息",
        subtitle="统计时段内采集到的全部群消息。分析状态用于区分积分终稿、待确认、过程模板、接龙、撤回和普通消息。",
        headers=["消息ID", "发送者wxid", "发送者群昵称", "发送时间", "消息类型", "当前有效", "无效原因", "分析状态", "消息内容"],
        rows=all_message_rows,
        widths=[24, 25, 30, 20, 12, 12, 18, 24, 90],
        table_name="AllMessagesTable",
    )
    if all_message_rows:
        for row_index in range(5, 5 + len(all_message_rows)):
            all_sheet.cell(row_index, 4).number_format = "yyyy-mm-dd hh:mm:ss"
            all_sheet.cell(row_index, 9).alignment = Alignment(wrap_text=True, vertical="top")
        all_sheet.freeze_panes = "D5"

    max_relay = max((len(row["relay_messages"]) for row in result["car_table"]), default=0)
    max_scores = max((len(row["score_messages"]) for row in result["car_table"]), default=0)
    relay_headers = [f"接龙消息{index:02d}" for index in range(1, max_relay + 1)]
    score_headers = [f"登分消息{index:02d}" for index in range(1, max_scores + 1)]
    car_headers = [
        "车次ID", "日期", "时间", "积分状态", "队长ID", "队长战网ID", "接龙时长", "最终登记消息",
        *relay_headers, *score_headers,
    ]
    car_rows = []
    for row in result["car_table"]:
        sent_at = _parse_datetime(row["sent_at"])
        car_rows.append(
            [
                row["car_number"], sent_at, sent_at, row["scoring_status"], row["captain_id"],
                row["captain_battle_id"],
                None if row["relay_duration_seconds"] is None else row["relay_duration_seconds"] / 86_400,
                _format_message(row["final_message"]),
                *(_format_message(row["relay_messages"][index]) if index < len(row["relay_messages"]) else "" for index in range(max_relay)),
                *(_format_message(row["score_messages"][index]) if index < len(row["score_messages"]) else "" for index in range(max_scores)),
            ]
        )
    rendering("车次表")
    car_sheet = _write_tabular_sheet(
        workbook,
        name="车次表",
        title="车次与相关消息（一车一行）",
        subtitle="队长优先取登记中明确写出的队长，缺失时取接龙第1人，无接龙则待确认；待确认状态列出未确认ID，已确认玩家先登记。该车全部接龙和登分过程按时间展开。",
        headers=car_headers,
        rows=car_rows,
        widths=[24, 13, 11, 30, 24, 26, 12, 52, *(52 for _ in relay_headers), *(52 for _ in score_headers)],
        table_name="CarMessagesTable",
    )
    if car_rows:
        for row_index, source in enumerate(result["car_table"], start=5):
            car_sheet.cell(row_index, 2).number_format = "yyyy-mm-dd"
            car_sheet.cell(row_index, 3).number_format = "hh:mm:ss"
            car_sheet.cell(row_index, 4).alignment = Alignment(wrap_text=True, vertical="top")
            car_sheet.cell(row_index, 7).number_format = "[h]:mm:ss"
            fill_name = "green" if source["scoring_status"].startswith("已记分") else "yellow"
            font_color = COLORS["green_text"] if fill_name == "green" else COLORS["yellow_text"]
            for column_index in range(1, len(car_headers) + 1):
                cell = car_sheet.cell(row_index, column_index)
                cell.fill = _fill(fill_name)
                cell.font = Font(color=font_color, bold=column_index <= 7)
                if column_index >= 8:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
            duplicate_color = duplicate_colors.get(source["car_number"])
            if duplicate_color:
                car_sheet.cell(row_index, 1).fill = _solid_fill(duplicate_color)
                car_sheet.cell(row_index, 1).font = Font(bold=True, color=COLORS["text"])
            car_sheet.row_dimensions[row_index].height = 120
        car_sheet.freeze_panes = "H5"

    rendering("名次表")
    _build_matrix_sheet(
        workbook,
        name="名次表",
        matrix=result["rank_table"],
        is_points=False,
        duplicate_colors=duplicate_colors,
    )
    rendering("积分表")
    _build_matrix_sheet(
        workbook,
        name="积分表",
        matrix=result["points_table"],
        is_points=True,
        duplicate_colors=duplicate_colors,
    )

    pending_rows = [
        [
            row["car_number"], _as_text_id(row["message_key"]), row["sender_room_nickname"],
            _parse_datetime(row["sent_at"]), row["template_type"], row["input_id"],
            row["base_suggestion"], row["suggested_room_nickname"], row["suggested_member_username"],
            row["match_method"], row["match_methods"], row["match_rule_details"], row["confidence"],
            row["confidence_level"], row["context_evidence"], row["candidates"], row["rank"],
            row["points_if_confirmed"], row["confirmation_status"], "",
            (
                f"uv run wechat-stats confirm {result['room_username']} \"{row['input_id']}\" "
                f"\"{row['suggested_room_nickname']}\""
                if row["suggested_room_nickname"]
                else ""
            ),
        ]
        for row in result["pending_matches"]
    ]
    rendering("待确认")
    pending_sheet = _write_tabular_sheet(
        workbook,
        name="待确认",
        title="待确认匹配",
        subtitle=(
            "Trust 模式已接受中、高可信度匹配；本表仅保留低可信度或未匹配项。"
            if result["trust_context"]
            else "严格模式下非精确/非别名匹配不会进入正式计分。"
        ),
        headers=[
            "车次号", "消息ID", "发送者群昵称", "发送时间", "模板", "模板ID", "基础匹配群昵称",
            "上下文建议群昵称", "建议wxid", "最终采用规则", "全部命中规则", "规则明细", "可信度", "可信等级",
            "上下文证据", "其他候选", "名次", "确认后积分", "状态", "人工确认群昵称", "确认命令",
        ],
        rows=pending_rows,
        widths=[12, 24, 28, 20, 20, 22, 32, 32, 24, 24, 38, 70, 10, 12, 65, 45, 9, 12, 12, 32, 75],
        table_name="PendingMatchesTable",
    )
    if pending_rows:
        for row_index, source in enumerate(result["pending_matches"], start=5):
            pending_sheet.cell(row_index, 4).number_format = "yyyy-mm-dd hh:mm:ss"
            pending_sheet.cell(row_index, 13).number_format = "0%"
            color_names = {
                "高": ("green", "green_text"),
                "中": ("yellow", "yellow_text"),
                "未匹配": ("red", "red_text"),
            }
            fill_name, font_name = color_names.get(source["confidence_level"], ("orange", "orange_text"))
            for column_index in range(1, 22):
                cell = pending_sheet.cell(row_index, column_index)
                cell.fill = _fill(fill_name)
                cell.font = Font(color=COLORS[font_name])
                if column_index >= 11:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
        pending_sheet.freeze_panes = "G5"

    if result["trust_context"]:
        rendering("自动确认")
        auto_rows = [
            [
                row["car_number"], _as_text_id(row["message_key"]), row["sender_room_nickname"],
                _parse_datetime(row["sent_at"]), row["template_type"], row["input_id"],
                row["suggested_room_nickname"], row["suggested_member_username"], row["match_method"],
                row["match_methods"], row["match_rule_details"], row["confidence"], row["confidence_level"],
                row["base_suggestion"], row["context_evidence"], row["rank"], row["points"],
                row["confirmation_status"],
                f"uv run wechat-stats confirm {result['room_username']} \"{row['input_id']}\" \"{row['suggested_room_nickname']}\"",
            ]
            for row in result["auto_confirmed_matches"]
        ]
        auto_sheet = _write_tabular_sheet(
            workbook,
            name="自动确认",
            title="Trust 自动确认记录",
            subtitle="仅列出 Trust 模式已计分、但尚未通过精确群昵称ID或别名表确认的匹配。",
            headers=[
                "车次号", "消息ID", "发送者群昵称", "发送时间", "模板", "模板ID", "匹配战网ID/群昵称",
                "匹配wxid", "最终采用规则", "全部命中规则", "规则明细", "可信度", "可信等级",
                "基础匹配", "上下文证据", "名次", "积分", "状态", "转为人工别名命令",
            ],
            rows=auto_rows,
            widths=[12, 24, 28, 20, 20, 22, 34, 24, 24, 42, 75, 10, 12, 32, 65, 9, 10, 16, 80],
            table_name="AutoConfirmedMatchesTable",
        )
        if auto_rows:
            for row_index, source in enumerate(result["auto_confirmed_matches"], start=5):
                auto_sheet.cell(row_index, 4).number_format = "yyyy-mm-dd hh:mm:ss"
                auto_sheet.cell(row_index, 12).number_format = "0%"
                fill_name = "green" if source["confidence_level"] == "高" else "yellow"
                font_name = "green_text" if fill_name == "green" else "yellow_text"
                for column_index in range(1, 20):
                    cell = auto_sheet.cell(row_index, column_index)
                    cell.fill = _fill(fill_name)
                    cell.font = Font(color=COLORS[font_name])
                    if column_index >= 10:
                        cell.alignment = Alignment(wrap_text=True, vertical="top")
            auto_sheet.freeze_panes = "G5"

    alias_rows = [
        [row["template_id"], row["room_nickname_id"], row["battle_id"]]
        for row in result["used_aliases"]
    ]
    rendering("使用到的别名记录")
    _write_tabular_sheet(
        workbook,
        name="使用到的别名记录",
        title="本次统计使用到的别名记录",
        subtitle="仅展示本次有效计分中实际使用的别名；完整配置位于 config/积分别名表.csv。",
        headers=["模板中ID", "群昵称ID", "战网ID"],
        rows=alias_rows,
        widths=[32, 32, 40],
        table_name="PlayerAliasesTable",
    )
    return workbook


def combine_results(results: Iterable[Mapping[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    result_list = list(results)
    rank_columns: list[str] = []
    points_columns: list[str] = []
    rank_values: dict[str, dict[str, Any]] = {}
    points_values: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    display_names: dict[str, str] = {}

    for result in result_list:
        shorthand = result["room_short_name"] or result["room_username"]
        prefix = f"{shorthand}群" if shorthand.isdigit() else shorthand
        rank_games = result["rank_table"]["columns"][1:-2]
        point_games = result["points_table"]["columns"][1:-2]
        room_rank_columns = [f"{prefix}-{column}" for column in rank_games]
        room_point_columns = [f"{prefix}-{column}" for column in point_games]
        if set(rank_columns).intersection(room_rank_columns) or set(points_columns).intersection(room_point_columns):
            raise ContractError(f"跨群汇总列名冲突：{prefix}")
        rank_columns.extend(room_rank_columns)
        points_columns.extend(room_point_columns)

        for source, target, original_columns, combined_columns in (
            (result["rank_table"], rank_values, rank_games, room_rank_columns),
            (result["points_table"], points_values, point_games, room_point_columns),
        ):
            for row in source["rows"]:
                display_name = row["群昵称"]
                battle_id = extract_battle_id(display_name)
                identity = (
                    f"battle:{_identity_lookup_key(battle_id)}"
                    if battle_id else f"name:{display_name}"
                )
                display_names.setdefault(identity, display_name)
                if identity not in order:
                    order.append(identity)
                aggregate = target.setdefault(
                    identity,
                    {"member_usernames": set(), "values": {}},
                )
                aggregate["member_usernames"].update(
                    item.strip() for item in row["member_username"].split("|") if item.strip()
                )
                for original, combined in zip(original_columns, combined_columns, strict=True):
                    value = row[original]
                    if value is None:
                        continue
                    previous = aggregate["values"].get(combined)
                    if previous is not None and previous != value:
                        raise ContractError(f"同一战网ID在同一车次存在冲突：{display_name} / {combined}")
                    aggregate["values"][combined] = value

    def matrix(
        values: Mapping[str, Mapping[str, Any]],
        columns: list[str],
        *,
        points: bool,
    ) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        for identity in order:
            if identity not in values:
                continue
            aggregate = values[identity]
            present = [aggregate["values"].get(column) for column in columns]
            present = [value for value in present if value is not None]
            row: dict[str, Any] = {
                "群昵称": display_names[identity],
                "member_username": " | ".join(sorted(aggregate["member_usernames"])),
                **{column: aggregate["values"].get(column) for column in columns},
                "局数": len(present),
            }
            if points:
                row["合计"] = sum(present)
            else:
                row["平均名次"] = round(sum(present) / len(present), 2) if present else 0
            rows.append(row)
        return {
            "columns": ["群昵称", *columns, "局数", "合计" if points else "平均名次"],
            "rows": rows,
        }

    return matrix(rank_values, rank_columns, points=False), matrix(points_values, points_columns, points=True)


def build_combined_workbook(results: Iterable[Mapping[str, Any]]) -> Workbook:
    result_list = list(results)
    rank_table, points_table = combine_results(result_list)
    workbook = Workbook()
    workbook.remove(workbook.active)
    duplicate_colors = duplicate_game_colors(points_table)
    room_labels = "、".join(
        f"{result['room_short_name']}群" if result["room_short_name"].isdigit() else result["room_display_name"]
        for result in result_list
    )
    print("[Workbook 1/2] Rendering 名次汇总...", file=sys.stderr)
    _build_matrix_sheet(
        workbook,
        name="名次汇总",
        matrix=rank_table,
        is_points=False,
        title="跨群名次汇总",
        subtitle=f"汇总范围：{room_labels}。列名前带群简称；同一战网ID跨群合并。",
        table_name="CombinedRanksTable",
        duplicate_colors=duplicate_colors,
    )
    print("[Workbook 2/2] Rendering 积分汇总...", file=sys.stderr)
    _build_matrix_sheet(
        workbook,
        name="积分汇总",
        matrix=points_table,
        is_points=True,
        title="跨群积分汇总",
        subtitle=f"汇总范围：{room_labels}。仅汇总各群已经正式计分的记录。",
        table_name="CombinedPointsTable",
        duplicate_colors=duplicate_colors,
    )
    return workbook


def _is_locked_output_error(error: OSError, output_path: Path) -> bool:
    return output_path.exists() and (
        isinstance(error, PermissionError)
        or getattr(error, "winerror", None) in {5, 32}
        or error.errno in {errno.EACCES, errno.EPERM}
    )


def _replace_when_output_is_available(temporary: Path, output_path: Path) -> None:
    attempts = 0
    while True:
        try:
            os.replace(temporary, output_path)
            if attempts:
                print("[Workbook] 检测到工作簿已关闭，继续完成导出。", file=sys.stderr, flush=True)
            return
        except OSError as error:
            if not _is_locked_output_error(error, output_path):
                raise
            attempts += 1
            print(
                f"[Workbook] 目标工作簿正在被 Excel 占用，请关闭：{output_path} "
                f"（第 {attempts} 次重试，1 秒后继续；Ctrl+C 可取消）",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(1)


def _save_and_verify(workbook: Workbook, output_path: Path, expected_sheets: list[str]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(f".{output_path.name}.{uuid.uuid4().hex}.tmp.xlsx")
    try:
        print("[Workbook] Writing xlsx file...", file=sys.stderr)
        workbook.save(temporary)
        print("[Workbook] Verifying workbook...", file=sys.stderr)
        checked = load_workbook(temporary, read_only=True, data_only=False)
        try:
            if checked.sheetnames != expected_sheets:
                raise RuntimeError(
                    f"工作簿校验失败：Sheet 应为 {expected_sheets}，实际为 {checked.sheetnames}"
                )
        finally:
            checked.close()
        print("[Workbook] Workbook verification passed.", file=sys.stderr)
        _replace_when_output_is_available(temporary, output_path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _load_analysis(path: Path) -> Mapping[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return assert_analysis_contract(json.load(handle))


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Build portable points workbooks")
    subparsers = root.add_subparsers(dest="command", required=True)
    room = subparsers.add_parser("room", help="Build one room workbook")
    room.add_argument("analysis", type=Path)
    room.add_argument("output", type=Path)
    combined = subparsers.add_parser("combined", help="Build cross-room rank/points workbook")
    combined.add_argument("output", type=Path)
    combined.add_argument("analyses", type=Path, nargs="+")
    return root


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    args = parser().parse_args()
    try:
        if args.command == "room":
            result = _load_analysis(args.analysis)
            print(
                f"[Workbook] 已读取 {result['all_message_count']} 条消息、{result['car_count']} 个车次。",
                file=sys.stderr,
            )
            workbook = build_room_workbook(result)
            expected = [
                "概览", "全部消息", "车次表", "名次表", "积分表", "待确认",
                *(["自动确认"] if result["trust_context"] else []),
                "使用到的别名记录",
            ]
            _save_and_verify(workbook, args.output, expected)
        else:
            results = [_load_analysis(path) for path in args.analyses]
            if not results:
                raise ValueError("至少需要一个群的分析文件")
            workbook = build_combined_workbook(results)
            expected = ["名次汇总", "积分汇总"]
            _save_and_verify(workbook, args.output, expected)
        print(f"[Workbook] 已生成并验证：{args.output}", file=sys.stderr)
        print(json.dumps({"output": str(args.output), "sheets": expected}, ensure_ascii=False))
    except KeyboardInterrupt:
        print("\n[Workbook] 已取消等待，未覆盖原工作簿。", file=sys.stderr)
        raise SystemExit(130) from None
    except (ContractError, OSError, ValueError, RuntimeError) as error:
        print(f"工作簿生成失败：{error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
