from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import warnings
from pathlib import Path
from typing import Any

# The pinned FastMCP 2.x stack emits known compatibility deprecations on modern
# Python. Keep acceptance command output machine-readable JSON. Authlib installs
# an "always" filter at import time, so override it after loading its category.
from authlib.deprecate import AuthlibDeprecationWarning

warnings.filterwarnings("ignore", category=AuthlibDeprecationWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport


ROOT = Path(__file__).resolve().parents[2]

for stream in (sys.stdout, sys.stderr):
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8")


def load_local_env(path: Path = ROOT / ".env") -> None:
    """Load the small local .env file without adding another dependency."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def result_text(result: Any) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text is not None:
            parts.append(str(text))
    return "\n".join(parts) if parts else str(result)


def print_result(result: Any) -> None:
    text = result_text(result)
    try:
        payload = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        print(text)
        return
    print(json.dumps(payload, ensure_ascii=False, indent=2))


async def call_tool(name: str, arguments: dict[str, Any]) -> Any:
    load_local_env()
    url = os.environ.get("WECHAT_AI_MCP_URL", "http://127.0.0.1:8100/mcp")
    token = os.environ.get("WECHAT_AI_MCP_TOKEN", "").strip()
    if not token:
        raise SystemExit("WECHAT_AI_MCP_TOKEN is missing; create .env from .env.example")
    transport = StreamableHttpTransport(
        url=url,
        headers={"Authorization": f"Bearer {token}"},
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        async with Client(transport) as client:
            return await client.call_tool(name, arguments)


async def run(args: argparse.Namespace) -> None:
    if args.command == "status":
        result = await call_tool("get_runtime_status", {})
    elif args.command == "chats":
        result = await call_tool("get_recent_chats", {"limit": args.limit})
    elif args.command == "contacts":
        result = await call_tool(
            "search_contacts",
            {"query": args.query, "limit": args.limit},
        )
    elif args.command == "receive":
        result = await call_tool(
            "get_recent_messages",
            {
                "contact_name": args.contact,
                "limit": args.limit,
                "include_non_text": True,
                "parse_media": False,
            },
        )
    elif args.command == "send":
        result = await call_tool(
            "send_text_msg",
            {
                "recipient_name": args.recipient,
                "message": args.message,
                "dry_run": not args.execute,
                "wait_seconds": args.wait_seconds,
            },
        )
    else:
        raise AssertionError(f"unknown command: {args.command}")
    print_result(result)


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        prog="wechat-acceptance",
        description="Run the first read/send acceptance checks against WeChat-AI.",
    )
    subparsers = command.add_subparsers(dest="command", required=True)

    subparsers.add_parser("status", help="Show database, RPA, and window status.")

    chats = subparsers.add_parser("chats", help="List recent chats after login.")
    chats.add_argument("--limit", type=int, default=20)

    contacts = subparsers.add_parser("contacts", help="Resolve a contact or group name.")
    contacts.add_argument("query")
    contacts.add_argument("--limit", type=int, default=10)

    receive = subparsers.add_parser("receive", help="Read recent messages from a contact or group.")
    receive.add_argument("contact")
    receive.add_argument("--limit", type=int, default=5)

    send = subparsers.add_parser("send", help="Dry-run or send one text message.")
    send.add_argument("recipient")
    send.add_argument("message")
    send.add_argument(
        "--execute",
        action="store_true",
        help="Actually send. Without this flag the command is always a dry run.",
    )
    send.add_argument("--wait-seconds", type=float, default=12)
    return command


def main() -> None:
    asyncio.run(run(parser().parse_args()))


if __name__ == "__main__":
    main()
