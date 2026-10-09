"""Unlock the existing GNOME Secret Service without launching another daemon."""
from __future__ import annotations

import os
import re
import socket
import stat
import struct
import subprocess
import time
from pathlib import Path


def _dbus(env: dict[str, str], path: str, method: str, *arguments: str,
          destination: str = "org.freedesktop.secrets") -> str:
    if destination == "org.freedesktop.secrets":
        # Never auto-activate a second daemon during service startup/restart.
        # Calling the unique bus owner also closes the check/use activation race.
        owner = _dbus(env, "/org/freedesktop/DBus", "org.freedesktop.DBus.GetNameOwner",
                      destination, destination="org.freedesktop.DBus")
        match = re.fullmatch(r"\('(:[0-9]+\.[0-9]+)',\)", owner)
        if not match:
            raise RuntimeError("Cannot resolve existing Secret Service owner")
        destination = match[1]
    result = subprocess.run(
        ["gdbus", "call", "--session", "--dest", destination,
         "--object-path", path, "--method", method, *arguments],
        env=env, capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        # Never forward raw keychain output, even on failure.
        raise RuntimeError("Secret Service unavailable; check wechat-points-keyring.service")
    return result.stdout.strip()


def keyring_unlocked(env: dict[str, str]) -> bool:
    try:
        alias = _dbus(env, "/org/freedesktop/secrets",
                      "org.freedesktop.Secret.Service.ReadAlias", "login")
        match = re.fullmatch(r"\(objectpath '(/org/freedesktop/secrets/collection/[A-Za-z0-9_]+)',\)", alias)
        if not match:
            return False  # '/' means the login collection has not been created yet.
        state = _dbus(env, match[1], "org.freedesktop.DBus.Properties.Get",
                      "org.freedesktop.Secret.Collection", "Locked")
        return state == "(<false>,)"
    except (OSError, subprocess.TimeoutExpired, RuntimeError):
        return False


def _receive(connection: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise RuntimeError("Keyring control connection closed before replying")
        data.extend(chunk)
    return bytes(data)


def _unlock_request(connection: socket.socket, password: str) -> None:
    if not password or "\x00" in password:
        raise ValueError("Keyring password must be nonempty and cannot contain NUL")
    encoded = bytearray(password, "utf-8")
    packet = bytearray()
    try:
        if len(encoded) > 8192:
            raise ValueError("Keyring password is too long")
        # GNOME gkd-control-client: credential byte, then big-endian size,
        # UNLOCK opcode (1), and length-prefixed UTF-8 without a terminator.
        # https://github.com/GNOME/gnome-keyring/blob/3.28.2/daemon/control/gkd-control-client.c
        packet.extend(struct.pack("!III", 12 + len(encoded), 1, len(encoded)))
        packet.extend(encoded)
        connection.sendall(b"\x00")
        connection.sendall(packet)
        size = struct.unpack("!I", _receive(connection, 4))[0]
        if size != 8:
            raise RuntimeError("Invalid keyring control reply size")
        result = struct.unpack("!I", _receive(connection, 4))[0]
        if result == 1:
            raise RuntimeError("Keyring rejected the password; use the password chosen on first use (not WPS password). Nothing was reset.")
        if result != 0:
            raise RuntimeError("Keyring service could not unlock the login collection; no credentials were reset")
    finally:
        encoded[:] = b"\x00" * len(encoded)
        packet[:] = b"\x00" * len(packet)


def unlock_login_keyring(env: dict[str, str], password: str) -> None:
    """Send the password only to this user's already-running Secret Service."""
    directory = Path(env["GNOME_KEYRING_CONTROL"])
    control = directory / "control"
    uid = os.getuid()
    try:
        parent = directory.lstat()
        endpoint = control.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != uid
                or parent.st_mode & 0o077 or not stat.S_ISSOCK(endpoint.st_mode)
                or endpoint.st_uid != uid):
            raise RuntimeError("Unsafe keyring control path; refusing to send the password")
        owner = _dbus(env, "/org/freedesktop/DBus",
                      "org.freedesktop.DBus.GetConnectionUnixProcessID", "org.freedesktop.secrets",
                      destination="org.freedesktop.DBus")
        match = re.fullmatch(r"\(uint32 ([0-9]+),\)", owner)
        if not match:
            raise RuntimeError("Cannot verify Secret Service process; refusing to send the password")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(10)
            connection.connect(str(control))
            pid, peer_uid, _ = struct.unpack("3i", connection.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
            if peer_uid != uid or pid != int(match[1]):
                raise RuntimeError("Conflicting keyring daemons; restart wechat-points-keyring.service before retrying")
            _unlock_request(connection, password)
    except OSError:
        raise RuntimeError("Cannot reach keyring control service; check wechat-points-keyring.service") from None


def load_managed_unlock_secret(path: Path) -> str | None:
    """Read the optional service unlock key without following a symbolic link."""
    if os.name != "posix":
        raise RuntimeError("Managed keyring unlock requires native Linux")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        raise RuntimeError("Cannot safely open the managed keyring unlock file") from None
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 256):
            raise RuntimeError("Managed keyring unlock file must belong to the service user and have mode 600")
        value = os.read(descriptor, 257)
        if not re.fullmatch(rb"[A-Za-z0-9_-]{48,128}\n?", value):
            raise RuntimeError("Invalid managed keyring unlock file")
        return value.decode("ascii").rstrip("\n")
    finally:
        os.close(descriptor)


def auto_unlock_login_keyring(env: dict[str, str], secret_path: Path) -> bool:
    """Unlock the existing daemon with the optional service-managed key."""
    password = load_managed_unlock_secret(secret_path)
    if password is None:
        return False
    try:
        deadline = time.monotonic() + 10
        # ExecStartPost can run before the daemon owns its D-Bus name/socket.
        # Wait for readiness without activating another Secret Service daemon.
        while True:
            try:
                _dbus(env, "/org/freedesktop/DBus", "org.freedesktop.DBus.GetNameOwner",
                      "org.freedesktop.secrets", destination="org.freedesktop.DBus")
                ready = (Path(env["GNOME_KEYRING_CONTROL"]) / "control").exists()
            except RuntimeError:
                ready = False
            if ready:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("Keyring daemon was not ready for managed unlock")
            time.sleep(0.1)
        unlock_login_keyring(env, password)
    finally:
        del password
    if not keyring_unlocked(env):
        raise RuntimeError("Managed keyring unlock did not expose the login collection")
    return True


def main() -> None:
    import argparse
    import sys
    from .linux_config import ROOT, load_runtime_environment
    from .linux_service import session_environment

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--auto-unlock", action="store_true", required=True)
    parser.parse_args()
    load_runtime_environment()
    try:
        unlocked = auto_unlock_login_keyring(
            session_environment(), ROOT / ".runtime/linux/keyring-unlock.secret",
        )
        print("Managed keyring unlock:", "unlocked" if unlocked else "not configured")
    except Exception as error:
        # Neither passwords nor raw Secret Service responses may enter logs.
        print(f"Managed keyring unlock failed ({type(error).__name__}); check private unlock file and keyring service", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
