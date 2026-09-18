"""Independent native WeChat login alerts; no chat screenshots or WeChat sends."""
from __future__ import annotations

import argparse
import json
import os
import re
import smtplib
import ssl
import subprocess
import sys
import time
from email.message import EmailMessage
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
    required = ("SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM")
    if any(not values.get(key) for key in required):
        raise ValueError("Incomplete SMTP configuration; host, port, security, username, password and from are required")
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", values["SMTP_HOST"]):
        raise ValueError("Invalid SMTP host")
    if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", values["SMTP_FROM"]):
        raise ValueError("Invalid SMTP sender address")
    if values["SMTP_SECURITY"].upper() not in ("SSL", "STARTTLS"):
        raise ValueError("SMTP requires SSL or STARTTLS")
    port = int(values["SMTP_PORT"])
    if not 1 <= port <= 65535:
        raise ValueError("Invalid SMTP port")
    return {**values, "SMTP_PORT": port}


def send_mail(credentials: dict[str, Any], recipient: str, status: str, qr: Path | None) -> None:
    message = EmailMessage()
    message["From"] = credentials["SMTP_FROM"]
    message["To"] = recipient
    message["Subject"] = "微信积分机器人需要重新登录"
    body = "服务器微信需要重新登录，期间可能无法采集新消息。\n"
    if qr:
        body += "请用正式微信扫描附件二维码，并在手机上确认登录。二维码短时有效；过期后请刷新，不要转发给他人。\n"
    else:
        body += "未取得可验证的登录二维码（窗口未打开、已过期或界面未就绪），请检查服务器微信或手动刷新二维码。\n"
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
               sender: Callable[..., None] = send_mail) -> str:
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
        write_json(path, {**state, "status": status, "offline_checks": 0})
        return "online"
    if status not in ("login_required", "client_absent"):
        write_json(path, {**state, "status": status, "offline_checks": 0})
        return "unknown"
    if timestamp - float(state.get("last_check", -1e20)) < mail["interval_seconds"]:
        return "too_soon"
    checks = int(state.get("offline_checks", 0)) + 1
    state.update(status=status, offline_checks=checks, last_check=timestamp)
    write_json(path, state)
    if checks < 2:
        return "confirming_offline"
    if timestamp - float(state.get("last_attempt", -1e20)) < mail["cooldown_seconds"]:
        return "cooldown"
    observation = probe(root, True) if status == "login_required" else observation
    if observation["status"] not in ("login_required", "client_absent"):
        return "state_changed"
    qr = Path(observation["qr"]) if observation.get("qr") else None
    if qr and (qr.is_symlink() or qr.resolve() != (root / ".runtime/linux/login-qr.png").resolve()):
        raise ValueError("Refusing unexpected QR attachment")
    if qr and (not qr.is_file() or qr.stat().st_size > 2_000_000 or time.time() - qr.stat().st_mtime > 30):
        raise ValueError("Refusing stale or invalid QR attachment")
    # Persist before SMTP: an uncertain delivery must not send every minute.
    state.update(last_attempt=timestamp, delivery="attempting")
    write_json(path, state)
    try:
        sender(credentials, mail["recipient"], observation["status"], qr)
    except Exception:
        state["delivery"] = "failed_or_uncertain"
        write_json(path, state)
        raise RuntimeError("Login email delivery failed or uncertain; retry suppressed until cooldown") from None
    state["delivery"] = "sent"
    write_json(path, state)
    return "sent_with_qr" if qr else "sent_without_qr"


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
