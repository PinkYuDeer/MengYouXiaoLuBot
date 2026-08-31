from __future__ import annotations

import re
import json
from dataclasses import dataclass
from typing import Iterable
from xml.etree import ElementTree


@dataclass(frozen=True)
class ParsedRecall:
    actor_display_name: str
    content: str
    target_server_ids: tuple[str, ...]
    raw_xml: str


_ACTOR_PATTERNS = (
    re.compile(r'["“](.+?)["”]\s*撤回了一条消息'),
    re.compile(r"^(.+?)\s*撤回了一条消息"),
)
_ID_TAGS = {"newmsgid", "oldmsgid", "msgid", "svrid", "serverid"}


def text_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _first_sysmsg_xml(raw: str) -> str:
    start = raw.find("<sysmsg")
    if start < 0:
        return ""
    return raw[start:].strip()


def _unique(values: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        normalized = value.strip()
        if not normalized or normalized == "0" or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    return tuple(result)


def parse_recall(value: object) -> ParsedRecall | None:
    source = text_value(value).strip()
    if source.startswith("{"):
        try:
            payload = json.loads(source)
            sysmsg = payload.get("sysmsg", {})
            if str(sysmsg.get("@type", "")).lower() != "revokemsg":
                return None
            revoke = sysmsg.get("revokemsg", {})
            content = text_value(revoke.get("content")).strip()
            actor = ""
            for pattern in _ACTOR_PATTERNS:
                match = pattern.search(content)
                if match:
                    actor = match.group(1).strip()
                    break
            ids = _unique(text_value(revoke.get(tag)) for tag in _ID_TAGS)
            return ParsedRecall(actor, content, ids, source)
        except (AttributeError, json.JSONDecodeError, TypeError):
            return None

    raw = _first_sysmsg_xml(source)
    if not raw:
        return None
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return None
    if root.tag.lower() != "sysmsg" or root.attrib.get("type", "").lower() != "revokemsg":
        return None

    revoke = root.find("revokemsg")
    if revoke is None:
        return None
    content = text_value(revoke.findtext("content")).strip()
    actor = ""
    for pattern in _ACTOR_PATTERNS:
        match = pattern.search(content)
        if match:
            actor = match.group(1).strip()
            break

    ids = _unique(
        text_value(node.text)
        for node in revoke.iter()
        if node.tag.lower() in _ID_TAGS
    )
    return ParsedRecall(
        actor_display_name=actor,
        content=content,
        target_server_ids=ids,
        raw_xml=raw,
    )
