"""Validated native-service settings, shared by deployment and publishing."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "config/linux_service.toml"


def notification_target(notice: Mapping[str, Any]) -> tuple[str, bool]:
    """Validate a pinned group target or a legacy personal WeChat ID."""
    kind = notice.get("recipient_type", "contact")
    if kind == "chatroom":
        username = notice.get("recipient_username", "")
        name = notice.get("recipient_name", "")
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_-]{3,64}@chatroom", username):
            raise ValueError("Group notifications require a pinned recipient_username ending in @chatroom")
        if not isinstance(name, str) or not name.strip() or len(name) > 256 or any(ord(c) < 32 for c in name):
            raise ValueError("Group notifications require a valid recipient_name")
        if notice.get("recipient_wechat_id"):
            raise ValueError("Group notifications must not also configure a personal recipient_wechat_id")
        return username, True
    if kind != "contact":
        raise ValueError("notifications.recipient_type must be contact or chatroom")
    expected = notice.get("recipient_wechat_id", "")
    if not isinstance(expected, str) or not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", expected):
        raise ValueError("Invalid notification WeChat ID")
    username = notice.get("recipient_username", "")
    if not isinstance(username, str) or (username and not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", username)):
        raise ValueError("Invalid pinned personal notification username")
    return expected, False


def installed_service_account(root: Path = ROOT) -> Any:
    """Resolve the non-root owner; never let root create user-owned output files."""
    import pwd
    path = root / ".runtime/linux/installation.json"
    if not path.is_file():
        raise ValueError("First run setup as a dedicated non-root service user")
    metadata = json.loads(path.read_text(encoding="utf-8"))
    account = pwd.getpwnam(metadata["user"])
    if account.pw_uid <= 0 or account.pw_uid != metadata["uid"] or metadata["root"] != str(root):
        raise ValueError("Native installation account/path mismatch")
    return account


def load_settings(path: Path = DEFAULT_CONFIG) -> dict[str, Any]:
    with path.open("rb") as source:
        settings = tomllib.load(source)
    runtime = settings["runtime"]
    schedule = settings["schedule"]
    notice = settings["notifications"]
    activity = settings["activity"]
    realtime = settings["realtime"]
    if not re.fullmatch(r":\d{1,3}", runtime["display"]):
        raise ValueError("runtime.display must look like :99")
    if not re.fullmatch(r"\d{3,4}x\d{3,4}x24", runtime["screen"]):
        raise ValueError("runtime.screen must look like 1920x1916x24")
    ports = [runtime[key] for key in ("mcp_port", "vnc_port", "web_port")]
    if any(type(port) is not int or not 1024 <= port <= 65535 for port in ports):
        raise ValueError("Ports must be integers between 1024 and 65535")
    if len(set(ports)) != len(ports):
        raise ValueError("Native service ports must be distinct")
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", schedule["time"]):
        raise ValueError("schedule.time must be HH:MM or HH:MM:SS")
    if not re.fullmatch(r"[A-Za-z0-9_+/-]+", schedule["timezone"]):
        raise ValueError("Invalid schedule.timezone")
    ZoneInfo(schedule["timezone"])
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", activity["time"]):
        raise ValueError("activity.time must be HH:MM or HH:MM:SS")
    if not re.fullmatch(r"[A-Za-z0-9_+/-]+", activity["timezone"]):
        raise ValueError("Invalid activity.timezone")
    ZoneInfo(activity["timezone"])
    for group, key in ((schedule, "enabled"), (schedule, "trust"),
                       (schedule, "upload"), (notice, "enabled")):
        if type(group[key]) is not bool:
            raise ValueError(f"{key} must be a TOML boolean")
    for key in ("enabled", "trust"):
        if type(activity[key]) is not bool:
            raise ValueError(f"activity.{key} must be a TOML boolean")
    if type(activity.get("send_to_group", False)) is not bool:
        raise ValueError("activity.send_to_group must be a TOML boolean")
    for key in ("enabled", "trust", "send_ack"):
        if type(realtime.get(key)) is not bool:
            raise ValueError(f"realtime.{key} must be a TOML boolean")
    for key, minimum, maximum in (
        ("poll_seconds", 1, 60),
        ("settle_seconds", 15, 600),
        ("minimum_publish_interval_seconds", 30, 1800),
        ("retry_seconds", 15, 3600),
    ):
        if type(realtime.get(key)) is not int or not minimum <= realtime[key] <= maximum:
            raise ValueError(f"realtime.{key} must be {minimum}..{maximum}")
    if not isinstance(schedule["rooms"], list) or any(
        not isinstance(room, str) or not room.strip() for room in schedule["rooms"]
    ):
        raise ValueError("schedule.rooms must be an array of nonempty strings")
    if not isinstance(activity["rooms"], list) or any(
        not isinstance(room, str) or not room.strip() for room in activity["rooms"]
    ):
        raise ValueError("activity.rooms must be an array of nonempty strings")
    output = activity["output"]
    if not isinstance(output, str) or not output.strip() or Path(output).is_absolute() or ".." in Path(output).parts:
        raise ValueError("activity.output must be a project-relative path")
    notification_target(notice)
    if type(notice["max_items"]) is not int or not 1 <= notice["max_items"] <= 20:
        raise ValueError("notifications.max_items must be 1..20")
    mail = settings.setdefault("login_email", {
        "enabled": False, "recipient": "", "interval_seconds": 60, "cooldown_seconds": 3600,
    })
    if type(mail.get("enabled")) is not bool:
        raise ValueError("login_email.enabled must be a boolean")
    for key, minimum, maximum in (("interval_seconds", 30, 3600), ("cooldown_seconds", 300, 86400)):
        if type(mail.get(key)) is not int or not minimum <= mail[key] <= maximum:
            raise ValueError(f"login_email.{key} must be {minimum}..{maximum}")
    recipient = mail.get("recipient", "")
    if not isinstance(recipient, str) or (recipient and not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", recipient)):
        raise ValueError("Invalid login_email.recipient")
    if mail["enabled"] and not recipient:
        raise ValueError("login_email.recipient is required")
    approval_senders = mail.get("approval_senders", [])
    if not isinstance(approval_senders, list) or any(
        not isinstance(sender, str)
        or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", sender)
        for sender in approval_senders
    ):
        raise ValueError("login_email.approval_senders must be an array of email addresses")
    return settings


def write_json(path: Path, value: Any) -> None:
    """Private, atomic state write; temporary files stay beside their target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def load_runtime_environment(root: Path = ROOT) -> None:
    """Native credentials override a migrated Windows .env, without printing."""
    path = root / ".runtime/linux/service.env"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            key, value = line.split("=", 1)
            os.environ[key] = value.strip('"')
        if sys.platform == "linux":
            # SSH shells and systemd jobs must use the SAME user's keyring bus.
            os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{os.getuid()}/bus"
