"""Exact-recipient anomaly notices, with durable at-most-once attempts."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence
from zipfile import ZIP_DEFLATED, ZipFile

from .linux_config import notification_target, write_json

Call = Callable[[str, dict[str, Any]], Awaitable[Mapping[str, Any]]]


async def mcp_call(name: str, arguments: dict[str, Any]) -> Mapping[str, Any]:
    from .cli import call_tool, result_text
    try:
        response = await asyncio.wait_for(call_tool(name, arguments), timeout=45)
    except SystemExit as error:
        raise RuntimeError("WeChat MCP credentials are unavailable") from error
    if getattr(response, "is_error", False) or getattr(response, "isError", False):
        raise RuntimeError(f"WeChat MCP failed: {name}")
    value = json.loads(result_text(response))
    if not isinstance(value, dict):
        raise RuntimeError(f"Unexpected WeChat MCP response: {name}")
    return value


async def resolve_recipient(settings: Mapping[str, Any], call: Call = mcp_call) -> str:
    expected, is_chatroom = notification_target(settings)
    result = await call("search_contacts", {"query": expected, "limit": 100,
                                            "include_chatrooms": is_chatroom})
    if result.get("status") != "ok":
        raise RuntimeError("微信联系人不可用；未发送异常通知")
    matches = {
        row["username"]: row for row in result.get("contacts", [])
        if (row.get("username") == expected if is_chatroom
            else str(row.get("alias", "")).casefold() == expected.casefold())
        and row.get("username") and row.get("is_chatroom") is is_chatroom
        and str(row["username"]).endswith("@chatroom") == is_chatroom
    }
    if len(matches) != 1 or len(result.get("contacts", [])) >= 100:
        label = "通知群 ID" if is_chatroom else "微信号"
        raise RuntimeError(f"无法唯一精确匹配{label} {expected}；未发送异常通知")
    username, contact = next(iter(matches.items()))
    if settings.get("recipient_username") and settings["recipient_username"] != username:
        raise RuntimeError("通知目标 ID 与固定配置不一致；未发送")
    # Upstream RPA searches by display name even when passed a username. Refuse
    # duplicate display names instead of accepting its first search result.
    display = contact.get("display_name") or username
    candidates = await call("search_contacts", {"query": display, "limit": 100,
                                               "include_chatrooms": True, "include_contacts": True})
    exact = {row.get("username") for row in candidates.get("contacts", [])
             if (row.get("display_name") or row.get("username")) == display}
    if candidates.get("status") != "ok" or exact != {username} or len(candidates.get("contacts", [])) >= 100:
        raise RuntimeError("通知目标显示名存在歧义；请设置唯一群名或备注后重试")
    return username


def registration_summary(result: Mapping[str, Any]) -> dict[str, int]:
    """Use the exported car snapshot, not another database scan or 8 * pending cars."""
    cars = result['car_table']
    pending = [car for car in cars if car['pending_ids']]
    unknown = sum(bool(player.get('is_unknown_placeholder'))
                  for record in [*result['valid_messages'], *result['pending_messages']]
                  for player in record['participants'])
    return {'cars': len(cars), 'pending_cars': len(pending),
            'pending_seats': sum(len(car['pending_ids']) for car in pending),
            'void_x_seats': unknown}


def build_notice_archive(files: Sequence[Path], target: Path, allowed_root: Path) -> Path:
    """Package an explicit current-run manifest; never walk outputs or credentials."""
    root = allowed_root.resolve()
    paths: list[Path] = []
    names: set[str] = set()
    for source in files:
        path = source.resolve(strict=True)
        if (source.is_symlink() or not path.is_relative_to(root) or not path.is_file()
                or path.suffix.lower() not in {'.xlsx', '.json'}):
            raise ValueError('异常附件只能包含本次生成的输出表格和 JSON 清单')
        if path in paths:
            continue
        if path.name.casefold() in names:
            raise ValueError('异常附件存在重名文件，拒绝覆盖')
        names.add(path.name.casefold())
        paths.append(path)
    if not paths:
        raise ValueError('没有可打包的本次输出文件')
    if target.is_symlink() or not target.resolve().is_relative_to(root):
        raise ValueError('异常压缩包必须位于输出目录内')
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.notice-', suffix='.zip', dir=target.parent)
    os.close(fd)
    try:
        with ZipFile(temporary, 'w', compression=ZIP_DEFLATED, compresslevel=1) as archive:
            for path in paths:
                archive.write(path, path.name)
        with ZipFile(temporary) as archive:
            if archive.testzip() is not None or len(archive.namelist()) != len(paths):
                raise RuntimeError('异常附件 ZIP 校验失败')
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return target.resolve()


def notice_text(day: str, anomalies: Sequence[Mapping[str, str]], max_items: int,
                *, registration: Mapping[str, Any] | None = None, attachment: str | None = None) -> str:
    counts = Counter(item["type"] for item in anomalies)
    summary = "、".join(f"{kind} {count}" for kind, count in sorted(counts.items()))
    lines = [f"【萌友积分核查】{day}", summary]
    if registration is not None:
        rows = registration.get('rooms', [])
        total = sum(row['cars'] for row in rows)
        pending_cars = sum(row['pending_cars'] for row in rows)
        pending_seats = sum(row['pending_seats'] for row in rows)
        void = sum(row['void_x_seats'] for row in rows)
        scope = '当日' if registration.get('complete') else '已完成分析部分'
        lines.append(f'{scope}共 {total} 车，其中 {pending_cars} 车有 {pending_seats} 人次未登记（身份待确认）。')
        if void:
            lines.append(f'另有 {void} 个 X 作废席位，不计入身份待确认人数。')
        if not registration.get('complete'):
            lines.append('生成未全部完成，未完成部分人数未知；附件仅含本次已生成文件。')
    limit = min(max_items, 3)
    for item in sorted(anomalies, key=lambda row: (row["type"], row["location"], row["detail"]))[:limit]:
        lines.append(f"[{item['type']}] {item['location'][:150]}\n{item['detail'][:120]}")
    if len(anomalies) > limit:
        lines.append(f"另有 {len(anomalies) - limit} 项，详见异常清单。")
    lines.append(f'本次输出文件：{attachment}；请核对分群车次表和待确认表。' if attachment
                 else '请核对本次分群车次表和待确认表。')
    return "\n".join(lines)[:1800]


async def notify_anomalies(day: str, anomalies: Sequence[Mapping[str, str]],
                           settings: Mapping[str, Any], state_path: Path,
                           *, execute: bool = False, call: Call = mcp_call,
                           registration: Mapping[str, Any] | None = None,
                           attachment: Path | None = None,
                           text_override: str | None = None) -> str:
    if not anomalies or not settings["enabled"]:
        return "none"
    text = (
        text_override[:1800]
        if text_override is not None
        else notice_text(
            day,
            anomalies,
            settings["max_items"],
            registration=registration,
            attachment=attachment.name if attachment else None,
        )
    )
    if not text.strip():
        raise ValueError("异常通知正文不能为空")
    if not execute:
        return "preview"
    username = await resolve_recipient(settings, call)
    _, is_chatroom = notification_target(settings)
    canonical = sorted((row["type"], row["location"], row["detail"]) for row in anomalies)
    key = hashlib.sha256(json.dumps([day, username, canonical], ensure_ascii=False).encode()).hexdigest()
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    if not isinstance(state, dict):
        raise RuntimeError("通知去重记录损坏；拒绝发送以免重复")
    if key in state:
        return f"already-attempted:{state[key]['status']}"
    args = {"recipient_name": username, "message": text, "wait_seconds": 30}
    actions = [('send_text_msg', args)]
    if attachment is not None:
        if attachment.is_symlink() or not attachment.is_file() or attachment.suffix.lower() != '.zip':
            raise ValueError('异常附件不存在或不是 ZIP 文件')
        actions.append(('send_file_msg', {'recipient_name': username,
                        'file_path': str(attachment.resolve()), 'wait_seconds': 30}))
    # Validate BOTH targets before sending either action.
    for tool, action in actions:
        preview = await call(tool, {**action, 'dry_run': True})
        resolved = preview.get("resolved") or {}
        if (preview.get("status") != "dry_run" or resolved.get("username") != username
                or resolved.get("is_chatroom") is not is_chatroom):
            raise RuntimeError("微信发送预检目标不一致；未发送")
    state[key] = {"status": "uncertain", "date": day, "recipient": username,
                  "attempted_at": datetime.now(timezone.utc).isoformat(), 'actions': {}}
    # Save BEFORE sending. A timeout/crash must never trigger an automatic resend.
    write_json(state_path, state)
    for tool, action in actions:
        state[key]['actions'][tool] = 'uncertain'
        write_json(state_path, state)
        result = await call(tool, {**action, 'dry_run': False})
        if not (result.get("status") == "executed" and result.get("completed") and (result.get("result") or {}).get("ok")):
            raise RuntimeError("异常通知或附件未得到明确发送成功回执；已保留尝试记录，不自动重发")
        state[key]['actions'][tool] = 'sent'
        write_json(state_path, state)
    state[key]["status"] = "sent"
    write_json(state_path, state)
    return "sent"
