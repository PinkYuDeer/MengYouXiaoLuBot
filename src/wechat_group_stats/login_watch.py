"""Independent native WeChat login alerts; no chat screenshots or WeChat sends."""
from __future__ import annotations

import argparse
import imaplib
import json
import os
import re
import smtplib
import ssl
import subprocess
import sys
import time
from collections.abc import Sequence
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .linux_config import ROOT, load_runtime_environment, load_settings, write_json


def mail_credentials(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError("Missing .runtime/linux/login-mail.env; SMTP is not configured")
    if os.name == "posix" and (path.is_symlink() or path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid()):
        raise ValueError("login-mail.env must belong to the service user and have mode 600")
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, separator, value = line.partition("=")
            if not separator:
                raise ValueError("Invalid SMTP configuration line")
            values[key.strip()] = value.strip()
    required = (
        "SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM",
        "IMAP_HOST", "IMAP_PORT", "IMAP_SECURITY",
    )
    if any(not values.get(key) for key in required):
        raise ValueError("Incomplete SMTP/IMAP configuration")
    values.setdefault("IMAP_USERNAME", values["SMTP_USERNAME"])
    values.setdefault("IMAP_PASSWORD", values["SMTP_PASSWORD"])
    for key in ("SMTP_HOST", "IMAP_HOST"):
        if not re.fullmatch(r"[a-zA-Z0-9.-]+", values[key]):
            raise ValueError(f"Invalid mail host: {key}")
    if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", values["SMTP_FROM"]):
        raise ValueError("Invalid SMTP sender address")
    for prefix in ("SMTP", "IMAP"):
        if values[f"{prefix}_SECURITY"].upper() not in ("SSL", "STARTTLS"):
            raise ValueError(f"{prefix} requires SSL or STARTTLS")
        port = int(values[f"{prefix}_PORT"])
        if not 1 <= port <= 65535:
            raise ValueError(f"Invalid {prefix} port")
        values[f"{prefix}_PORT"] = port
    return values


def send_mail(credentials: dict[str, Any], recipient: str, status: str, qr: Path | None) -> None:
    message = EmailMessage()
    message["From"] = credentials["SMTP_FROM"]
    message["To"] = recipient
    if status == "offline_alert":
        if qr is not None:
            raise ValueError("Offline alert must not contain a QR code")
        message["Subject"] = "微信积分机器人已掉线，等待登录许可"
        body = (
            "服务器微信需要重新登录，期间无法继续采集新消息。\n"
            "确认现在方便扫码后，请回复本邮件，并把正文第一行写为：可以登录\n"
            "在收到这句明确许可前，服务器不会刷新或发送登录二维码。\n"
        )
    elif status == "login_qr" and qr is not None:
        message["Subject"] = "微信积分机器人登录二维码"
        body = (
            "已收到“可以登录”的明确许可。\n"
            "请用正式微信扫描附件二维码，并在手机上确认登录。"
            "二维码短时有效，请勿转发给他人。\n"
        )
    else:
        raise ValueError("Unsupported login email stage")
    message.set_content(body)
    if qr:
        message.add_attachment(qr.read_bytes(), maintype="image", subtype="png", filename="wechat-login-qr.png")
    context = ssl.create_default_context()
    if credentials["SMTP_SECURITY"].upper() == "SSL":
        client = smtplib.SMTP_SSL(credentials["SMTP_HOST"], credentials["SMTP_PORT"], timeout=20, context=context)
    else:
        client = smtplib.SMTP(credentials["SMTP_HOST"], credentials["SMTP_PORT"], timeout=20)
    with client:
        if credentials["SMTP_SECURITY"].upper() == "STARTTLS":
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        client.login(credentials["SMTP_USERNAME"], credentials["SMTP_PASSWORD"])
        rejected = client.send_message(message)
        if rejected:
            raise RuntimeError("SMTP recipient rejected")


def _imap_client(credentials: dict[str, Any]) -> imaplib.IMAP4:
    context = ssl.create_default_context()
    if credentials["IMAP_SECURITY"].upper() == "SSL":
        client = imaplib.IMAP4_SSL(
            credentials["IMAP_HOST"], credentials["IMAP_PORT"],
            ssl_context=context, timeout=20,
        )
    else:
        client = imaplib.IMAP4(
            credentials["IMAP_HOST"], credentials["IMAP_PORT"], timeout=20,
        )
        client.starttls(ssl_context=context)
    client.login(credentials["IMAP_USERNAME"], credentials["IMAP_PASSWORD"])
    status, _ = client.select("INBOX", readonly=True)
    if status != "OK":
        client.logout()
        raise RuntimeError("IMAP inbox is unavailable")
    return client


def mailbox_uid_watermark(credentials: dict[str, Any]) -> int:
    """Return the current highest inbox UID before an offline alert is sent."""
    client = _imap_client(credentials)
    try:
        status, rows = client.uid("search", None, "ALL")
        if status != "OK":
            raise RuntimeError("IMAP UID search failed")
        values = [int(value) for row in rows for value in row.split()]
        return max(values, default=0)
    finally:
        try:
            client.logout()
        except imaplib.IMAP4.error:
            pass


def _decoded_subject(message: Any) -> str:
    try:
        return str(make_header(decode_header(str(message.get("Subject") or "")))).strip()
    except (LookupError, UnicodeError):
        return ""


def _first_plain_text_line(message: Any) -> str:
    parts = message.walk() if message.is_multipart() else (message,)
    for part in parts:
        if part.get_content_type() != "text/plain" or part.get_content_disposition() == "attachment":
            continue
        try:
            content = part.get_content()
        except (LookupError, UnicodeError):
            continue
        for line in str(content).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            normalized = line.strip().strip("\ufeff")
            if normalized:
                return normalized
    return ""


def _is_login_approval(message: Any, sender: str | Sequence[str]) -> bool:
    senders = (sender,) if isinstance(sender, str) else sender
    allowed = {value.casefold() for value in senders}
    if parseaddr(str(message.get("From") or ""))[1].casefold() not in allowed:
        return False
    # Only an exact subject or the first nonempty plain-text line authorizes a
    # login. Quoted copies of the alert therefore cannot approve themselves.
    return _decoded_subject(message) == "可以登录" or _first_plain_text_line(message) == "可以登录"


def approved_login_uid(
    credentials: dict[str, Any], sender: str | Sequence[str], after_uid: int,
) -> int | None:
    """Return the newest explicit approval newer than one incident's UID floor."""
    client = _imap_client(credentials)
    try:
        status, rows = client.uid("search", None, f"UID {max(1, after_uid + 1)}:*")
        if status != "OK":
            raise RuntimeError("IMAP approval search failed")
        # An IMAP range beyond the last UID may still include that last UID.
        # Enforce the incident boundary locally, too, to avoid replaying mail.
        values = sorted({int(value) for row in rows for value in row.split()
                         if int(value) > after_uid})[-100:]
        for uid in reversed(values):
            status, payload = client.uid("fetch", str(uid), "(RFC822)")
            if status != "OK":
                continue
            raw = next(
                (item[1] for item in payload if isinstance(item, tuple) and isinstance(item[1], bytes)),
                None,
            )
            if raw is None:
                continue
            message = BytesParser(policy=policy.default).parsebytes(raw)
            if _is_login_approval(message, sender):
                return uid
        return None
    finally:
        try:
            client.logout()
        except imaplib.IMAP4.error:
            pass


def clear_other_wechat_windows(root: Path) -> int:
    """Close stale WeChat windows while preserving the one login window."""
    from .linux_service import session_environment
    env = session_environment()
    output = subprocess.check_output(
        ["wmctrl", "-l", "-G", "-x"], env=env, text=True,
        stderr=subprocess.DEVNULL, timeout=5,
    )
    windows: list[tuple[str, int, int]] = []
    for line in output.splitlines():
        fields = line.split(None, 8)
        if len(fields) >= 8 and fields[6].casefold() == "wechat.wechat":
            windows.append((fields[0], int(fields[4]), int(fields[5])))
    login = [window for window in windows if window[1:] == (280, 380)]
    if len(login) != 1:
        raise RuntimeError("Cannot identify one WeChat login window")
    keep = login[0][0]
    closed = 0
    for window, _width, _height in windows:
        if window == keep:
            continue
        subprocess.run(
            ["wmctrl", "-ic", window], env=env, check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
        closed += 1
    subprocess.run(
        ["wmctrl", "-ia", keep], env=env, check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
    )
    if closed:
        time.sleep(0.5)
    return closed


def valid_login_qr(value: str) -> bool:
    url = urlsplit(value)
    return (url.scheme in ("http", "https") and url.hostname == "weixin.qq.com"
            and url.path.startswith("/x/") and len(url.path) > 3)


def native_probe(root: Path, *, refresh: bool = False) -> dict[str, str]:
    """Pinned Linux WeChat 4.1 login layout; fail closed on other windows.

    Only the 280x380 login window may be captured or clicked. Never save the
    full desktop or a chat window; only a decoded WeChat login QR is persisted.
    """
    from .linux_service import session_environment
    env = session_environment()

    def command(*args: str) -> str:
        return subprocess.check_output(args, env=env, text=True, stderr=subprocess.DEVNULL, timeout=5)

    windows = []
    for line in command("wmctrl", "-l", "-G", "-x").splitlines():
        fields = line.split(None, 8)
        if len(fields) >= 8 and fields[6].casefold() == "wechat.wechat":
            windows.append((fields[0], *(int(v) for v in fields[2:6])))
    login = [w for w in windows if w[3:] == (280, 380)]
    if not login:
        if any(w[3] >= 700 and w[4] >= 500 for w in windows):
            return {"status": "online"}
        return {"status": "client_absent" if not windows else "unknown"}
    if len(login) != 1:
        return {"status": "unknown"}
    import cv2
    import mss
    import numpy as np
    cv2.setNumThreads(1)
    window, x, y, width, height = login[0]
    destination = root / ".runtime/linux/login-qr.png"

    def read_qr() -> bool:
        # Re-read the same window's geometry immediately before capture.
        geometry = dict(line.split("=", 1) for line in command("xdotool", "getwindowgeometry", "--shell", window).splitlines())
        if (int(geometry["WIDTH"]), int(geometry["HEIGHT"])) != (280, 380):
            return False
        with mss.mss(display=env["DISPLAY"]) as display:
            shot = display.grab({"left": int(geometry["X"]), "top": int(geometry["Y"]), "width": width, "height": height})
            pixels = np.array(shot)[:, :, :3]
        value, corners, _ = cv2.QRCodeDetector().detectAndDecode(pixels)
        if corners is None or not valid_login_qr(value):
            return False
        bounds = corners.reshape(-1, 2)
        left, top = np.maximum(bounds.min(axis=0).astype(int) - 12, 0)
        right, bottom = np.minimum(bounds.max(axis=0).astype(int) + 13, [width, height])
        ok, encoded = cv2.imencode(".png", pixels[top:bottom, left:right])
        if not ok:
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        # QR tokens are private credentials. Never print the decoded value.
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded.tobytes())
        return True

    if not refresh:
        return {"status": "login_required"}
    # A cached account screen offers "切换账号" at this pinned coordinate.
    # First try a visible QR; otherwise ask the login window for a fresh one.
    if not read_qr():
        command("xdotool", "mousemove", "--window", window, "94", "337", "click", "1")
        for _ in range(3):
            time.sleep(1)
            if read_qr():
                return {"status": "login_required", "qr": str(destination)}
        # An expired QR has a refresh overlay in the QR square.
        command("xdotool", "mousemove", "--window", window, "140", "135", "click", "1")
        time.sleep(2)
        if not read_qr():
            return {"status": "login_required"}
    return {"status": "login_required", "qr": str(destination)}


def probe_subprocess(root: Path, refresh: bool = False) -> dict[str, str]:
    args = [str(root / ".venv-bot/bin/python"), "-m", "wechat_group_stats.login_watch", "--probe"]
    if refresh:
        args.append("--refresh")
    output = subprocess.check_output(args, cwd=root, env=os.environ.copy(), timeout=25, text=True, stderr=subprocess.DEVNULL)
    return json.loads(output)


def check_once(root: Path, settings: dict[str, Any], *, now: float | None = None,
               probe: Callable[..., dict[str, str]] = probe_subprocess,
               sender: Callable[..., None] = send_mail,
               uid_watermark: Callable[[dict[str, Any]], int] = mailbox_uid_watermark,
               approval_reader: Callable[[dict[str, Any], str | Sequence[str], int], int | None] = approved_login_uid,
               window_cleaner: Callable[[Path], int] = clear_other_wechat_windows) -> str:
    mail = settings["login_email"]
    if not mail["enabled"]:
        return "disabled"
    credentials = mail_credentials(root / ".runtime/linux/login-mail.env")
    timestamp = time.time() if now is None else now
    path = root / ".runtime/linux/login-email-state.json"
    state = json.loads(path.read_text()) if path.exists() else {}
    observation = probe(root, False)
    status = observation["status"]
    if status == "online":
        write_json(path, {
            **state,
            "status": status,
            "offline_checks": 0,
            "incident_active": False,
            "phase": "online",
        })
        return "online"
    if status not in ("login_required", "client_absent"):
        write_json(path, {
            **state,
            "status": status,
            "offline_checks": 0,
            "incident_active": False,
            "phase": "unknown",
        })
        return "unknown"
    if timestamp - float(state.get("last_check", -1e20)) < mail["interval_seconds"]:
        return "too_soon"
    checks = int(state.get("offline_checks", 0)) + 1
    state.update(status=status, offline_checks=checks, last_check=timestamp)
    write_json(path, state)
    if checks < 2:
        return "confirming_offline"

    phase = str(state.get("phase") or "")
    if not bool(state.get("incident_active")) or phase == "alert_failed":
        if timestamp - float(state.get("last_alert_attempt", -1e20)) < mail["cooldown_seconds"]:
            return "cooldown"
        # Establish the incident-specific boundary before SMTP. Only messages
        # arriving after this point can authorize a QR refresh.
        floor = uid_watermark(credentials)
        state.update(
            incident_active=True,
            phase="alert_attempting",
            approval_uid_floor=int(floor),
            last_alert_attempt=timestamp,
            delivery="attempting",
        )
        write_json(path, state)
        try:
            sender(credentials, mail["recipient"], "offline_alert", None)
        except Exception:
            state.update(phase="alert_failed", delivery="failed_or_uncertain")
            write_json(path, state)
            raise RuntimeError(
                "Login alert delivery failed or uncertain; retry suppressed until cooldown"
            ) from None
        state.update(phase="awaiting_approval", delivery="alert_sent")
        write_json(path, state)
        return "alert_sent"

    approved_pending = phase in {"approved_waiting_qr", "qr_delivery_failed"}
    if phase == "qr_delivery_failed" and (
        timestamp - float(state.get("last_qr_attempt", -1e20)) < mail["cooldown_seconds"]
    ):
        return "cooldown"
    if not approved_pending:
        configured_senders = mail.get("approval_senders") or []
        unique_senders: dict[str, str] = {}
        for allowed_sender in [mail["recipient"], *configured_senders]:
            unique_senders.setdefault(allowed_sender.casefold(), allowed_sender)
        approval_senders = (
            tuple(unique_senders.values())
            if configured_senders else mail["recipient"]
        )
        approved_uid = approval_reader(
            credentials,
            approval_senders,
            int(state.get("approval_uid_floor") or 0),
        )
        if approved_uid is None:
            return "qr_sent" if phase == "qr_sent" else "awaiting_approval"
        state.update(
            approval_uid_floor=int(approved_uid),
            approval_uid=int(approved_uid),
            approved_at=timestamp,
            phase="approved_waiting_qr",
        )
        write_json(path, state)

    # Explicit approval is durable. If the GUI is temporarily not ready, keep
    # trying on later timer ticks without asking for another approval.
    window_cleaner(root)
    observation = probe(root, True)
    if observation["status"] not in ("login_required", "client_absent"):
        state["phase"] = "online" if observation["status"] == "online" else "approved_waiting_qr"
        write_json(path, state)
        return "state_changed"
    qr = Path(observation["qr"]) if observation.get("qr") else None
    if qr is None:
        state["phase"] = "approved_waiting_qr"
        write_json(path, state)
        return "qr_unavailable"
    if qr and (qr.is_symlink() or qr.resolve() != (root / ".runtime/linux/login-qr.png").resolve()):
        raise ValueError("Refusing unexpected QR attachment")
    if qr and (not qr.is_file() or qr.stat().st_size > 2_000_000 or time.time() - qr.stat().st_mtime > 30):
        raise ValueError("Refusing stale or invalid QR attachment")
    # Persist before SMTP: an uncertain QR delivery must not send every minute.
    state.update(last_qr_attempt=timestamp, phase="qr_delivery_attempting", delivery="attempting")
    write_json(path, state)
    try:
        sender(credentials, mail["recipient"], "login_qr", qr)
    except Exception:
        state.update(phase="qr_delivery_failed", delivery="failed_or_uncertain")
        write_json(path, state)
        raise RuntimeError(
            "Login QR delivery failed or uncertain; retry suppressed until cooldown"
        ) from None
    state.update(phase="qr_sent", delivery="qr_sent", qr_sent_at=timestamp)
    write_json(path, state)
    return "qr_sent"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true", help="Read-only native login-window check")
    parser.add_argument("--refresh", action="store_true", help="With --probe, obtain login QR; may click the login window")
    args = parser.parse_args()
    if sys.platform != "linux":
        raise SystemExit("Login monitoring requires native Linux")
    load_runtime_environment()
    os.umask(0o077)
    try:
        if args.probe:
            print(json.dumps(native_probe(ROOT, refresh=args.refresh)))
            return
        import fcntl
        lock_path = ROOT / ".runtime/linux/login-watch.lock"
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Login watch: another check is running")
                return
            print("Login watch:", check_once(ROOT, load_settings()))
    except Exception as error:
        # SMTP exceptions can contain server responses and account details.
        print(f"Login watch failed ({type(error).__name__}); check private SMTP configuration or native display", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
