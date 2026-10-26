"""Native Linux service setup/control and token-safe headless Kdocs login."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from .linux_config import DEFAULT_CONFIG, ROOT, installed_service_account, load_runtime_environment, load_settings, write_json
from .linux_keyring import keyring_unlocked, unlock_login_keyring
from .online_config import load_scheduled_extra_rooms

PREFIX = "wechat-points"


def calendar_time(value: str) -> str:
    """Normalize an HH:MM or HH:MM:SS setting for systemd OnCalendar."""
    return value if value.count(":") == 2 else f"{value}:00"


def collector_target_room_usernames(
    managed_room_usernames: Sequence[str],
    scheduled_extra_rooms: Sequence[Mapping[str, str]],
) -> list[str]:
    """Return the collector scope without promoting announcement rooms to scores."""
    return list(dict.fromkeys(
        [*managed_room_usernames, *(room["room_username"] for room in scheduled_extra_rooms)]
    ))


def quote(value: str | Path) -> str:
    value = str(value)
    if any(ord(char) < 32 for char in value):
        raise ValueError("Control characters are not allowed in service arguments")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def build_units(
    root: Path,
    user: str,
    uid: int,
    settings: dict[str, Any],
    *,
    user_home: Path | None = None,
    cpu_count: int | None = None,
) -> dict[str, str]:
    if not root.is_absolute() or re.search(r"[\s:%]", str(root)):
        raise ValueError("Native project path must be absolute, without whitespace, colon or percent")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*[$]?", user):
        raise ValueError("Invalid service user")
    if uid <= 0:
        raise ValueError("Run WeChat as a dedicated non-root user")
    if cpu_count is None:
        cpu_count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    if isinstance(cpu_count, bool) or not isinstance(cpu_count, int) or cpu_count < 1:
        raise ValueError("cpu_count must be a positive integer")
    runtime = root / ".runtime/linux"
    python = root / ".venv/bin/python"
    configured_data_root = str(settings["runtime"].get("wechat_data_root", "")).strip()
    if configured_data_root:
        wechat_data_root = PurePosixPath(configured_data_root)
    else:
        wechat_data_root = PurePosixPath(str(user_home or PurePosixPath("/home") / user)) / "xwechat_files"
    if not wechat_data_root.is_absolute():
        raise ValueError("wechat_data_root must be an absolute path")
    env = "\n".join([
        f"EnvironmentFile={runtime / 'service.env'}",
        f"Environment={quote('DISPLAY=' + settings['runtime']['display'])}",
        f"Environment={quote('XAUTHORITY=' + str(runtime / 'Xauthority'))}",
        f"Environment={quote('XDG_RUNTIME_DIR=/run/user/' + str(uid))}",
        f"Environment={quote('DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/' + str(uid) + '/bus')}",
        f"Environment={quote('PYTHONPATH=' + str(root / 'src'))}",
        "Environment=PYTHONUTF8=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1",
        "Environment=LANG=zh_CN.UTF-8",
        "Environment=QT_QPA_PLATFORM=xcb QT_AUTO_SCREEN_SCALE_FACTOR=0 QT_SCALE_FACTOR=1 QT_FONT_DPI=96",
        f"Environment={quote('YOLO_CONFIG_DIR=' + str(runtime / 'ultralytics'))}",
    ])
    units: dict[str, str] = {}
    # systemd 100% means one core. Both batch jobs share this ceiling so
    # concurrent runs cannot each consume 85% of the entire machine.
    batch_slice = f"{PREFIX}-batch.slice"
    units[batch_slice] = (
        "[Unit]\nDescription=WeChat batch jobs shared CPU budget\n\n"
        "[Slice]\nCPUAccounting=yes\n"
        f"CPUQuota={cpu_count * 85}%\n"
    )
    prerequisites = {
        "xvfb": "",
        "desktop": f"{PREFIX}-xvfb.service",
        "wechat": f"{PREFIX}-desktop.service",
        "bot": f"{PREFIX}-wechat.service",
        "keyring": "",
        "vnc": f"{PREFIX}-desktop.service",
        "web": f"{PREFIX}-vnc.service",
    }
    for component, requires in prerequisites.items():
        extra = ""
        if component == "bot":
            # Upstream absolute /config paths are mapped only in this service's
            # mount namespace. The live WeChat database tree is independently
            # remounted read-only in that namespace: SQLite 3.22+ can consume
            # existing WAL/SHM files, while the kernel rejects every mutation.
            extra = (f"BindPaths={root / 'data/wechat-ai'}:/config\n"
                     f"ReadOnlyPaths={wechat_data_root}\n"
                     "Environment=WECHAT_REQUIRE_READONLY_DB_MOUNT=1\n"
                     "AmbientCapabilities=CAP_SYS_PTRACE\nCapabilityBoundingSet=CAP_SYS_PTRACE\n")
        if component == "vnc":
            extra += f"ExecStartPre=/usr/bin/test -f {quote(runtime / 'vnc.pass')}\n"
        if component == "keyring":
            extra += "AmbientCapabilities=CAP_IPC_LOCK\nCapabilityBoundingSet=CAP_IPC_LOCK\nLimitMEMLOCK=16M\n"
            extra += (
                f"ExecStartPost={quote(python)} -m wechat_group_stats.linux_keyring --auto-unlock\n"
            )
        units[f"{PREFIX}-{component}.service"] = (
            f"[Unit]\nDescription=WeChat points native {component}\n"
            f"After=network.target user@{uid}.service {requires}\n"
            f"Requires=user@{uid}.service {requires}\nPartOf={PREFIX}.target\n\n"
            f"[Service]\nType=simple\nUser={user}\nWorkingDirectory={root}\n"
            f"{env}\nUMask=0077\nNoNewPrivileges=true\nProtectSystem=full\n"
            f"{extra}ExecStart={quote(python)} -m wechat_group_stats.linux_service component {component}\n"
            "Restart=on-failure\nRestartSec=10\nTimeoutStopSec=30\nKillMode=control-group\n"
        )
    units[f"{PREFIX}.target"] = (
        "[Unit]\nDescription=Native WeChat collection (no Docker)\n"
        f"Wants={' '.join(f'{PREFIX}-{name}.service' for name in ('xvfb', 'desktop', 'wechat', 'bot', 'keyring'))}"
        + (f" {PREFIX}-realtime.service" if settings["realtime"]["enabled"] else "")
        + "\n"
        "\n[Install]\nWantedBy=multi-user.target\n"
    )
    units[f"{PREFIX}-realtime.service"] = (
        "[Unit]\nDescription=Near-real-time WeChat points publisher\n"
        f"After=network-online.target {PREFIX}-bot.service {PREFIX}-keyring.service\n"
        # Wants keeps the normal all-services startup order without making a
        # deliberate bot/keyring restart propagate a clean stop to realtime.
        f"Wants=network-online.target {PREFIX}-bot.service {PREFIX}-keyring.service\n"
        f"PartOf={PREFIX}.target\n\n"
        f"[Service]\nType=simple\nUser={user}\nWorkingDirectory={root}\n{env}\n"
        "UMask=0077\nNoNewPrivileges=true\nNice=10\nRestart=always\nRestartSec=15\n"
        "TimeoutStopSec=30\nKillMode=control-group\n"
        f"ExecStart={quote(python)} -m wechat_group_stats.realtime serve\n\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )
    units[f"{PREFIX}-publish.service"] = (
        "[Unit]\nDescription=Daily WeChat points upload and anomaly notice\n"
        f"After=network-online.target {PREFIX}-bot.service {PREFIX}-keyring.service\n"
        # A Persistent timer firing during maintenance must not bring the GUI
        # and WeChat back up. Requisite fails safely unless collection and the
        # credential service were already running.
        f"Wants=network-online.target\n"
        f"Requisite={PREFIX}-bot.service {PREFIX}-keyring.service\n\n"
        f"[Service]\nType=oneshot\nUser={user}\nWorkingDirectory={root}\n{env}\n"
        "UMask=0077\nNoNewPrivileges=true\nNice=10\nTimeoutStartSec=2h\n"
        f"Slice={batch_slice}\nCPUAccounting=yes\n"
        f"ExecStart={quote(python)} -m wechat_group_stats.linux_pipeline publish --scheduled\n"
    )
    schedule = settings["schedule"]
    units[f"{PREFIX}-publish.timer"] = (
        "[Unit]\nDescription=Configurable daily WeChat points schedule\n\n[Timer]\n"
        f"OnCalendar=*-*-* {calendar_time(schedule['time'])} {schedule['timezone']}\n"
        "AccuracySec=1s\nRandomizedDelaySec=0\nPersistent=true\n"
        f"Unit={PREFIX}-publish.service\n\n[Install]\nWantedBy=timers.target\n"
    )
    activity = settings["activity"]
    activity_args = [str(python), "-m", "wechat_group_stats.activity_stats", "--output", activity["output"]]
    if activity["trust"]:
        activity_args.append("--trust")
    if activity.get("send_to_group", False):
        activity_args.append("--send-to-group")
    for room in activity["rooms"]:
        activity_args.extend(("--room", room))
    units[f"{PREFIX}-activity.service"] = (
        "[Unit]\nDescription=WeChat member activity workbook\n"
        f"After={PREFIX}-bot.service\nRequisite={PREFIX}-bot.service\n\n"
        f"[Service]\nType=oneshot\nUser={user}\nWorkingDirectory={root}\n{env}\n"
        "UMask=0077\nNoNewPrivileges=true\nNice=10\nTimeoutStartSec=2h\n"
        f"Slice={batch_slice}\nCPUAccounting=yes\n"
        f"ExecStart={' '.join(quote(item) for item in activity_args)}\n"
    )
    units[f"{PREFIX}-activity.timer"] = (
        "[Unit]\nDescription=Independent WeChat member activity schedule\n\n[Timer]\n"
        f"OnCalendar=*-*-* {calendar_time(activity['time'])} {activity['timezone']}\n"
        "AccuracySec=1s\nRandomizedDelaySec=0\nPersistent=true\n"
        f"Unit={PREFIX}-activity.service\n\n[Install]\nWantedBy=timers.target\n"
    )
    mail = settings.get("login_email", {"interval_seconds": 60})
    units[f"{PREFIX}-login-watch.service"] = (
        "[Unit]\nDescription=Independent WeChat login email alert\nAfter=network-online.target\n\n"
        f"[Service]\nType=oneshot\nUser={user}\nWorkingDirectory={root}\n{env}\n"
        "UMask=0077\nNoNewPrivileges=true\nProtectSystem=full\nNice=10\nTimeoutStartSec=90\n"
        f"ExecStart={quote(python)} -m wechat_group_stats.login_watch\n"
    )
    units[f"{PREFIX}-login-watch.timer"] = (
        "[Unit]\nDescription=WeChat login-state monitoring\n\n[Timer]\n"
        f"OnBootSec=2min\nOnUnitActiveSec={mail['interval_seconds']}s\nAccuracySec=5s\n"
        f"Unit={PREFIX}-login-watch.service\n\n[Install]\nWantedBy=timers.target\n"
    )
    return units


def prepare(root: Path, user: str, uid: int, user_home: Path,
            settings: dict[str, Any], *, template: dict[str, Any]) -> Path:
    runtime = root / ".runtime/linux"
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = root / "data/wechat-ai"
    for path in (data, data / "logs", data / "runtime_images", data / "group_stats", runtime / "ultralytics"):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    configured = settings["runtime"]["wechat_data_root"]
    data_root = Path(configured).expanduser() if configured else user_home / "xwechat_files"
    if not data_root.is_absolute():
        raise ValueError("wechat_data_root must be an absolute path")
    # Do not overwrite or import account-specific Docker configuration/secrets.
    config_path = data / "native-config.yaml"
    if config_path.exists():
        from ruamel.yaml import YAML
        with config_path.open(encoding="utf-8") as stream:
            template = YAML(typ="safe").load(stream)
    from .rooms import load_room_table
    rooms = load_room_table(root / "config/群组简称表.csv")
    if not rooms:
        raise ValueError("No target groups in the room CSV")
    management_rooms = [room for room in rooms if room.short_name == "0"]
    if len(management_rooms) != 1:
        raise ValueError("群组简称表必须且只能包含一个简称为 0 的管理群")
    scheduled_extra_rooms = load_scheduled_extra_rooms(root / "config/在线积分表.json")
    collector_rooms = collector_target_room_usernames(
        [room.room_username for room in rooms],
        scheduled_extra_rooms,
    )
    template.setdefault("database", {}).update(
        xwechat_files_root=str(data_root),
        enabled=True,
        scan_keys=True,
        # inotify wakes the reader as soon as a message WAL changes. This is a
        # conservative recovery scan for missed/coalesced events, not the
        # normal receive latency.
        poll_interval=2.0,
    )
    template.setdefault("debug", {}).update(xwechat_files_root=str(data_root))
    template.setdefault("mcp", {}).update(host="127.0.0.1", port=settings["runtime"]["mcp_port"])
    template.setdefault("logging", {}).update(path=str(data / "logs"))
    template.setdefault("visual_message", {}).update(enabled=False, fallback_when_database_unavailable=False)
    # Native RPA uses absolute X11 coordinates for the fixed left sidebar.
    # Keep the main WeChat window at the display origin and full display size
    # from the first successful login onward. An explicit false in an existing
    # native config remains an opt-out for diagnostics.
    rpa = template.setdefault("rpa", {})
    if not isinstance(rpa, dict):
        rpa = {}
        template["rpa"] = rpa
    window = rpa.setdefault("window", {})
    if not isinstance(window, dict):
        window = {}
        rpa["window"] = window
    window.setdefault("fullscreen", True)
    template.setdefault("plugins", {})["group-stats-collector"] = {
        "enabled": True, "priority": 3000, "database_path": str(data / "group_stats/group_stats.db"),
        "target_rooms": collector_rooms, "member_refresh_seconds": 300,
        "backfill_limit": None, "recall_match_window_seconds": 300, "recall_reconcile_seconds": 15,
        "recall_reconcile_limit": 200, "scoring_reconcile_seconds": 60, "scoring_reconcile_limit": 2000,
        "scoring_reconcile_window_seconds": 86400,
        "sender_reconcile_seconds": 60, "sender_reconcile_limit": 5000,
        "member_query_room_username": management_rooms[0].room_username,
        "member_query_command": "@萌友小鹿机器人 查询成员",
        "member_query_python": str(root / ".venv/bin/python"),
        "member_query_working_directory": str(root),
        "member_query_rooms_path": str(root / "config/群组简称表.csv"),
        "member_query_output": str(root / "outputs/online/微信群成员变动.xlsx"),
    }
    # JSON is valid YAML; it also avoids interpolation/quoting accidents in paths.
    write_json(config_path, template)
    env_path = runtime / "service.env"
    values: dict[str, str] = {}
    if env_path.is_file():
        values = dict(line.split("=", 1) for line in env_path.read_text().splitlines() if line and not line.startswith("#"))
    values.setdefault("WECHAT_AI_DASHBOARD_USERNAME", "wechat-admin")
    values.setdefault("WECHAT_AI_DASHBOARD_PASSWORD", secrets.token_urlsafe(36))
    values.setdefault("WECHAT_AI_MCP_TOKEN", secrets.token_urlsafe(36))
    values.update({"WECHAT_AI_MCP_ADMIN_ENABLED": "false", "WECHAT_AI_MCP_WRITE_ENABLED": "true",
                   "WECHAT_AI_MCP_URL": f"http://127.0.0.1:{settings['runtime']['mcp_port']}/mcp",
                   "MCP_PORT": str(settings["runtime"]["mcp_port"]),
                   "KDOCS_CLI": str(runtime / "bin/kdocs-cli")})
    for key, value in values.items():
        if not re.fullmatch(r"[A-Z0-9_]+", key) or any(char in value for char in '\r\n"'):
            raise ValueError("Malformed native environment file")
    descriptor = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write("".join(f"{key}={value}\n" for key, value in sorted(values.items())))
    os.chmod(env_path, 0o600)
    unit_directory = runtime / "units"
    unit_directory.mkdir(exist_ok=True)
    for name, content in build_units(
        root, user, uid, settings, user_home=user_home
    ).items():
        (unit_directory / name).write_text(content, encoding="utf-8", newline="\n")
    write_json(runtime / "installation.json", {"user": user, "uid": uid, "root": str(root)})
    return unit_directory


def session_environment() -> dict[str, str]:
    env = os.environ.copy()
    uid = os.getuid()
    env["XDG_RUNTIME_DIR"] = f"/run/user/{uid}"
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{uid}/bus"
    env["GNOME_KEYRING_CONTROL"] = f"/run/user/{uid}/wechat-keyring"
    env["DISPLAY"] = load_settings()["runtime"]["display"]
    env["XAUTHORITY"] = str(ROOT / ".runtime/linux/Xauthority")
    return env


def unlock_keyring(env: dict[str, str]) -> None:
    password = getpass.getpass("Linux keyring password (not WPS password; first use creates it): ")
    try:
        unlock_login_keyring(env, password)
    finally:
        del password
    for _ in range(10):
        if keyring_unlocked(env):
            print("系统密钥链已解锁；密码和 Token 未写入日志。", flush=True)
            return
        time.sleep(0.2)
    raise RuntimeError("Password accepted, but the login collection is not exposed by Secret Service. "
                       "On older GNOME, first creation needs a one-time restart: ask the administrator to run "
                       "systemctl restart wechat-points-keyring.service, then retry with the SAME password. Nothing was reset.")


AUTH_URL = re.compile(r"https://mcp-center\.wps\.cn/kdocs-auth/auth-guide\?auth_code=[A-Za-z0-9_-]+")


def safe_login_urls(text: str) -> list[str]:
    return AUTH_URL.findall(text)


def kdocs_status(executable: Path, env: dict[str, str]) -> bool:
    result = subprocess.run([str(executable), "auth", "status"], env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=20)
    try:
        value = json.loads(result.stdout)
        keychain = value.get("keychain") or {}
        return result.returncode == 0 and value.get("authenticated") is True and keychain.get("available") is True
    except (ValueError, AttributeError):
        return False


def kdocs_login() -> None:
    env = session_environment()
    executable = ROOT / ".runtime/linux/bin/kdocs-cli"
    if not executable.is_file():
        raise RuntimeError("Run tools/linux/setup.sh first")
    if not keyring_unlocked(env):
        unlock_keyring(env)
    print("请用自己电脑或手机的浏览器打开下方授权链接；服务器无需浏览器。", flush=True)
    # v2.6.7 may print an unmasked token, even with `auth login --help`.
    # Never forward raw stdout/stderr: only allow the known one-time auth URL.
    env["BROWSER"] = "/bin/true"
    child = subprocess.Popen([str(executable), "auth", "login"], env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    chunks: queue.Queue[str | None] = queue.Queue()
    assert child.stdout is not None

    def reader() -> None:
        for line in child.stdout:
            chunks.put(line)
        chunks.put(None)

    worker = threading.Thread(target=reader, daemon=True)
    worker.start()
    shown: set[str] = set()
    deadline = time.monotonic() + 360
    try:
        while time.monotonic() < deadline:
            try:
                line = chunks.get(timeout=1)
            except queue.Empty:
                continue
            if line is None:
                break
            for url in safe_login_urls(line):
                if url not in shown:
                    print(url, flush=True)
                    shown.add(url)
        else:
            raise RuntimeError("Authorization timed out; run login again")
        if child.wait(timeout=10) != 0 or not kdocs_status(executable, env):
            raise RuntimeError("Kdocs login failed; use a personal WPS account and check keyring unlock")
        print("金山授权成功，凭据已保存在此服务用户的系统密钥链。", flush=True)
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        child.stdout.close()


def component(name: str) -> None:
    settings = load_settings()["runtime"]
    runtime = ROOT / ".runtime/linux"
    env = session_environment()
    if name not in ("xvfb", "keyring"):
        for _ in range(60):
            result = subprocess.run(["xdpyinfo"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Native X display is not ready")
    commands = {
        "xvfb": ["Xvfb", settings["display"], "-screen", "0", settings["screen"], "-nolisten", "tcp",
                  "-auth", str(runtime / "Xauthority")],
        "desktop": ["openbox", "--sm-disable"],
        "wechat": ["/usr/bin/wechat"],
        "bot": [str(ROOT / ".venv-bot/bin/python"), "-m", "wechat_group_stats.linux_bot", "--config",
                 str(ROOT / "data/wechat-ai/native-config.yaml")],
        "keyring": ["gnome-keyring-daemon", "--foreground", "--components=secrets",
                    "--control-directory=" + env["GNOME_KEYRING_CONTROL"]],
        "vnc": ["x11vnc", "-norc", "-display", settings["display"], "-auth", str(runtime / "Xauthority"),
                "-localhost", "-no6", "-rfbport", str(settings["vnc_port"]),
                "-rfbauth", str(runtime / "vnc.pass"), "-forever", "-shared"],
        "web": ["websockify", "--web", "/usr/share/novnc", f"127.0.0.1:{settings['web_port']}",
                f"127.0.0.1:{settings['vnc_port']}"],
    }
    if name == "keyring":
        Path(env["GNOME_KEYRING_CONTROL"]).mkdir(exist_ok=True, mode=0o700)
    os.execvpe(commands[name][0], commands[name], env)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "install-services", "component", "start", "stop",
                                           "login", "close-login", "kdocs-login", "unlock-keyring",
                                           "check-recipient", "realtime-bootstrap", "realtime-status",
                                           "doctor"])
    parser.add_argument("component_name", nargs="?")
    args = parser.parse_args()
    if sys.platform != "linux":
        raise SystemExit("This command requires native Linux")
    os.chdir(ROOT)
    load_runtime_environment()
    settings = load_settings()
    import pwd
    administrator = os.getuid() == 0
    account = pwd.getpwuid(os.getuid())
    if administrator:
        account = installed_service_account()
        if args.command not in ("install-services", "start", "stop", "login", "close-login"):
            os.execvp("runuser", ["runuser", "-u", account.pw_name, "--", "env",
                                  "PYTHONPATH=" + str(ROOT / "src"), str(ROOT / ".venv/bin/python"),
                                  "-m", "wechat_group_stats.linux_service", *sys.argv[1:]])
    admin = [] if administrator else ["sudo"]
    as_user = ["runuser", "-u", account.pw_name, "--"] if administrator else []
    try:
        if args.command in ("prepare", "install-services"):
            # Config parsing uses the bot environment's already pinned ruamel.
            if args.command == "install-services":
                subprocess.run([*as_user, str(ROOT / ".venv-bot/bin/python"), "-m", "wechat_group_stats.linux_service", "prepare"],
                               env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, check=True)
                units = ROOT / ".runtime/linux/units"
                for unit in units.iterdir():
                    subprocess.run([*admin, "install", "-m", "0644", str(unit), f"/etc/systemd/system/{unit.name}"], check=True)
                # The optional Frida receiver is intentionally outside the
                # normal service graph. If an older deployment installed it,
                # enforce a root-created, reboot-ephemeral approval marker and
                # remove its automatic start link.
                hook_unit = Path(f"/etc/systemd/system/{PREFIX}-rt-hook.service")
                if hook_unit.exists():
                    hook_dropin = Path(str(hook_unit) + ".d")
                    subprocess.run(
                        [*admin, "install", "-d", "-m", "0755", str(hook_dropin)],
                        check=True,
                    )
                    subprocess.run(
                        [*admin, "install", "-m", "0644",
                         str(ROOT / "tools/linux/rt-hook-high-risk.conf"),
                         str(hook_dropin / "high-risk.conf")],
                        check=True,
                    )
                subprocess.run([*admin, "loginctl", "enable-linger", account.pw_name], check=True)
                subprocess.run([*admin, "systemctl", "daemon-reload"], check=True)
                if hook_unit.exists():
                    subprocess.run(
                        [*admin, "systemctl", "disable", "--now", f"{PREFIX}-rt-hook.service"],
                        check=True,
                    )
                subprocess.run([*admin, "systemctl", "enable", f"{PREFIX}.target"], check=True)
                action = "enable" if settings["schedule"]["enabled"] else "disable"
                subprocess.run([*admin, "systemctl", action, "--now", f"{PREFIX}-publish.timer"], check=True)
                activity_action = "enable" if settings["activity"]["enabled"] else "disable"
                subprocess.run([*admin, "systemctl", activity_action, "--now", f"{PREFIX}-activity.timer"], check=True)
                mail_action = "enable" if settings["login_email"]["enabled"] else "disable"
                subprocess.run([*admin, "systemctl", mail_action, "--now", f"{PREFIX}-login-watch.timer"], check=True)
                if settings["realtime"]["enabled"]:
                    # Installation is configuration, not authorization to
                    # launch a GUI/login chain. Explicit `start` owns startup.
                    subprocess.run([*admin, "systemctl", "enable", f"{PREFIX}-realtime.service"], check=True)
                else:
                    subprocess.run([*admin, "systemctl", "disable", "--now", f"{PREFIX}-realtime.service"], check=True)
                print("Native units installed. Start collection, log in, then enable the timer when ready.")
            else:
                from ruamel.yaml import YAML
                with (ROOT / "lib/wechat-ai/config.example.yaml").open(encoding="utf-8") as stream:
                    template = YAML(typ="safe").load(stream)
                prepare(ROOT, account.pw_name, account.pw_uid, Path(account.pw_dir), settings, template=template)
                auth = ROOT / ".runtime/linux/Xauthority"
                if not auth.exists():
                    auth.touch(mode=0o600)
                    subprocess.run(["xauth", "-f", str(auth), "add", settings["runtime"]["display"],
                                    ".", secrets.token_hex(16)], stdout=subprocess.DEVNULL, check=True)
        elif args.command == "component":
            component(str(args.component_name))
        elif args.command in ("start", "stop"):
            subprocess.run([*admin, "systemctl", args.command, f"{PREFIX}.target"], check=True)
        elif args.command == "login":
            password = ROOT / ".runtime/linux/vnc.pass"
            if not password.is_file():
                subprocess.run([*as_user, "x11vnc", "-storepasswd", str(password)], check=True)
                os.chmod(password, 0o600)
            # Opening the VNC endpoint should always expose a WeChat window,
            # even when the client was deliberately stopped beforehand.
            subprocess.run([*admin, "systemctl", "start", f"{PREFIX}-wechat.service"], check=True)
            subprocess.run([*admin, "systemctl", "start", f"{PREFIX}-web.service"], check=True)
            port = settings["runtime"]["web_port"]
            print(f"在你电脑执行：ssh -N -L {port}:127.0.0.1:{port} {account.pw_name}@服务器地址")
            print(f"再打开 http://localhost:{port}/vnc.html 扫码；用 close-login 关闭访问入口。")
        elif args.command == "close-login":
            subprocess.run([*admin, "systemctl", "stop", f"{PREFIX}-web.service", f"{PREFIX}-vnc.service"], check=True)
        elif args.command == "kdocs-login":
            kdocs_login()
        elif args.command == "unlock-keyring":
            unlock_keyring(session_environment())
        elif args.command == "check-recipient":
            from .notifications import resolve_recipient
            username = asyncio.run(resolve_recipient(settings["notifications"]))
            notice = settings["notifications"]
            label = notice.get("recipient_name") or notice.get("recipient_wechat_id") or username
            print(f"已精确匹配 {label} → {username}；未发送消息。")
        elif args.command in ("realtime-bootstrap", "realtime-status"):
            from .realtime import main as realtime_main
            sys.argv = [sys.argv[0], "bootstrap" if args.command.endswith("bootstrap") else "status"]
            realtime_main()
        elif args.command == "doctor":
            required = ("Xvfb", "openbox", "xauth", "xdpyinfo", "x11vnc", "websockify", "gnome-keyring-daemon", "gdbus")
            missing = [name for name in required if not shutil.which(name)]
            print("Missing tools:", ", ".join(missing) or "none")
            for binary in (Path("/opt/wechat/wechat"), ROOT / ".runtime/linux/bin/kdocs-cli"):
                if not binary.exists():
                    missing.append(str(binary))
                    continue
                result = subprocess.run(["ldd", str(binary)], capture_output=True, text=True)
                errors = [line for line in (result.stdout + result.stderr).splitlines() if "not found" in line]
                if errors:
                    missing.extend(errors)
                    print("Missing native libraries:", "\n".join(errors))
            print("Keyring unlocked:", keyring_unlocked(session_environment()))
            if missing:
                raise RuntimeError("Native prerequisites are incomplete")
    except Exception as error:
        print(f"Native service command failed: {type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
