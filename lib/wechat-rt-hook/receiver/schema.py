"""Event schema validation and normalization for the WeChat realtime hook.

The receiver accepts "raw" event dictionaries from several producers (the
Frida agent, the mock agent, a JSON-lines file, ...) and normalizes every one
of them into the single canonical shape described by
:data:`SCHEMA_ID`.  Normalization never raises: malformed input is coerced
into defaults so a single bad record can not take the pipeline down.
"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, Optional

__all__ = ["SCHEMA_ID", "Event", "normalize_event", "default_dedup_key"]

#: Identifier placed in the ``schema`` field of every normalized event.
SCHEMA_ID = "wechat-rt.event/v1"

#: Type of a normalized event (a plain, JSON-serializable dict).
Event = Dict[str, Any]

#: Keys that are part of the canonical shape; everything else is preserved
#: verbatim inside the ``extra`` bucket.
KNOWN_KEYS = frozenset(
    {
        "schema",
        "event",
        "msgId",
        "msgType",
        "roomId",
        "senderId",
        "content",
        "timestamp",
        "timestampSource",
        "isGroup",
        "recvTimeMs",
        "source",
        "seq",
        "extra",
    }
)

#: Legal values for ``timestampSource``.
TIMESTAMP_SOURCES = ("msg_ctime", "recv_time", "out_req_ctime")

#: ``<wxid>:\n`` prefix that WeChat stores in front of a group message body.
_SENDER_PREFIX_RE = re.compile(r"^([^\s:]{1,128}):\n")

#: Suffix identifying a group ("chatroom") conversation.
_CHATROOM_SUFFIX = "@chatroom"


def _truthy(value: Any) -> bool:
    """Best-effort boolean coercion that also understands JSON-ish strings."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def _to_int(value: Any, default: int = 0) -> int:
    """Coerce ``value`` to ``int`` without ever raising."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return default
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(text, 10)
        except ValueError:
            try:
                return int(float(text))
            except ValueError:
                return default
    return default


def _to_str(value: Any) -> str:
    """Coerce ``value`` to ``str`` without ever raising."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def normalize_event(raw: Dict[str, Any]) -> Event:
    """Validate and normalize ``raw`` into the canonical event shape.

    The returned dict always contains exactly the canonical keys plus an
    ``extra`` bucket holding every unrecognized input key::

        {"schema": "wechat-rt.event/v1", "event": "message", "msgId": str,
         "msgType": int, "roomId": str|None, "senderId": str,
         "content": str|None, "timestamp": int,
         "timestampSource": "msg_ctime"|"recv_time", "isGroup": bool,
         "recvTimeMs": int, "source": str, "seq": int, "extra": dict}

    Rules applied:

    * an empty/absent ``roomId`` means a private chat (``isGroup`` False);
    * a ``roomId`` ending in ``@chatroom`` means a group chat;
    * for group events whose ``senderId`` is empty or equals ``roomId``, a
      leading ``"<sender>:\\n"`` in ``content`` is split out into ``senderId``;
    * ``timestamp`` is epoch seconds; when absent it falls back to
      ``recvTimeMs // 1000`` with ``timestampSource`` set to ``recv_time``.

    :param raw: the incoming event mapping (non-dict input yields defaults).
    :returns: a new normalized :data:`Event` dict.
    """
    data: Dict[str, Any] = raw if isinstance(raw, dict) else {}

    recv_time_ms = _to_int(data.get("recvTimeMs"), 0)
    if recv_time_ms <= 0:
        recv_time_ms = int(time.time() * 1000)

    room_id: Optional[str] = _to_str(data.get("roomId")).strip() or None
    is_group = bool(room_id) and (
        room_id.lower().endswith(_CHATROOM_SUFFIX) or _truthy(data.get("isGroup"))
    )

    sender_id = _to_str(data.get("senderId")).strip()
    content_raw = data.get("content")
    content: Optional[str] = None if content_raw is None else _to_str(content_raw)

    if is_group and content and (not sender_id or sender_id == room_id):
        match = _SENDER_PREFIX_RE.match(content)
        if match is not None:
            sender_id = match.group(1)
            content = content[match.end():]

    timestamp_raw = data.get("timestamp")
    timestamp = _to_int(timestamp_raw, 0) if timestamp_raw is not None else 0
    if timestamp > 0:
        declared = _to_str(data.get("timestampSource")).strip()
        timestamp_source = declared if declared in TIMESTAMP_SOURCES else "msg_ctime"
    else:
        timestamp = recv_time_ms // 1000
        timestamp_source = "recv_time"

    event_name = _to_str(data.get("event")).strip() or "message"
    # Unknown top-level keys go into the `extra` bucket; an incoming `extra` dict is merged in
    # rather than dropped (it is itself a known key, so it never reaches the comprehension).
    extra = {key: value for key, value in data.items() if key not in KNOWN_KEYS}
    incoming_extra = data.get("extra")
    if isinstance(incoming_extra, dict):
        merged = dict(incoming_extra)
        merged.update(extra)
        extra = merged

    return {
        "schema": SCHEMA_ID,
        "event": event_name,
        "msgId": _to_str(data.get("msgId")),
        "msgType": _to_int(data.get("msgType"), 0),
        "roomId": room_id,
        "senderId": sender_id,
        "content": content,
        "timestamp": timestamp,
        "timestampSource": timestamp_source,
        "isGroup": is_group,
        "recvTimeMs": recv_time_ms,
        "source": _to_str(data.get("source")).strip() or "unknown",
        "seq": _to_int(data.get("seq"), 0),
        "extra": extra,
    }


def default_dedup_key(event: Event) -> str:
    """Return the default dedup key for a *normalized* event.

    ``msgId`` is used when present; otherwise a synthetic key is built from
    the fields that identify a message.

    Outgoing messages carry no server-side id (``msgId`` is empty by design),
    so their client-side ``extra["clientMsgId"]`` is used instead - it is unique
    per send and lets a re-attached receiver recognise a duplicate re-emission.
    """
    msg_id = _to_str(event.get("msgId"))
    if msg_id:
        return msg_id
    extra = event.get("extra")
    if isinstance(extra, dict):
        client_msg_id = _to_str(extra.get("clientMsgId"))
        if client_msg_id:
            return "out|{0}|{1}|{2}".format(
                event.get("roomId"), event.get("timestamp"), client_msg_id
            )
    return "{0}|{1}|{2}|{3}".format(
        event.get("roomId"),
        event.get("senderId"),
        event.get("timestamp"),
        event.get("content"),
    )
