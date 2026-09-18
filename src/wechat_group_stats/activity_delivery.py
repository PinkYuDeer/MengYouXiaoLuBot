"""Deliver only the generated activity workbook to the pinned internal group."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from openpyxl import load_workbook

from .linux_config import write_json
from .notifications import Call, mcp_call, resolve_recipient

RECIPIENT = {"recipient_type": "chatroom", "recipient_username": "45374759787@chatroom",
             "recipient_name": "萌友小酒馆0群-内幕群丨关注值班表"}


async def deliver_activity(path: Path, day: str, state_path: Path, *, call: Call = mcp_call) -> str:
    from .activity_stats import SHEETS

    if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".xlsx":
        raise ValueError("活跃度附件必须是本次生成的 Excel 文件")
    book = load_workbook(path, read_only=True)
    try:
        if tuple(book.sheetnames) != SHEETS:
            raise ValueError("活跃度附件工作表不符合预期，未发送")
    finally:
        book.close()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock = state_path.with_suffix(".lock")
    # A crash leaves the lock for manual inspection instead of risking a resend.
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        if not isinstance(state, dict):
            raise RuntimeError("活跃度发送记录损坏，未发送")
        key = f"{day}:{RECIPIENT['recipient_username']}"
        if key in state:
            if state[key]["status"] == "sent":
                return "already-sent"
            raise RuntimeError("当天活跃度附件已有结果不明的发送尝试，请先人工核查内幕群；不会自动重发")
        username = await resolve_recipient(RECIPIENT, call)
        args = {"recipient_name": username, "file_path": str(path.resolve()), "wait_seconds": 30}
        preview = await call("send_file_msg", {**args, "dry_run": True})
        resolved = preview.get("resolved") or {}
        if (preview.get("status") != "dry_run" or resolved.get("username") != username
                or resolved.get("is_chatroom") is not True):
            raise RuntimeError("活跃度附件发送目标预检不一致，未发送")
        state[key] = {"status": "uncertain", "filename": path.name,
                      "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        write_json(state_path, state)
        result = await call("send_file_msg", {**args, "dry_run": False})
        if not (result.get("status") == "executed" and result.get("completed")
                and (result.get("result") or {}).get("ok")):
            raise RuntimeError("活跃度附件没有明确发送成功回执，已记录尝试，不自动重发")
        state[key]["status"] = "sent"
        write_json(state_path, state)
        return "sent"
    finally:
        lock.unlink(missing_ok=True)
