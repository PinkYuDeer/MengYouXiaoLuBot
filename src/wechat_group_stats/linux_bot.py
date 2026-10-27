"""Native compatibility adapters; the upstream library remains untouched."""
from __future__ import annotations

import base64
import os
import hashlib
import json
import logging
import re
import struct
import threading
import time
import unicodedata
import zlib
from collections import Counter
from pathlib import Path
from queue import Empty
from typing import Any, Iterable
from xml.etree import ElementTree

from .wal_wakeup import InotifyDirectoryWakeup, wechat_message_wal_event


_CONFIG_CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"
_CONFIG_CIPHER_XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
_CONFIG_CIPHER_KEY_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
_RELAY_ENTRY_RE = re.compile(r"^\s*1\s*[.．、]\s*(\S.*?)\s*$")
# WeChat 4.1.13 stores native group relays as an app-message type which the
# pinned upstream release does not know yet. Keep the compatibility constant
# here instead of modifying the reference-only lib/wechat-ai checkout.
NATIVE_RELAY_LOCAL_TYPE = 227633266737
# The headless production desktop is controlled only by this bot. Reuse an
# already verified room for a short burst of replies, while still invalidating
# the cache on every room switch, window change, or failed action.
_RECENT_VERIFIED_SESSION_SECONDS = 180.0
_ROOM_ROUTE_REFERENCE_DIR = Path(
    os.environ.get(
        "WECHAT_ROOM_ROUTE_REFERENCE_DIR",
        "/config/runtime_images/room_route_references",
    )
)
_ROOM_ROUTE_REFERENCE_MAGIC = b"WRP3"
# Exact UI renders are normally identical.  Allow a small amount of
# anti-aliasing/notification noise, but not enough for one room digit or name
# to be accepted as another managed room.
_ROOM_ROUTE_MAX_DIFFERENCE = 0.005
_ROOM_ROUTE_SEARCH_REGION = [128, 128, 64, 18]
_ROOM_ROUTE_TITLE_REGION = [317, 38, 64, 18]
_ROOM_ROUTE_RESULT_CLICK = (153, 135)
_RPA_RECOVERY_REQUEST = Path(
    os.environ.get(
        "WECHAT_RPA_RECOVERY_REQUEST",
        "/opt/wechat-points/data/linux/rpa-recovery-requested",
    )
)
# The candidate popup follows the text caret horizontally. Locate that caret
# from the before/after composer diff, then inspect the operator-confirmed
# point 22px above it. A selected sole result uses the darker highlight; the
# last row of a multi-result popup uses the lighter ordinary background.
_MENTION_CARET_PROBE_ABOVE = 22
_MENTION_PROBE_TOP_FROM_SEND = 150
_MENTION_PROBE_BOTTOM_FROM_SEND = 70
_MENTION_INPUT_SCAN_TOP_FROM_SEND = 105
_MENTION_UNIQUE_PIXEL_MIN_DARKENING = 20
# Only the typed mention near the left of the composer can move the caret.
# Bounding the before/after scan keeps the pixel proof cheap on wide windows.
_MENTION_CARET_SCAN_MAX_WIDTH = 900
# RapidOCR keeps its fast small-crop path only up to 800px on the long edge.
_TITLE_OCR_MAX_WIDTH = 600
_COMPOSER_OCR_MAX_WIDTH = 760
# Every pinned managed room is opened once as an independent WeChat window
# and made fullscreen. The X11 title is exactly the unique UI remark, so a
# send activates that window directly instead of searching the main window.
_ROOM_WINDOW_NAME_RE = re.compile(r"萌友\d+群")
_ROOM_WINDOW_ACTIONS = frozenset({"SEND_TEXT_MESSAGE", "SEND_FILE"})
_ROOM_WINDOW_RETRY_SECONDS = 1800.0
_ROOM_WINDOW_MESSAGE_LEFT = 1
_ROOM_WINDOW_UNPIN_LABEL = "取消置顶"
_ROOM_WINDOW_POPOUT_LABEL = "独立窗口"
_SIDEBAR_ROW_HEIGHT = 65
_SIDEBAR_OCR_ROWS = 12
_SIDEBAR_CONTEXT_CLICK_X = 107
_SIDEBAR_CONTEXT_MENU_HEIGHT = 330
# The composer send button is grey while empty and green once it has text.
# Sample a point inside the button but left of its glyphs.
_SEND_BUTTON_PROBE_FROM_RIGHT = 44
_SEND_BUTTON_PROBE_FROM_BOTTOM = 26


class _UnknownMessageNoiseFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Upstream replaces the real unsupported type with -1 before logging,
        # so this repeated line contains no actionable diagnostic information.
        return not str(record.getMessage()).startswith(
            "该消息类型: -1 未找到对应的工厂"
        )


def decode_config_cipher_keys(blob: bytes) -> list[bytes]:
    """Decode raw SQLCipher key candidates held by WeChat 4.1.13+.

    Older Linux builds kept PRAGMA-style ``x'...'`` strings directly in
    process memory. Newer builds wrap the same WCDB Config.Cipher payload in a
    small repeating XOR mask. Return candidates only; the scanner still proves
    every one against the database page HMAC before accepting it.
    """
    decoded = bytes(
        value ^ _CONFIG_CIPHER_XOR_MASK[index % len(_CONFIG_CIPHER_XOR_MASK)]
        for index, value in enumerate(blob)
    )
    candidates: list[bytes] = []
    seen: set[bytes] = set()
    for match in _CONFIG_CIPHER_KEY_RE.finditer(decoded):
        run = match.group(1)
        starts = [0]
        if len(run) > 96:
            starts.extend(range(0, len(run) - 63, 32))
            starts.append(len(run) - 64)
        for start in dict.fromkeys(starts):
            if start + 64 > len(run):
                continue
            try:
                candidate = bytes.fromhex(run[start : start + 64].decode("ascii"))
            except ValueError:
                continue
            if (
                candidate in seen
                or len(candidate) != 32
                or len(set(candidate)) < 15
                or candidate in {b"\x00" * 32, b"\xff" * 32}
            ):
                continue
            seen.add(candidate)
            candidates.append(candidate)
    return candidates


def parse_native_relay_template(content: str) -> tuple[str, str] | None:
    """Split the bot's relay text into WeChat's description and first entry.

    This deliberately accepts only the narrow template generated by realtime.
    If the shape ever changes, the native handler fails closed instead of
    silently sending a plain-text imitation of a relay.
    """
    normalized = str(content or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "#接龙":
        return None
    entry_index = -1
    first_entry = ""
    for index, line in enumerate(lines[1:], start=1):
        match = _RELAY_ENTRY_RE.fullmatch(line)
        if match:
            entry_index = index
            first_entry = match.group(1).strip()
            break
    if entry_index < 2 or not first_entry:
        return None
    if any(line.strip() for line in lines[entry_index + 1 :]):
        return None
    description = "\n".join(lines[:entry_index]).strip()
    if not description or len(description) > 500 or len(first_entry) > 100:
        return None
    return description, first_entry


def extract_native_relay_title(value: Any, ct_flag: Any = None) -> str:
    """Return the complete ``#接龙`` title from a native relay app message."""
    from wechat_ai_bot.weixin.message_content import message_content_text

    try:
        decoded = message_content_text(value, ct_flag)
    except TypeError:
        # Older upstream builds exposed the same helper with one argument.
        decoded = message_content_text(value)
    content = decoded.strip("\x00\ufeff \r\n")
    xml_start = content.find("<?xml")
    if xml_start < 0:
        xml_start = content.find("<msg")
    if xml_start < 0:
        return ""
    try:
        root = ElementTree.fromstring(content[xml_start:])
    except ElementTree.ParseError:
        return ""
    app_message = root.find("appmsg")
    if app_message is None or (app_message.findtext("type") or "").strip() != "53":
        return ""
    title = (app_message.findtext("title") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return title if title.startswith("#接龙") else ""


def native_relay_message_factory_class(base: type) -> type:
    """Adapt the unsupported relay row into the upstream TextMessage model."""

    class NativeRelayMessageFactory(base):
        def create(self, message: Any, user_info: Any, db: Any, contact: Any, room: Any) -> Any:
            result = super().create(message, user_info, db, contact, room)
            result.content = extract_native_relay_title(
                message[12],
                message[15] if len(message) > 15 else None,
            )
            return result

    return NativeRelayMessageFactory


def extract_native_quote_text(value: Any, ct_flag: Any = None) -> str:
    """Decode a quote without relying on the sender being in Contacts.

    Native room rows can start with ``username:\n`` even when that sender has
    no Contact record. Upstream then passes that prefix to its XML parser and
    drops the entire message. Keep the quote self-contained: resolving nested
    messages through the factory can fail again or recurse through old quotes.
    The collector retains the original XML for authoritative void validation.
    """
    from wechat_ai_bot.weixin.message_content import message_content_text

    try:
        source = message_content_text(value, ct_flag)
    except TypeError:
        source = message_content_text(value)
    source = source.strip("\x00\ufeff \r\n")
    if len(source) > 131072:
        return ""
    start = source.find("<?xml")
    if start < 0:
        start = source.find("<msg")
    if start < 0:
        return ""
    try:
        root = ElementTree.fromstring(source[start:])
    except ElementTree.ParseError:
        return ""
    app_message = root.find("appmsg") if root.tag == "msg" else None
    if app_message is None or (app_message.findtext("type") or "").strip() != "57":
        return ""
    title = app_message.findtext("title") or ""
    quoted = app_message.find("refermsg")
    if quoted is None:
        return title
    name = quoted.findtext("displayname") or ""
    body = quoted.findtext("content") or ""
    return f"{title}\n引用：{name}: {body}"


def native_quote_message_factory_class(base: type) -> type:
    """Preserve quote rows even when their XML or referenced contact is absent."""

    class NativeQuoteMessageFactory(base):
        def create(self, message: Any, user_info: Any, db: Any, contact: Any, room: Any) -> Any:
            result = super().create(message, user_info, db, contact, room)
            result.content = extract_native_quote_text(
                message[12], message[15] if len(message) > 15 else None,
            )
            if not result.content:
                logging.getLogger(__name__).warning(
                    "引用消息正文解析失败，保留原始内容供核查: server_id=%s local_id=%s",
                    message[1], message[0],
                )
            return result

    return NativeQuoteMessageFactory


def native_session_search_target(target: str) -> str:
    """Return a stable search term for a mutable WeChat group display name.

    Managed rooms append a duty contact after ``|`` and can rename that suffix
    before the Linux contact database refreshes.  Searching for the stale full
    name leaves the previous chat selected while upstream RPA reports success.
    """
    target = str(target or "").strip()
    # WeChat 4.1.13 exposes per-account group remarks in the desktop UI, but
    # does not populate the legacy Contact.remark column read by upstream.
    # The production account assigns every tavern room a unique, immutable
    # short remark (萌友0群, 萌友1群, ...). Derive that UI-only search key from
    # the stable room number and still verify the selected header afterwards.
    if "萌友小酒馆" in target:
        room_number = re.search(r"(?<!\d)(\d+)群", target)
        if room_number:
            return f"萌友{room_number.group(1)}群"
    for separator in ("|", "｜", "丨"):
        prefix, found, suffix = target.partition(separator)
        prefix = prefix.strip()
        suffix = suffix.strip()
        # The original tavern room has no numeric group marker. Searching its
        # generic prefix ranks the direct contact “萌友小酒馆官方” above the
        # room in Linux WeChat. Its current suffix is supplied by the live
        # contact record and is much more selective; the caller separately
        # proves that this term resolves to exactly the expected room ID.
        if found and prefix == "炉石萌友小酒馆" and suffix:
            return suffix
        # Most managed rooms include “群” before the mutable duty suffix, but
        # ordinary contacts can also contain a vertical bar in their remark,
        # so only the explicit group marker enables prefix shortening here.
        if found and prefix and "群" in prefix:
            return prefix
    return target


def native_session_uses_ui_remark(target: str) -> bool:
    """Whether the target is routed through the account's unique UI remark."""
    search_target = native_session_search_target(target)
    return bool(re.fullmatch(r"萌友\d+群", search_target))


def _native_session_text(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    normalized = normalized.translate({
        ord("\u200b"): None,
        ord("\u200c"): None,
        ord("\u200d"): None,
        ord("\ufeff"): None,
    })
    return "".join(normalized.split()).casefold()


def native_session_title_matches(target: str, labels: Iterable[Any]) -> bool:
    """Require the selected WeChat header to contain the intended chat name."""
    expected = _native_session_text(native_session_search_target(target))
    observed = [_native_session_text(label) for label in labels]
    observed = [label for label in observed if label]
    if not expected or not observed:
        return False
    # RapidOCR may split one title into adjacent blocks, so check both each
    # block and the left-to-right concatenation. Deliberately avoid fuzzy
    # matching: managed group names are similar and a false positive can leak
    # a reply into another group.
    combined = "".join(observed)
    if native_session_uses_ui_remark(target):
        # Only the title's leading remark is authoritative. A duty suffix or
        # the next message can mention another room; neither proves routing.
        # Ignore separate OCR blocks for window controls, but never accept a
        # bare room number after OCR dropped the identifying remark.
        observed = [label for label in observed
                    if label not in {"口", "r口"} and re.search(r"[\u4e00-\u9fff]", label)]
        combined = "".join(observed)
        number = re.fullmatch(r"萌友(\d+)群", expected).group(1)
        prefix = rf"(?:萌友|(?:炉石)?萌友小酒馆){number}群"
        return bool(re.match(rf"^{prefix}(?:\(|$|萌友|炉石|[|丨｜-])", combined))
    return any(expected in label for label in observed) or expected in combined


def _uses_recent_session_fallback(target: str) -> bool:
    """Return whether a managed room title can outrun WeChat's search index."""
    if re.fullmatch(r"萌友\d+群", str(target or "").strip()):
        return True
    normalized = str(target or "").replace("｜", "|").replace("丨", "|")
    prefix, found, suffix = normalized.partition("|")
    prefix = prefix.strip()
    if found and suffix.strip() and prefix and ("群" in prefix or prefix == "炉石萌友小酒馆"):
        return True
    return prefix == "炉石萌友小酒馆1群"


def _native_xfce_module() -> Any:
    from wechat_ai_bot.rpa import xfce_window_manager

    return xfce_window_manager


def _native_relay_modules() -> tuple[Any, Any]:
    import wechat_ai_bot.utils.mouse as pyautogui
    from wechat_ai_bot.utils.helpers import set_clipboard_text

    return pyautogui, set_clipboard_text


def _native_clipboard_text() -> str:
    from wechat_ai_bot.utils.helpers import get_clipboard_text

    return get_clipboard_text()


def native_message_sender_class(base: type) -> type:
    """Select an operator-calibrated unique @ candidate without OCR."""

    class NativeFastMessageSender(base):
        def _focus_mention_composer(self) -> bool:
            """Focus the lower composer directly before typing an @ name.

            Upstream's send-button-derived activation can report success while
            focus remains in the conversation after a room switch.  Use the
            same production-calibrated lower text area as native relays, with
            the upstream method retained as a geometry fallback.
            """
            size = getattr(self.window_manager, "size_config", None)
            width = int(getattr(size, "width", 0) or 0)
            height = int(getattr(size, "height", 0) or 0)
            left = int(getattr(self.window_manager, "MSG_TOP_X", 0) or 0)
            message_width = int(getattr(self.window_manager, "MSG_WIDTH", 0) or 0)
            top = int(getattr(self.window_manager, "MSG_TOP_Y", 0) or 0) + int(
                getattr(self.window_manager, "MSG_HEIGHT", 0) or 0
            )
            if width < 700 or height < 900 or message_width <= 0 or top <= 0:
                return bool(self.window_manager.activate_input_box())
            x = left + max(60, message_width // 3)
            y = max(top + 60, height - 90)
            try:
                xfce = _native_xfce_module()
                xfce._xdotool("mousemove", "--sync", str(x), str(y))
                xfce._xdotool("click", "1")
                time.sleep(0.1)
                return True
            except Exception as exc:
                self.logger.warning("直接聚焦 @ 输入框失败: %s", exc)
                return bool(self.window_manager.activate_input_box())

        def _set_plain_mention_prefix(self, mention_name: str) -> bool:
            """Fail soft to a visible prefix when WeChat has no native candidate."""
            pyautogui, set_clipboard_text = _native_relay_modules()
            pyautogui.hotkey("ctrl", "a")
            pyautogui.press("backspace")
            if not set_clipboard_text(f"@{mention_name} "):
                return False
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.15)
            return True

        def _mention_candidate_region(self, send_button: list[int]) -> list[int] | None:
            region = super()._mention_candidate_region(send_button)
            if not region or len(region) != 4:
                return region
            # Candidate rows are anchored immediately above the composer. OCR
            # only that lower section instead of almost the entire message pane.
            height = int(region[3])
            if height > 240:
                trim = height - 240
                region = [int(region[0]), int(region[1]) + trim, int(region[2]), 240]
            return region

        def _capture_mention_candidates(self) -> tuple[Any, list[int]] | None:
            image_processor = getattr(self.window_manager, "image_processor", None)
            send_button = self.window_manager.get_icon_position("send_button")
            if not image_processor or not send_button:
                return None
            region = self._mention_candidate_region(send_button)
            if not region:
                return None
            try:
                screenshot = image_processor.take_screenshot(region=region)
            except Exception as exc:
                self.logger.debug("截取 @ 候选区域失败: %s", exc)
                return None
            return (screenshot, region) if screenshot is not None else None

        def _capture_mention_caret_probe(
            self,
        ) -> tuple[Any, list[int], int] | None:
            image_processor = getattr(self.window_manager, "image_processor", None)
            send_button = self.window_manager.get_icon_position("send_button")
            if image_processor is None or not send_button or len(send_button) < 4:
                return None
            send_y = (int(send_button[1]) + int(send_button[3])) // 2
            x = int(getattr(self.window_manager, "MSG_TOP_X", 0) or 0)
            width = int(getattr(self.window_manager, "MSG_WIDTH", 0) or 0)
            y = send_y - _MENTION_PROBE_TOP_FROM_SEND
            height = (
                _MENTION_PROBE_TOP_FROM_SEND - _MENTION_PROBE_BOTTOM_FROM_SEND
            )
            if x <= 0 or y <= 0 or width <= 120:
                return None
            region = [x, y, width, height]
            try:
                image = image_processor.take_screenshot(region=region)
                if image is None:
                    return None
                return image, region, send_y
            except Exception as exc:
                self.logger.debug("截取 @ 光标与候选背景失败: %s", exc)
                return None

        def mention_user(self, at_str: str) -> bool:
            """Use a before/after pixel proof for the common single-result case."""
            if not at_str:
                return False
            mention_name = self._normalize_mention_name(at_str)
            if not mention_name or not self._focus_mention_composer():
                return False
            pyautogui, set_clipboard_text = _native_relay_modules()
            # This message path never preserves caller text, so clear at the
            # now-proven focus point instead of in a separate upstream pass.
            pyautogui.hotkey("ctrl", "a")
            pyautogui.press("backspace")
            baseline = self._capture_mention_caret_probe()
            pyautogui.press("at")
            time.sleep(0.2)
            after_at = self._capture_mention_caret_probe()
            if not set_clipboard_text(mention_name):
                self.logger.error("设置剪贴板文本时出错")
                return False
            pyautogui.hotkey("ctrl", "v")
            if self._wait_for_unique_mention_candidate(baseline, after_at):
                self.logger.info(
                    "Selecting pixel-proven single @ candidate %r with Enter",
                    mention_name,
                )
                pyautogui.press("enter")
                time.sleep(0.3)
                return True
            if not self._select_mention_candidate_with_enter(mention_name):
                self.logger.warning(
                    "未能确认原生 @ 候选，降级为可见昵称前缀: %s", mention_name
                )
                return self._set_plain_mention_prefix(mention_name)
            return True

        def _wait_for_unique_mention_candidate(
            self,
            baseline: tuple[Any, list[int], int] | None,
            after_at: tuple[Any, list[int], int] | None,
            *,
            timeout: float = 1.2,
        ) -> bool:
            """Poll the caret-relative proof instead of sleeping a fixed 0.5s.

            Accept only after the pasted name moved the caret beyond the bare
            ``@`` and the same selected-row proof is seen in two consecutive
            frames, so a popup that is still filtering cannot be selected.
            """
            if baseline is None:
                return False
            started = time.perf_counter()
            at_point = mention_unique_candidate_from_caret(baseline, after_at)[1]
            previous = None
            accepted = False
            result: tuple[Any, ...] = (False, None, None, None)
            while True:
                result = mention_unique_candidate_from_caret(
                    baseline, self._capture_mention_caret_probe()
                )
                matched, point = result[0], result[1]
                moved = point is not None and (at_point is None or point[0] > at_point[0])
                if matched and moved:
                    if previous == point:
                        accepted = True
                        break
                    previous = point
                else:
                    previous = None
                if time.perf_counter() - started >= timeout:
                    break
                time.sleep(0.04)
            self.logger.info(
                "@ candidate caret-relative pixel proof completed in %.3fs matched=%s "
                "point=%s before=%s after=%s",
                time.perf_counter() - started,
                accepted,
                result[1],
                result[2],
                result[3],
            )
            return accepted

        def _send_button_is_enabled(self) -> bool | None:
            send_button = self.window_manager.get_icon_position("send_button")
            image_processor = getattr(self.window_manager, "image_processor", None)
            if image_processor is None or not send_button or len(send_button) < 4:
                return None
            x = int(send_button[2]) - _SEND_BUTTON_PROBE_FROM_RIGHT
            y = int(send_button[3]) - _SEND_BUTTON_PROBE_FROM_BOTTOM
            if x <= int(send_button[0]) or y <= int(send_button[1]):
                return None
            try:
                image = image_processor.take_screenshot(region=[x, y, 1, 1])
                if image is None:
                    return None
                red, green, blue = tuple(image.convert("RGB").load()[0, 0])[:3]
            except Exception as exc:
                self.logger.debug("截取发送按钮像素失败: %s", exc)
                return None
            return green >= 150 and green - red >= 80 and green - blue >= 30

        def _composer_snapshot(self) -> tuple[int, int, bytes] | None:
            send_button = self.window_manager.get_icon_position("send_button")
            image_processor = getattr(self.window_manager, "image_processor", None)
            left = int(getattr(self.window_manager, "MSG_TOP_X", 0) or 0)
            if image_processor is None or not send_button or len(send_button) < 4 or left <= 0:
                return None
            send_y = (int(send_button[1]) + int(send_button[3])) // 2
            width = min(900, int(send_button[0]) - left - 16)
            if width < 120:
                return None
            try:
                return _image_rgb_snapshot(image_processor.take_screenshot(
                    region=[left + 8, send_y - 105, width, 75]
                ))
            except Exception as exc:
                self.logger.debug("截取输入框文字区域失败: %s", exc)
                return None

        def _stable_composer_snapshot(self, timeout: float = 0.5) -> tuple[int, int, bytes] | None:
            started = time.perf_counter()
            previous = self._composer_snapshot()
            while previous is not None and time.perf_counter() - started < timeout:
                time.sleep(0.04)
                current = self._composer_snapshot()
                if current == previous:
                    return current
                previous = current
            return previous

        def send_message(
            self,
            message: str,
            clear_input_box: bool = True,
            activate_input_box: bool = True,
        ) -> bool:
            """Paste, then click as soon as the composer proves the text arrived.

            Upstream sleeps 1.2 seconds around every paste and click. Poll the
            composer text and the send button instead. The click happens only
            after the pasted text is visible and stable, so a lagging paste
            can never send an empty or mention-only message.
            """
            try:
                if activate_input_box and not self.window_manager.activate_input_box():
                    return False
                pyautogui, set_clipboard_text = _native_relay_modules()
                if clear_input_box:
                    pyautogui.hotkey("ctrl", "a")
                    pyautogui.press("backspace")
                before = self._stable_composer_snapshot()
                if before is None or self._send_button_is_enabled() is None:
                    return super().send_message(
                        message, clear_input_box=False, activate_input_box=False
                    )
                if not set_clipboard_text(message):
                    return False
                started = time.perf_counter()
                pyautogui.hotkey("ctrl", "v")
                previous = None
                ready = False
                while time.perf_counter() - started < 1.5:
                    current = self._composer_snapshot()
                    if (
                        current is not None
                        and _snapshot_changed_columns(before, current) >= 5
                        and self._send_button_is_enabled()
                    ):
                        if current == previous:
                            ready = True
                            break
                        previous = current
                    else:
                        previous = None
                    time.sleep(0.04)
                if not ready:
                    self.logger.error("粘贴后的消息未出现在输入框，未点击发送")
                    return False
                send_button = self.window_manager.get_icon_position("send_button")
                x = (int(send_button[0]) + int(send_button[2])) // 2
                y = (int(send_button[1]) + int(send_button[3])) // 2
                pasted = time.perf_counter() - started
                _native_xfce_module()._xdotool(
                    "mousemove", "--sync", str(x), str(y), "click", "1"
                )
                clicked = time.perf_counter()
                while time.perf_counter() - clicked < 1.5:
                    if self._send_button_is_enabled() is False:
                        self.logger.info(
                            "Send button confirmed in %.3fs after paste %.3fs",
                            time.perf_counter() - clicked,
                            pasted,
                        )
                        return True
                    time.sleep(0.04)
                self.logger.warning("Send button stayed enabled after click")
                return True
            except Exception as exc:
                self.logger.error(f"发送消息时出错: {exc}")
                return False

        def _select_mention_candidate_with_enter(
            self,
            mention_name: str,
            *,
            baseline: tuple[Any, list[int], int] | None = None,
        ) -> bool:
            if baseline:
                pixel_started = time.perf_counter()
                current = self._capture_mention_caret_probe()
                pixel_matched, probe_point, before_pixel, after_pixel = (
                    mention_unique_candidate_from_caret(
                        baseline,
                        current,
                    )
                )
                self.logger.info(
                    "@ candidate caret-relative pixel proof completed in %.3fs matched=%s "
                    "point=%s before=%s after=%s",
                    time.perf_counter() - pixel_started,
                    pixel_matched,
                    probe_point,
                    before_pixel,
                    after_pixel,
                )
                if pixel_matched:
                    self.logger.info(
                        "Selecting pixel-proven single @ candidate %r with Enter",
                        mention_name,
                    )
                    try:
                        pyautogui, _set_clipboard_text = _native_relay_modules()
                        pyautogui.press("enter")
                        time.sleep(0.35)
                        return True
                    except Exception as exc:
                        self.logger.warning("按 Enter 选择唯一 @ 候选失败: %s", exc)
                        return False
            started = time.perf_counter()
            candidate = self._find_mention_candidate(mention_name)
            self.logger.info(
                "@ candidate OCR completed in %.3fs",
                time.perf_counter() - started,
            )
            if not candidate:
                return False
            best, region = candidate
            bbox = best.get("pixel_bbox") or []
            if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
                return False
            center_x = (float(bbox[0]) + float(bbox[2])) / 2
            center_y = (float(bbox[1]) + float(bbox[3])) / 2
            self.logger.info(
                "Selecting OCR-proven @ candidate %r by click bbox=%s score=%.3f",
                best.get("label"),
                bbox,
                best.get("mention_score", 0),
            )
            try:
                pyautogui, _set_clipboard_text = _native_relay_modules()
                pyautogui.click(region[0] + int(center_x), region[1] + int(center_y))
                time.sleep(0.35)
                return True
            except Exception as exc:
                self.logger.warning("点击 @ 候选失败: %s", exc)
                return False

    return NativeFastMessageSender


def mention_unique_candidate_pixel_changed(
    before: tuple[int, int, int] | None,
    after: tuple[int, int, int] | None,
) -> bool:
    """Return whether the calibrated selected-row background appeared.

    The current light theme changes the point from roughly RGB(250,250,250)
    to RGB(213,213,215).  Requiring all channels to darken avoids accepting a
    cursor/glyph colour change and deliberately falls back to OCR on doubt.
    """
    if before is None or after is None or len(before) < 3 or len(after) < 3:
        return False
    return all(
        int(before[channel]) - int(after[channel])
        >= _MENTION_UNIQUE_PIXEL_MIN_DARKENING
        for channel in range(3)
    )


def mention_unique_candidate_from_caret(
    before_capture: tuple[Any, list[int], int] | None,
    after_capture: tuple[Any, list[int], int] | None,
) -> tuple[
    bool,
    tuple[int, int] | None,
    tuple[int, int, int] | None,
    tuple[int, int, int] | None,
]:
    """Locate the typed-text caret and test the pixel 22px above it."""
    empty = (False, None, None, None)
    if before_capture is None or after_capture is None:
        return empty
    before_image, before_region, before_send_y = before_capture
    after_image, after_region, after_send_y = after_capture
    if (
        before_image is None
        or after_image is None
        or list(before_region) != list(after_region)
        or int(before_send_y) != int(after_send_y)
        or before_image.size != after_image.size
    ):
        return empty
    try:
        before = before_image.convert("RGB")
        after = after_image.convert("RGB")
        width, height = (int(value) for value in before.size)
        before_pixels = before.load()
        after_pixels = after.load()
        scan_top = max(
            0,
            int(before_send_y)
            - _MENTION_INPUT_SCAN_TOP_FROM_SEND
            - int(before_region[1]),
        )
        scan_bottom = min(
            height,
            int(before_send_y)
            - _MENTION_PROBE_BOTTOM_FROM_SEND
            - int(before_region[1]),
        )
        changed: list[tuple[int, int]] = []
        # Exclude the far-right send-button column. The input name starts at
        # the left and any changed cluster here is the typed mention/caret.
        for y in range(scan_top, scan_bottom):
            for x in range(8, max(8, min(width - 100, _MENTION_CARET_SCAN_MAX_WIDTH))):
                old = before_pixels[x, y]
                new = after_pixels[x, y]
                if max(
                    abs(int(new[channel]) - int(old[channel]))
                    for channel in range(3)
                ) >= 12:
                    changed.append((x, y))
        if not changed:
            return empty
        caret_x = max(point[0] for point in changed)
        caret_top = min(point[1] for point in changed)
        probe_y = caret_top - _MENTION_CARET_PROBE_ABOVE
        if not (0 <= caret_x < width and 0 <= probe_y < height):
            return empty
        before_pixel = tuple(int(value) for value in before_pixels[caret_x, probe_y][:3])
        after_pixel = tuple(int(value) for value in after_pixels[caret_x, probe_y][:3])
        point = (
            int(before_region[0]) + caret_x,
            int(before_region[1]) + probe_y,
        )
        return (
            mention_unique_candidate_pixel_changed(before_pixel, after_pixel),
            point,
            before_pixel,
            after_pixel,
        )
    except Exception:
        return empty


def single_mention_popup_from_diff(before: Any, after: Any) -> bool:
    """Prove that typing an @ name introduced exactly one compact result row.

    This is deliberately fail-closed. Multiple contiguous results form a
    taller popup; small animations/noise do not cover enough horizontal
    pixels. Any uncertain layout returns ``False`` and the sender falls back
    to exact-name OCR.
    """
    try:
        if before is None or after is None or before.size != after.size:
            return False
        width, height = (int(value) for value in before.size)
        if width < 120 or height < 80:
            return False
        first = list(before.convert("RGB").getdata())
        second = list(after.convert("RGB").getdata())
        if len(first) != width * height or len(second) != len(first):
            return False
        changed = bytearray(width * height)
        row_counts = [0] * height
        for index, (old, new) in enumerate(zip(first, second)):
            x = index % width
            if x < 6 or x >= width - 6:
                continue
            if max(abs(int(new[channel]) - int(old[channel])) for channel in range(3)) >= 12:
                changed[index] = 1
                row_counts[index // width] += 1
        # Ignore borders and isolated glyph/clock changes. A candidate popup
        # replaces a substantial horizontal strip near the bottom half.
        row_threshold = max(24, int(width * 0.06))
        active = [index for index, count in enumerate(row_counts) if count >= row_threshold]
        if not active:
            return False
        # Fill tiny anti-aliasing gaps, then require one compact 28-64px row.
        start = active[0]
        end = start
        bands: list[tuple[int, int]] = []
        for value in active[1:]:
            if value - end <= 3:
                end = value
            else:
                bands.append((start, end))
                start = end = value
        bands.append((start, end))
        meaningful = [(top, bottom) for top, bottom in bands if bottom - top + 1 >= 12]
        if len(meaningful) != 1:
            return False
        top, bottom = meaningful[0]
        band_height = bottom - top + 1
        if not (28 <= band_height <= 64) or (top + bottom) / 2 < height * 0.42:
            return False
        column_threshold = max(3, int(band_height * 0.12))
        columns = [
            x
            for x in range(6, width - 6)
            if sum(changed[y * width + x] for y in range(top, bottom + 1))
            >= column_threshold
        ]
        if not columns:
            return False
        changed_width = columns[-1] - columns[0] + 1
        return 90 <= changed_width <= int(width * 0.72)
    except Exception:
        return False


def image_difference_ratio(before: Any, after: Any, *, threshold: int = 12) -> float:
    """Return the fraction of pixels whose RGB channels materially changed."""
    try:
        if before is None or after is None or before.size != after.size:
            return -1.0
        first = before.convert("RGB")
        second = after.convert("RGB")
        total = int(first.size[0]) * int(first.size[1])
        if total <= 0:
            return -1.0
        changed = sum(
            max(abs(int(new[channel]) - int(old[channel])) for channel in range(3))
            >= threshold
            for old, new in zip(first.getdata(), second.getdata())
        )
        return changed / total
    except Exception:
        return -1.0


def _image_rgb_snapshot(image: Any) -> tuple[int, int, bytes] | None:
    """Return a dependency-free RGB snapshot suitable for a tiny UI cache."""
    try:
        if image is None:
            return None
        converted = image.convert("RGB")
        width, height = (int(value) for value in converted.size)
        if width <= 0 or height <= 0 or width > 2048 or height > 512:
            return None
        tobytes = getattr(converted, "tobytes", None)
        if callable(tobytes):
            pixels = bytes(tobytes())
        else:
            pixels = bytes(
                channel
                for pixel in converted.getdata()
                for channel in tuple(pixel)[:3]
            )
        if len(pixels) != width * height * 3:
            return None
        return width, height, pixels
    except Exception:
        return None


def _snapshot_changed_columns(
    before: tuple[int, int, bytes] | None,
    after: tuple[int, int, bytes] | None,
    *,
    threshold: int = 40,
) -> int:
    """Count columns with a material change between two equal-size crops.

    A blinking text caret changes at most two columns; pasted text changes
    many. This keeps the caret from passing as a completed paste.
    """
    if before is None or after is None or before[:2] != after[:2]:
        return 0
    width, height = before[:2]
    first, second = before[2], after[2]
    columns = set()
    for index in range(0, width * height * 3, 3):
        column = (index // 3) % width
        if column in columns:
            continue
        if max(abs(first[index + channel] - second[index + channel])
               for channel in range(3)) >= threshold:
            columns.add(column)
    return len(columns)


def _room_route_has_glyphs(snapshot: tuple[int, int, bytes] | None) -> bool:
    """Blank crops must never become reusable room identity proofs."""
    if snapshot is None:
        return False
    pixels = snapshot[2]
    shades = [sum(pixels[index:index + 3]) // 3 for index in range(0, len(pixels), 3)]
    if not shades:
        return False
    brightest = max(shades)
    return brightest - min(shades) >= 40 and sum(
        shade <= brightest - 40 for shade in shades
    ) >= 8


def native_queue_stats(base: Any, task_queue: Any, message_queue: Any = None) -> Any:
    """Include running sends and pending collection work in the idle proof."""
    def get_stats() -> dict[str, Any]:
        stats = base()
        # qsize() acquires this same lock. Read both counters together so a
        # worker dequeuing the last item cannot masquerade as an idle sender.
        for name, queue in (("rpa_task_queue", task_queue), ("message_queue", message_queue)):
            if queue is None:
                continue
            with queue.mutex:
                size = queue._qsize()
                unfinished = queue.unfinished_tasks
            stats[name] = {
                **stats.get(name, {}),
                "size": size,
                "empty": size == 0,
                "unfinished": unfinished,
            }
        return stats

    return get_stats


def native_async_runner_class(base: type) -> type:
    """Track submitted plugin work until collection actually finishes."""
    class NativeTrackedAsyncRunner(base):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._native_pending_lock = threading.Lock()
            self._native_pending = 0

        def pending_messages(self) -> int:
            with self._native_pending_lock:
                return self._native_pending

        def submit_task(self, message: Any, context: dict) -> Any:
            if not self.is_running:
                return super().submit_task(message, context)
            with self._native_pending_lock:
                self._native_pending += 1
            try:
                return super().submit_task(message, context)
            except Exception:
                with self._native_pending_lock:
                    self._native_pending -= 1
                raise

        async def _process_and_handle_result(self, message: Any, context: dict) -> Any:
            try:
                return await super()._process_and_handle_result(message, context)
            finally:
                with self._native_pending_lock:
                    self._native_pending -= 1

    return NativeTrackedAsyncRunner


def native_processor_service_class(base: type) -> type:
    """Report every stage between native message ingress and collector commit."""
    class NativeTrackedProcessor(base):
        def get_status(self) -> dict[str, Any]:
            pending = 0
            # Read stages in forward order. A transfer to the async runner
            # cannot disappear between reading its old and new queues.
            with self.session_queue_lock:
                queues = [self.message_queue, *self.session_queues.values()]
                for queue in queues:
                    with queue.mutex:
                        pending += queue.unfinished_tasks
            pending += self.async_runner.pending_messages()
            collectors = [
                plugin for plugin in self.plugin_manager.plugins
                if getattr(plugin, "name", "") == "group-stats-collector"
            ]
            collector_queue = getattr(collectors[0], "_queue", None) if len(collectors) == 1 else None
            worker = getattr(collectors[0], "_worker", None) if len(collectors) == 1 else None
            # handle_message hands off to this final writer queue and returns
            # immediately. An idle async runner alone does not prove commit.
            if collector_queue is None or worker is None or not worker.is_alive():
                pending = None
            else:
                with collector_queue.mutex:
                    pending += collector_queue.unfinished_tasks
            return {**super().get_status(), "pending_messages": pending}

    return NativeTrackedProcessor


def _snapshot_difference_ratio(
    reference: tuple[int, int, bytes] | None,
    image: Any,
    *,
    threshold: int = 12,
) -> float:
    """Compare UI glyphs while tolerating a tiny whole-crop displacement."""
    current = _image_rgb_snapshot(image)
    if reference is None or current is None or reference[:2] != current[:2]:
        return -1.0
    if threshold > 0 and reference[2] == current[2]:
        return 0.0
    width, height = reference[:2]
    try:
        import numpy
    except ImportError:  # pragma: no cover - production bot ships numpy
        numpy = None
    if numpy is not None:
        first_array = numpy.frombuffer(reference[2], dtype=numpy.uint8).reshape(
            height, width, 3
        ).astype(numpy.int16)
        second_array = numpy.frombuffer(current[2], dtype=numpy.uint8).reshape(
            height, width, 3
        ).astype(numpy.int16)
    best = 1.0
    # Window-manager boundary detection and font rasterisation can move the
    # same label by one or two pixels after a bot restart. Compare every small
    # translation, but keep the threshold strict enough that a changed room
    # digit cannot pass either of the two independent proofs. The unshifted
    # comparison runs first so an identical frame returns immediately.
    shifts = [(0, 0)] + [
        (shift_x, shift_y)
        for shift_y in range(-3, 4)
        for shift_x in range(-3, 4)
        if shift_x or shift_y
    ]
    for shift_x, shift_y in shifts:
        left = max(0, -shift_x)
        right = min(width, width - shift_x)
        top = max(0, -shift_y)
        bottom = min(height, height - shift_y)
        total = max(0, right - left) * max(0, bottom - top)
        if total <= 0:
            continue
        if numpy is not None:
            delta = numpy.abs(
                second_array[top + shift_y:bottom + shift_y, left + shift_x:right + shift_x]
                - first_array[top:bottom, left:right]
            ).max(axis=2)
            changed = int(numpy.count_nonzero(delta >= threshold))
        else:
            first = reference[2]
            second = current[2]
            changed = 0
            for y in range(top, bottom):
                first_row = (y * width + left) * 3
                second_row = ((y + shift_y) * width + left + shift_x) * 3
                for x in range(right - left):
                    first_offset = first_row + x * 3
                    second_offset = second_row + x * 3
                    if max(
                        abs(
                            int(second[second_offset + channel])
                            - int(first[first_offset + channel])
                        )
                        for channel in range(3)
                    ) >= threshold:
                        changed += 1
        best = min(best, changed / total)
        if best == 0.0:
            break
    return best


def native_ocr_processor_class(base: type) -> type:
    """Avoid RapidOCR's expensive short-side upscaling for small UI crops."""

    class NativeFastOCRProcessor(base):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._native_fast_ocr_lock = threading.RLock()

        def process_image(self, image_path: str = None, image: Any = None) -> list[dict]:
            size = getattr(image, "size", None)
            if (
                bool(getattr(self, "use_remote", False))
                or not isinstance(size, (tuple, list))
                or len(size) != 2
                or max(int(size[0]), int(size[1])) > 800
            ):
                return super().process_image(image_path=image_path, image=image)

            engine = getattr(self, "local_ocr", None)
            detector = getattr(engine, "text_det", None)
            if engine is None or detector is None:
                return super().process_image(image_path=image_path, image=image)

            # RapidOCR 3.2 defaults to Det.limit_type=min, which enlarged a
            # 707x96 title crop to roughly 5420x736 and took 18 seconds on the
            # two-core host. Small upright UI crops need no orientation pass
            # and must never be upscaled by their short edge.
            with self._native_fast_ocr_lock:
                original_limit_type = getattr(detector, "limit_type", "min")
                original_use_cls = bool(getattr(engine, "use_cls", True))
                detector.limit_type = "max"
                engine.use_cls = False
                try:
                    return super().process_image(image_path=image_path, image=image)
                finally:
                    detector.limit_type = original_limit_type
                    engine.use_cls = original_use_cls

    return NativeFastOCRProcessor


def native_send_text_handler_class(base: type) -> type:
    """Upgrade the bot's ``#接龙`` template into a native WeChat relay card."""

    class NativeRelaySendTextMessageHandler(base):
        def _window_size(self) -> tuple[int, int]:
            size = getattr(self.window_manager, "size_config", None)
            return int(getattr(size, "width", 0) or 0), int(
                getattr(size, "height", 0) or 0
            )

        def _relay_editor_region(self) -> tuple[int, int, int, int]:
            width, height = self._window_size()
            left = max(0, int(getattr(self.window_manager, "MSG_TOP_X", 0) or 0) - 100)
            top = max(
                int(getattr(self.window_manager, "TITLE_BAR_HEIGHT", 0) or 0),
                int(height * 0.22),
            )
            return left, top, max(1, width - left), max(1, int(height * 0.58))

        def _composer_region(self) -> tuple[int, int, int, int]:
            width, height = self._window_size()
            left = int(getattr(self.window_manager, "MSG_TOP_X", 0) or 0)
            top = int(getattr(self.window_manager, "MSG_TOP_Y", 0) or 0) + int(
                getattr(self.window_manager, "MSG_HEIGHT", 0) or 0
            )
            # The relay suggestion opens beside the caret at the composer's
            # left edge. Stay under RapidOCR's fast small-crop limit.
            return (
                left,
                top,
                max(1, min(width - left, _COMPOSER_OCR_MAX_WIDTH)),
                max(1, height - top),
            )

        def _find_text(self, text: str, region: tuple[int, int, int, int], *, fuzzy: int) -> list:
            return self.ui_helper.find_text_elements(
                text=text,
                region=region,
                fuzzy=fuzzy,
                save_path="/config/runtime_images/native_relay_ocr.png",
            )

        def _relay_layout_key(self, name: str = "") -> tuple[int, ...]:
            width, height = self._window_size()
            if name == "submit":
                # The relay editor is centred on the WeChat window, so the
                # main window and a fullscreen room window share its layout.
                return (width, height)
            return (
                width,
                height,
                int(getattr(self.window_manager, "MSG_TOP_X", 0) or 0),
                int(getattr(self.window_manager, "MSG_TOP_Y", 0) or 0),
                int(getattr(self.window_manager, "MSG_WIDTH", 0) or 0),
                int(getattr(self.window_manager, "MSG_HEIGHT", 0) or 0),
            )

        def _cached_relay_bbox(self, name: str) -> list[int] | None:
            cache = getattr(self, "_relay_bbox_cache", None)
            entry = cache.get(name) if isinstance(cache, dict) else None
            if not entry or entry[0] != self._relay_layout_key(name):
                return None
            value = entry[1]
            if not isinstance(value, (list, tuple)) or len(value) != 4:
                return None
            return [int(item) for item in value]

        def _remember_relay_bbox(self, name: str, bbox: Any) -> None:
            if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                return
            cache = getattr(self, "_relay_bbox_cache", None)
            if not isinstance(cache, dict):
                cache = {}
                self._relay_bbox_cache = cache
            cache[name] = (self._relay_layout_key(name), [int(item) for item in bbox])

        def _relay_reference_path(self, name: str) -> Path:
            digest = hashlib.sha256(
                f"relay-v1\0{name}\0{self._relay_layout_key(name)}".encode("utf-8")
            ).hexdigest()[:24]
            return _ROOM_ROUTE_REFERENCE_DIR / f"{digest}.relay-{name}.json"

        def _load_relay_reference(
            self, name: str,
        ) -> tuple[list[int], tuple[int, int, int, int], tuple[int, int, bytes]] | None:
            """Load an OCR-proven relay control and its pixel proof from disk."""
            references = getattr(self, "_relay_references", None)
            if not isinstance(references, dict):
                references = {}
                self._relay_references = references
            key = (name, self._relay_layout_key(name))
            if key in references:
                return references[key]
            value = None
            try:
                data = json.loads(self._relay_reference_path(name).read_text(encoding="utf-8"))
                bbox = [int(item) for item in data["bbox"]]
                region = tuple(int(item) for item in data["region"])
                width, height = int(data["width"]), int(data["height"])
                pixels = zlib.decompress(base64.b64decode(data["pixels"]))
                if (
                    len(bbox) != 4
                    or len(region) != 4
                    or (width, height) != region[2:]
                    or len(pixels) != width * height * 3
                ):
                    raise ValueError("invalid relay reference payload")
                snapshot = (width, height, pixels)
                if not _room_route_has_glyphs(snapshot):
                    raise ValueError("relay reference contains no glyphs")
                value = (bbox, region, snapshot)
            except FileNotFoundError:
                pass
            except Exception as exc:
                self.logger.warning("Ignoring invalid relay %s reference: %s", name, exc)
            references[key] = value
            return value

        def _save_relay_reference(
            self,
            name: str,
            bbox: list[int],
            region: tuple[int, int, int, int],
            snapshot: tuple[int, int, bytes],
        ) -> None:
            references = getattr(self, "_relay_references", None)
            if not isinstance(references, dict):
                references = {}
                self._relay_references = references
            value = ([int(item) for item in bbox], tuple(int(item) for item in region), snapshot)
            references[(name, self._relay_layout_key(name))] = value
            try:
                path = self._relay_reference_path(name)
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                temporary = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
                temporary.write_text(json.dumps({
                    "bbox": value[0],
                    "region": list(value[1]),
                    "width": snapshot[0],
                    "height": snapshot[1],
                    "pixels": base64.b64encode(zlib.compress(snapshot[2], 6)).decode("ascii"),
                }), encoding="utf-8")
                os.chmod(temporary, 0o600)
                os.replace(temporary, path)
            except Exception as exc:
                self.logger.warning("Unable to persist relay %s reference: %s", name, exc)

        def _forget_relay_reference(self, name: str) -> None:
            references = getattr(self, "_relay_references", None)
            if isinstance(references, dict):
                references[(name, self._relay_layout_key(name))] = None
            try:
                self._relay_reference_path(name).unlink(missing_ok=True)
            except OSError as exc:
                self.logger.warning("Unable to remove relay %s reference: %s", name, exc)

        def _click_bbox(self, bbox: list[int]) -> None:
            """Click a proven control directly; upstream adds a slow human-like move."""
            x = (int(bbox[0]) + int(bbox[2])) // 2
            y = (int(bbox[1]) + int(bbox[3])) // 2
            _native_xfce_module()._xdotool("mousemove", "--sync", str(x), str(y), "click", "1")
            time.sleep(0.05)

        def _relay_submit_region(self, bbox: list[int]) -> tuple[int, int, int, int]:
            """Keep submit checks around the live button, rather than the whole modal."""
            width, height = self._window_size()
            left, top, right, bottom = bbox
            if not (0 <= left < right <= width and 0 <= top < bottom <= height):
                return self._relay_editor_region()
            crop_width = min(width, max(160, right - left + 48))
            crop_height = min(height, max(64, bottom - top + 24))
            x = min(max(0, (left + right - crop_width) // 2), width - crop_width)
            y = min(max(0, (top + bottom - crop_height) // 2), height - crop_height)
            return x, y, crop_width, crop_height

        def _relay_submit_pixel_region(self, bbox: list[int]) -> tuple[int, int, int, int] | None:
            # This sample was selected on the 1920x1916 editor. A different
            # layout/button position must be calibrated through OCR instead.
            if (
                os.environ.get("WECHAT_RELAY_SUBMIT_PIXEL_CONFIRMED") != "1"
                or self._window_size() != (1920, 1916)
                or len(bbox) != 4
                or any(abs(int(value) - expected) > 3 for value, expected in zip(
                    bbox, (861, 1270, 923, 1291)
                ))
            ):
                return None
            return 863, 1271, 28, 15

        def _capture_relay_submit_pixels(self, region: tuple[int, int, int, int]) -> Any:
            try:
                return self.image_processor.take_screenshot(region=list(region))
            except Exception as exc:
                self.logger.warning("Native relay submit pixel capture failed: %s", exc)
                return None

        @staticmethod
        def _relay_submit_pixel_counts(snapshot: Any) -> tuple[int, int]:
            if snapshot is None or snapshot[:2] != (28, 15):
                return 0, 0
            pixels = snapshot[2]
            green = light = 0
            for index in range(0, len(pixels), 3):
                red, green_value, blue = pixels[index:index + 3]
                green += (red <= 100 and 100 <= green_value <= 230 and blue <= 170
                          and green_value - red >= 40 and green_value - blue >= 25)
                light += (
                    min(red, green_value, blue) >= 190
                    and max(red, green_value, blue) - min(red, green_value, blue) <= 40
                )
            return green, light

        def _relay_submit_has_enabled_glyphs(self, snapshot: Any) -> bool:
            green, light = self._relay_submit_pixel_counts(snapshot)
            # Reject an empty green rectangle as well as a grey/disabled crop.
            return green >= 105 and light >= 8

        def _remember_relay_submit_pixels(self, bbox: list[int]) -> None:
            self._relay_submit_pixel_reference = None
            region = self._relay_submit_pixel_region(bbox)
            if region is None:
                return
            snapshot = _image_rgb_snapshot(self._capture_relay_submit_pixels(region))
            if self._relay_submit_has_enabled_glyphs(snapshot):
                self._relay_submit_pixel_reference = (
                    self._relay_layout_key("submit"), tuple(bbox), region, snapshot
                )
                self._save_relay_reference("submit", list(bbox), region, snapshot)

        def _restore_relay_submit_reference(self) -> list[int] | None:
            """Reuse a submit button proven before the last bot restart."""
            reference = self._load_relay_reference("submit")
            if reference is None:
                return None
            bbox, region, snapshot = reference
            if self._relay_submit_pixel_region(bbox) != tuple(region):
                return None
            self._remember_relay_bbox("submit", bbox)
            self._relay_submit_pixel_reference = (
                self._relay_layout_key("submit"), tuple(bbox), tuple(region), snapshot
            )
            return list(bbox)

        def _relay_submit_pixels_match(self, bbox: list[int]) -> bool:
            reference = getattr(self, "_relay_submit_pixel_reference", None)
            region = self._relay_submit_pixel_region(bbox)
            if reference is None or region is None or reference[:3] != (
                self._relay_layout_key("submit"), tuple(bbox), region
            ):
                return False
            current = _image_rgb_snapshot(self._capture_relay_submit_pixels(region))
            if not self._relay_submit_has_enabled_glyphs(current):
                return False
            previous = reference[3][2]
            pixels = current[2]
            # Keep the selected sample fixed; do not shift a partial glyph to
            # make it fit. Only tiny rasterisation noise is tolerated.
            changed = sum(
                max(abs(previous[index + channel] - pixels[index + channel])
                    for channel in range(3)) >= 12
                for index in range(0, len(pixels), 3)
            )
            difference = changed / (28 * 15)
            self.logger.info("Native relay submit pixel match: %s difference=%.2f%%",
                             difference <= 0.005, difference * 100)
            return difference <= 0.005

        def _find_relay_submit_bbox(self) -> list[int] | None:
            cached = self._cached_relay_bbox("submit")
            if cached is None:
                cached = self._restore_relay_submit_reference()
            if cached is not None:
                if self._relay_submit_pixels_match(cached):
                    return cached
                self._relay_submit_pixel_reference = None
                buttons = self._find_text(
                    "发起接龙", self._relay_submit_region(cached), fuzzy=90
                )
                if len(buttons) == 1:
                    bbox = buttons[0]["pixel_bbox"]
                    self._remember_relay_bbox("submit", bbox)
                    self._remember_relay_submit_pixels(bbox)
                    self.logger.info("Verified cached native relay submit coordinate")
                    return bbox
                self.logger.warning("Cached native relay submit button needs recalibration")
            buttons = self._find_text("发起接龙", self._relay_editor_region(), fuzzy=90)
            if len(buttons) != 1:
                self.logger.error(
                    "Native relay submit button not unique: count=%s", len(buttons)
                )
                return None
            bbox = buttons[0]["pixel_bbox"]
            self._remember_relay_bbox("submit", bbox)
            self._remember_relay_submit_pixels(bbox)
            return bbox

        def _wait_for_relay_editor(self) -> None:
            """Wait until the editor's submit button is painted, not a fixed 0.8s."""
            bbox = self._cached_relay_bbox("submit") or [861, 1270, 923, 1291]
            region = self._relay_submit_pixel_region(bbox)
            if region is None:
                time.sleep(max(0.8, float(self.window_manager.action_delay)))
                return
            started = time.perf_counter()
            while time.perf_counter() - started < 2.5:
                snapshot = _image_rgb_snapshot(self._capture_relay_submit_pixels(region))
                if self._relay_submit_has_enabled_glyphs(snapshot):
                    # Let the prefilled fields settle before the first click.
                    time.sleep(0.1)
                    self.logger.info(
                        "Native relay editor visible after %.3fs",
                        time.perf_counter() - started,
                    )
                    return
                time.sleep(0.05)
            self.logger.warning("Native relay editor submit button was not seen")

        def _wait_for_relay_submit_closed(self, bbox: list[int]) -> bool | None:
            """Return True once no submit-button green remains at its location."""
            region = self._relay_submit_pixel_region(bbox)
            if region is None:
                return None
            started = time.perf_counter()
            absent = 0
            while time.perf_counter() - started < 1.5:
                green, _light = self._relay_submit_pixel_counts(
                    _image_rgb_snapshot(self._capture_relay_submit_pixels(region))
                )
                # Hover/pressed states are still green; only a vanished button
                # in two consecutive frames proves the editor closed.
                absent = absent + 1 if green < 20 else 0
                if absent >= 2:
                    self.logger.info(
                        "Native relay editor closed after %.3fs",
                        time.perf_counter() - started,
                    )
                    return True
                time.sleep(0.05)
            return False

        def _relay_suggestion_region(self, bbox: list[int]) -> tuple[int, int, int, int]:
            return (
                max(0, int(bbox[0]) - 4),
                max(0, int(bbox[1]) - 4),
                int(bbox[2]) - int(bbox[0]) + 8,
                int(bbox[3]) - int(bbox[1]) + 8,
            )

        def _remember_relay_suggestion(self, bbox: list[int]) -> None:
            image_processor = getattr(self, "image_processor", None)
            if image_processor is None:
                return
            region = self._relay_suggestion_region(bbox)
            try:
                snapshot = _image_rgb_snapshot(image_processor.take_screenshot(region=list(region)))
            except Exception as exc:
                self.logger.debug("Native relay suggestion capture failed: %s", exc)
                return
            if _room_route_has_glyphs(snapshot):
                self._save_relay_reference("suggest", list(bbox), region, snapshot)

        def _wait_for_relay_suggestion(self, timeout: float = 2.0) -> list[int] | None:
            """Poll the calibrated suggestion glyphs instead of sleeping 1.5s."""
            image_processor = getattr(self, "image_processor", None)
            reference = self._load_relay_reference("suggest")
            if image_processor is None or reference is None:
                return None
            bbox, region, snapshot = reference
            started = time.perf_counter()
            difference = -1.0
            while time.perf_counter() - started < timeout:
                try:
                    image = image_processor.take_screenshot(region=list(region))
                except Exception:
                    image = None
                difference = _snapshot_difference_ratio(snapshot, image)
                if 0 <= difference <= _ROOM_ROUTE_MAX_DIFFERENCE:
                    self.logger.info(
                        "Native relay suggestion pixel match after %.3fs",
                        time.perf_counter() - started,
                    )
                    return list(bbox)
                time.sleep(0.05)
            self.logger.warning(
                "Native relay suggestion pixels did not appear: difference=%.2f%%",
                difference * 100 if difference >= 0 else -1.0,
            )
            return None

        def _type_relay_marker(self) -> bool:
            pyautogui, set_clipboard_text = _native_relay_modules()
            # A full paste is only ordinary text in WeChat 4.1.13. Generate
            # distinct input events for the marker so its native suggestion
            # appears, while keeping Chinese input reliable via the clipboard.
            _native_xfce_module()._xdotool("type", "--delay", "80", "#")
            if not set_clipboard_text("接龙"):
                return False
            pyautogui.hotkey("ctrl", "v")
            pyautogui.press("space")
            pyautogui.press("backspace")
            return True

        def _cancel_relay_editor(self) -> None:
            try:
                matches = self._find_text("取消", self._relay_editor_region(), fuzzy=90)
                if matches:
                    self._click_bbox(matches[-1]["pixel_bbox"])
                    time.sleep(max(0.4, float(self.window_manager.action_delay)))
            except Exception as exc:
                self.logger.warning("Failed to close native relay editor: %s", exc)

        def _wait_for_clipboard_text(self, value: str) -> bool:
            expected = value.replace("\r\n", "\n").replace("\r", "\n")
            for _attempt in range(20):
                actual = _native_clipboard_text().replace("\r\n", "\n").replace("\r", "\n")
                if actual == expected:
                    return True
                time.sleep(0.05)
            return False

        def _fill_field(self, x: int, y: int, value: str) -> bool:
            pyautogui, set_clipboard_text = _native_relay_modules()
            for _attempt in range(2):
                pyautogui.click(x, y)
                pyautogui.hotkey("ctrl", "a")
                pyautogui.press("delete")
                # xclip ownership and WeChat's paste are both asynchronous.
                # A successful clipboard write alone does not prove that the
                # first roster row received the captain rather than the title.
                if not set_clipboard_text(value) or not self._wait_for_clipboard_text(value):
                    continue
                pyautogui.hotkey("ctrl", "v")
                time.sleep(0.3)
                if self._relay_field_matches(x, y, value):
                    return True
                self.logger.warning("Native relay field readback mismatch; retrying")
            self.logger.error("Native relay field could not be verified")
            return False

        def _relay_field_matches(self, x: int, y: int, value: str) -> bool:
            pyautogui, set_clipboard_text = _native_relay_modules()
            pyautogui.click(x, y)
            pyautogui.hotkey("ctrl", "a")
            # Clear the clipboard before copying back: otherwise a failed
            # copy would leave the expected paste text and falsely pass.
            if not set_clipboard_text("") or not self._wait_for_clipboard_text(""):
                return False
            pyautogui.hotkey("ctrl", "c")
            matches = self._wait_for_clipboard_text(value)
            pyautogui.press("right")
            return matches

        def _focus_and_clear_composer(self) -> bool:
            width, height = self._window_size()
            left = int(getattr(self.window_manager, "MSG_TOP_X", 0) or 0)
            message_width = int(getattr(self.window_manager, "MSG_WIDTH", 0) or 0)
            top = int(getattr(self.window_manager, "MSG_TOP_Y", 0) or 0) + int(
                getattr(self.window_manager, "MSG_HEIGHT", 0) or 0
            )
            if width < 700 or height < 900 or message_width <= 0 or top <= 0:
                return False
            # Use the lower text area, not the toolbar. On 4.1.13 upstream's
            # send-button-derived focus point occasionally leaves focus in the
            # conversation pane even though activate_input_box returns True.
            x = left + max(60, message_width // 3)
            y = max(top + 60, height - 90)
            xfce = _native_xfce_module()
            xfce._xdotool("mousemove", "--sync", str(x), str(y))
            xfce._xdotool("click", "1")
            pyautogui, _set_clipboard_text = _native_relay_modules()
            pyautogui.hotkey("ctrl", "a")
            pyautogui.press("backspace")
            time.sleep(0.12)
            return True

        def _relay_field_x(self) -> int:
            width, _height = self._window_size()
            if width >= 1200:
                # The editor is centred on the window; its text fields start
                # 157px left of centre in both the main and room windows.
                return width // 2 - 157
            return int(getattr(self.window_manager, "MSG_TOP_X", 0) or 0) + int(
                int(getattr(self.window_manager, "MSG_WIDTH", 0) or 0) * 0.31
            )

        def _execute_native_relay(self, action: Any, description: str, first_entry: str) -> bool:
            if not action.target or not action.is_chatroom or action.at_user_name:
                self.logger.error("Native relay requires an unmentioned group target")
                return False
            if not self.window_manager.switch_session(action.target):
                return False

            editor_open = False
            try:
                if not self._focus_and_clear_composer():
                    return False
                typed = time.perf_counter()
                if not self._type_relay_marker():
                    self._focus_and_clear_composer()
                    return False
                suggestion = self._wait_for_relay_suggestion()
                if suggestion is None:
                    remaining = max(1.5, float(self.window_manager.action_delay)) - (
                        time.perf_counter() - typed
                    )
                    if remaining > 0:
                        time.sleep(remaining)
                    suggestions = self._find_text(
                        "编辑接龙表格", self._composer_region(), fuzzy=78
                    )
                    if len(suggestions) != 1:
                        self.logger.error(
                            "Native relay editor suggestion not unique: count=%s",
                            len(suggestions),
                        )
                        self._forget_relay_reference("suggest")
                        self._focus_and_clear_composer()
                        return False
                    suggestion = [int(value) for value in suggestions[0]["pixel_bbox"]]
                    self._remember_relay_suggestion(suggestion)
                self._click_bbox(suggestion)
                editor_open = True
                self._wait_for_relay_editor()

                width, height = self._window_size()
                if width < 700 or height < 900:
                    self.logger.error("Native relay editor window is too small: %sx%s", width, height)
                    return False
                field_x = self._relay_field_x()
                if not self._fill_field(field_x, int(height * 0.385), description):
                    return False
                if not self._fill_field(field_x, int(height * 0.471), first_entry):
                    return False
                # Recheck both fields together so a missed focus/click cannot
                # overwrite the description while appearing to fill row 1.
                if not all(
                    self._relay_field_matches(field_x, int(height * ratio), value)
                    for ratio, value in ((0.385, description), (0.471, first_entry))
                ):
                    self.logger.error("Native relay description/first entry verification failed")
                    return False

                submit_bbox = self._find_relay_submit_bbox()
                if submit_bbox is None:
                    return False
                self._click_bbox(submit_bbox)
                closed = self._wait_for_relay_submit_closed(submit_bbox)
                if closed is None:
                    time.sleep(max(0.6, float(self.window_manager.action_delay)))
                if not closed:
                    remaining = self._find_text(
                        "发起接龙", self._relay_submit_region(submit_bbox), fuzzy=90
                    )
                    if remaining:
                        # Retry only the unique button still visible at its
                        # live, verified location. Once that button has been
                        # clicked, do not OCR the modal yet again: WeChat
                        # 4.1.13 can keep the editor painted briefly even
                        # though the native relay row is already committed.
                        if len(remaining) == 1:
                            bbox = remaining[0]["pixel_bbox"]
                            self._remember_relay_bbox("submit", bbox)
                            self._click_bbox(bbox)
                            time.sleep(max(0.6, float(self.window_manager.action_delay)))
                        else:
                            self.logger.error("Native relay editor remained open after submit")
                            return False
                editor_open = False
                self.logger.info("Native WeChat relay submitted to %s", action.target)
                return True
            finally:
                if editor_open:
                    self._cancel_relay_editor()

        def _execute_mention_text(self, action: Any) -> bool:
            """Upstream clears twice and sleeps around the mention; do it once."""
            try:
                if not action.target:
                    self.logger.error("SendTextMessageAction target is empty")
                    return False
                if not self.window_manager.switch_session(action.target):
                    return False
                sender = self.controller.message_sender
                if not sender.mention_user(action.at_user_name):
                    self.logger.error(
                        "Failed to mention user before sending text: %s",
                        action.at_user_name,
                    )
                    return False
                return sender.send_message(
                    action.content, clear_input_box=False, activate_input_box=False
                )
            finally:
                self._cleanup()

        def execute(self, action: Any) -> bool:
            success = False
            manager = getattr(self, "window_manager", None)
            try:
                parsed = parse_native_relay_template(action.content)
                if parsed is None:
                    if getattr(action, "at_user_name", None):
                        success = self._execute_mention_text(action)
                    else:
                        success = super().execute(action)
                else:
                    try:
                        success = self._execute_native_relay(action, *parsed)
                    finally:
                        self._cleanup()
                if success:
                    marker = getattr(manager, "mark_session_action_success", None)
                    if callable(marker):
                        marker(str(getattr(action, "target", "") or ""))
                return success
            finally:
                if not success:
                    invalidate = getattr(manager, "_invalidate_verified_session", None)
                    if callable(invalidate):
                        invalidate()

    return NativeRelaySendTextMessageHandler


def native_window_manager_class(base: type) -> type:
    class NativeStableRoomWindowManager(base):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._recent_verified_target = ""
            self._recent_verified_at = 0.0
            self._recent_verified_window_id = ""
            self._recent_verified_title = None
            self._room_route_references: dict[
                tuple[str, str, tuple[int, ...]], tuple[int, int, bytes] | None
            ] = {}
            # Serialises RPA actions with the startup room-window bootstrap,
            # which runs in upstream's WindowInitLoop thread.
            self._rpa_ui_lock = threading.RLock()
            self._main_layout: dict[str, int] | None = None
            self._room_layout_active = False
            self._room_windows: dict[str, str] = {}
            self._room_window_route: tuple[str, str] | None = None
            self._room_window_missing = False
            self._room_window_bootstrap_at = 0.0
            self._room_window_refresh_running = False

        def _fullscreen_enabled(self) -> bool:
            """Return whether native Linux should occupy the complete display."""
            config = getattr(self, "rpa_config", {}) or {}
            window = config.get("window", {}) if isinstance(config, dict) else {}
            value = window.get("fullscreen", False) if isinstance(window, dict) else False
            if isinstance(value, str):
                return value.strip().lower() in {"1", "true", "yes", "on"}
            return bool(value)

        def _target_window_size(self) -> tuple[int, int]:
            """Use the complete X11 display as the fullscreen target."""
            if not self._fullscreen_enabled():
                return super()._target_window_size()
            display_w, display_h = self._display_size()
            if display_w <= 0 or display_h <= 0:
                self.last_window_state = "display_geometry_unavailable"
                self.logger.warning(
                    "Cannot enter fullscreen WeChat mode without display geometry: %sx%s",
                    display_w,
                    display_h,
                )
                return 0, 0
            self.target_window_size = (int(display_w), int(display_h))
            self.size_config.width = int(display_w)
            self.size_config.height = int(display_h)
            return self.target_window_size

        def _resize_wechat_window(
            self, wid: str, target_w: int, target_h: int
        ) -> dict[str, int] | None:
            """Enter EWMH fullscreen and verify the resulting X11 geometry."""
            if not self._fullscreen_enabled():
                return super()._resize_wechat_window(wid, target_w, target_h)
            config = getattr(self, "rpa_config", {}) or {}
            window_config = config.get("window", {}) if isinstance(config, dict) else {}
            tolerance = int(
                window_config.get("size_tolerance", 8)
                if isinstance(window_config, dict)
                else 8
            )
            xfce = _native_xfce_module()
            for attempt in range(1, 4):
                fallback_resize = False
                try:
                    result = xfce._run("xdotool", "windowactivate", "--sync", wid)
                    if result is not None and int(getattr(result, "returncode", 0)) != 0:
                        raise RuntimeError("xdotool windowactivate failed")
                    # Clear both states first. Re-adding fullscreen is
                    # deterministic even when a previous login left a normal
                    # maximized or fullscreen state behind.
                    result = xfce._run(
                        "wmctrl", "-ir", wid,
                        "-b", "remove,maximized_vert,maximized_horz,fullscreen",
                    )
                    if result is not None and int(getattr(result, "returncode", 0)) != 0:
                        raise RuntimeError("wmctrl fullscreen reset failed")
                    result = xfce._run("wmctrl", "-ir", wid, "-b", "add,fullscreen")
                    if result is not None and int(getattr(result, "returncode", 0)) != 0:
                        raise RuntimeError("wmctrl fullscreen enable failed")
                except (FileNotFoundError, RuntimeError) as exc:
                    fallback_resize = True
                    self.logger.warning(
                        "Failed to request fullscreen WeChat window on attempt %s: %s",
                        attempt,
                        exc,
                    )
                except Exception as exc:
                    fallback_resize = True
                    self.logger.warning(
                        "Unexpected fullscreen WeChat resize error on attempt %s: %s",
                        attempt,
                        exc,
                    )

                if fallback_resize:
                    # xdotool remains useful when wmctrl is absent or Openbox
                    # rejects an EWMH state request.
                    xfce._run("xdotool", "windowmove", "--sync", wid, "0", "0")
                    xfce._run(
                        "xdotool", "windowsize", "--sync", wid,
                        str(target_w), str(target_h),
                    )
                time.sleep(max(float(getattr(self, "action_delay", 0.3)), 0.5))
                geometry = self._window_geometry(wid)
                if geometry and (
                    abs(int(geometry.get("x", 0))) <= tolerance
                    and abs(int(geometry.get("y", 0))) <= tolerance
                    and abs(int(geometry.get("width", 0)) - target_w) <= tolerance
                    and abs(int(geometry.get("height", 0)) - target_h) <= tolerance
                ):
                    return geometry

                # A successful EWMH request can still be applied late by the
                # window manager. On the next pass use the exact-size fallback
                # so the final verification cannot silently accept stale bounds.
                if not fallback_resize:
                    xfce._run("xdotool", "windowmove", "--sync", wid, "0", "0")
                    xfce._run(
                        "xdotool", "windowsize", "--sync", wid,
                        str(target_w), str(target_h),
                    )
                self.logger.warning(
                    "Fullscreen WeChat attempt %s did not reach display %sx%s: got %s",
                    attempt,
                    target_w,
                    target_h,
                    geometry,
                )
            return self._window_geometry(wid)

        def _room_route_search_region(self) -> list[int]:
            """Capture all four remark glyphs, including the room number.

            The search overlay has a fixed left inset. Detected sidebar edges
            vary with chat content and must not shift this glyph crop.
            """
            return list(_ROOM_ROUTE_SEARCH_REGION)

        def _room_route_title_region(self) -> list[int]:
            """Return the title proof region relative to the message pane."""
            msg_top_x = int(getattr(self, "MSG_TOP_X", 0) or 0)
            if msg_top_x <= 0:
                return list(_ROOM_ROUTE_TITLE_REGION)
            return [msg_top_x + 16, _ROOM_ROUTE_TITLE_REGION[1], *_ROOM_ROUTE_TITLE_REGION[2:]]

        def _room_route_result_click(self) -> tuple[int, int]:
            sidebar = int(getattr(self, "SIDE_BAR_WIDTH", 0) or 0)
            if sidebar <= 0:
                return _ROOM_ROUTE_RESULT_CLICK
            return sidebar + 93, _ROOM_ROUTE_RESULT_CLICK[1]

        def _room_route_reference_path(self, target: str, area: str) -> Path:
            region = (self._room_route_title_region() if area == "title"
                      else self._room_route_search_region())
            digest = hashlib.sha256(
                f"v3\0{target}\0{region}".encode("utf-8")
            ).hexdigest()[:24]
            return _ROOM_ROUTE_REFERENCE_DIR / f"{digest}.{area}.rgbz"

        def _room_route_reference_key(
            self, target: str, area: str,
        ) -> tuple[str, str, tuple[int, ...]]:
            region = (self._room_route_title_region() if area == "title"
                      else self._room_route_search_region())
            return target, area, tuple(int(value) for value in region)

        def _load_room_route_reference(
            self,
            target: str,
            area: str,
        ) -> tuple[int, int, bytes] | None:
            key = self._room_route_reference_key(target, area)
            if key in self._room_route_references:
                return self._room_route_references[key]
            reference = None
            try:
                payload = self._room_route_reference_path(target, area).read_bytes()
                if payload[:4] != _ROOM_ROUTE_REFERENCE_MAGIC or len(payload) < 12:
                    raise ValueError("unsupported room-route reference")
                width, height = struct.unpack(">II", payload[4:12])
                if width <= 0 or height <= 0 or width > 2048 or height > 512:
                    raise ValueError("invalid room-route reference dimensions")
                pixels = zlib.decompress(payload[12:])
                if len(pixels) != width * height * 3:
                    raise ValueError("invalid room-route reference payload")
                reference = (width, height, pixels)
                if not _room_route_has_glyphs(reference):
                    raise ValueError("room-route reference contains no title glyphs")
            except FileNotFoundError:
                pass
            except Exception as exc:
                reference = None
                self.logger.warning(
                    "Ignoring invalid room-route pixel reference: target=%s area=%s error=%s",
                    target,
                    area,
                    exc,
                )
            self._room_route_references[key] = reference
            return reference

        def _remember_room_route_reference(
            self,
            target: str,
            area: str,
            image: Any,
        ) -> None:
            reference = _image_rgb_snapshot(image)
            if not _room_route_has_glyphs(reference):
                return
            key = self._room_route_reference_key(target, area)
            self._room_route_references[key] = reference
            try:
                path = self._room_route_reference_path(target, area)
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                payload = (
                    _ROOM_ROUTE_REFERENCE_MAGIC
                    + struct.pack(">II", reference[0], reference[1])
                    + zlib.compress(reference[2], level=6)
                )
                temporary = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
                temporary.write_bytes(payload)
                os.chmod(temporary, 0o600)
                os.replace(temporary, path)
            except Exception as exc:
                # The in-memory cache still saves OCR work for this process;
                # inability to persist it must not make message sending fail.
                self.logger.warning(
                    "Unable to persist room-route pixel reference: target=%s area=%s error=%s",
                    target,
                    area,
                    exc,
                )

        def _forget_room_route_reference(self, target: str, area: str) -> None:
            """Discard a stale pixel calibration so the next route can relearn it."""
            self._room_route_references[self._room_route_reference_key(target, area)] = None
            try:
                self._room_route_reference_path(target, area).unlink(missing_ok=True)
            except OSError as exc:
                self.logger.warning(
                    "Unable to remove stale room-route reference: "
                    "target=%s area=%s error=%s",
                    target,
                    area,
                    exc,
                )

        def _wait_for_room_route_reference(
            self,
            target: str,
            area: str,
            capture: Any,
            *,
            attempts: int = 4,
            interval: float = 0.12,
        ) -> tuple[bool, Any | None, float]:
            reference = self._load_room_route_reference(target, area)
            if reference is None:
                return False, capture(), -1.0
            image = None
            difference = -1.0
            for attempt in range(max(1, attempts)):
                image = capture()
                difference = _snapshot_difference_ratio(reference, image)
                if 0 <= difference <= _ROOM_ROUTE_MAX_DIFFERENCE:
                    return True, image, difference
                if attempt + 1 < attempts:
                    time.sleep(interval)
            return False, image, difference

        def _invalidate_verified_session(self) -> None:
            self._recent_verified_target = ""
            self._recent_verified_at = 0.0
            self._recent_verified_window_id = ""
            self._recent_verified_title = None
            self.last_switch_session = None
            self.last_switch_session_time = None
            self.current_session_name = ""

        def mark_session_action_success(self, target: str) -> None:
            target = str(target or "").strip()
            if not target:
                return
            if self._room_window_route is not None:
                # A room-window send proves nothing about the main window's
                # selected chat, so never let it seed the main-window cache.
                self._recent_verified_target = ""
                self._recent_verified_at = 0.0
                return
            self._recent_verified_target = target
            self._recent_verified_at = time.monotonic()
            self._recent_verified_window_id = str(getattr(self, "window_id", "") or "")
            self._recent_verified_title = _image_rgb_snapshot(
                self._current_session_title_image(target)
            )

        def _can_reuse_verified_session(self, target: str) -> bool:
            target = str(target or "").strip()
            age = time.monotonic() - float(self._recent_verified_at or 0.0)
            if (
                not target
                or target != self._recent_verified_target
                or age < 0
                or age > _RECENT_VERIFIED_SESSION_SECONDS
            ):
                return False
            window_id = str(getattr(self, "window_id", "") or "")
            same_window = (
                bool(self._recent_verified_window_id)
                and bool(window_id)
                and self._recent_verified_window_id == window_id
            )
            if not same_window:
                self._invalidate_verified_session()
                return False
            reference = self._recent_verified_title
            difference = _snapshot_difference_ratio(
                reference, self._current_session_title_image(target)
            ) if _room_route_has_glyphs(reference) else -1.0
            if not 0 <= difference <= _ROOM_ROUTE_MAX_DIFFERENCE:
                self._invalidate_verified_session()
                return False
            return True

        def _dismiss_stale_file_choosers(self) -> int:
            """Close only known orphaned transient windows before an RPA action.

            A timed-out file send can leave GTK's modal chooser above WeChat.
            An interrupted global-search probe can likewise leave a large
            secondary window covering the conversation title and composer.
            Subsequent room-search keystrokes then land in its filename field.
            Match exact chooser titles and only non-main, desktop-sized WeChat
            windows; never close the 280x380 login/confirmation window.
            """
            titles = {"选择文件", "打开文件", "Select File", "Open File"}
            closed = 0
            try:
                windows = self._all_managed_windows()
            except Exception as exc:
                debug = getattr(self.logger, "debug", None)
                if callable(debug):
                    debug("Unable to inspect stale file choosers: %s", exc)
                return 0
            wechat_geometries: dict[str, dict[str, int]] = {}
            for window in windows:
                if str(getattr(window, "title", "") or "").strip() != "微信":
                    continue
                window_id = str(getattr(window, "id", "") or "")
                geometry_getter = getattr(self, "_window_geometry", None)
                geometry = (
                    geometry_getter(window_id)
                    if window_id and callable(geometry_getter)
                    else None
                )
                if geometry:
                    wechat_geometries[window_id] = geometry
            main_wechat_id = max(
                wechat_geometries,
                key=lambda item: (
                    int(wechat_geometries[item].get("width", 0))
                    * int(wechat_geometries[item].get("height", 0))
                ),
                default="",
            )
            for window in windows:
                title = str(getattr(window, "title", "") or "").strip()
                window_id = str(getattr(window, "id", "") or "")
                geometry = wechat_geometries.get(window_id) or {}
                stale_search = (
                    title == "微信"
                    and bool(main_wechat_id)
                    and window_id != main_wechat_id
                    and int(geometry.get("width", 0)) >= 640
                    and int(geometry.get("height", 0)) >= 480
                )
                if title not in titles and not stale_search:
                    continue
                try:
                    result = _native_xfce_module()._run("wmctrl", "-ic", window_id)
                    if int(getattr(result, "returncode", 1)) != 0:
                        self.logger.warning(
                            "Failed to close stale file chooser %s: %s",
                            window_id,
                            str(getattr(result, "stderr", "") or "").strip(),
                        )
                        continue
                    closed += 1
                except Exception as exc:
                    self.logger.warning("Failed to close stale file chooser: %s", exc)
            if closed:
                self._invalidate_verified_session()
                self.logger.warning("Closed %s stale WeChat transient window(s)", closed)
                time.sleep(max(0.2, min(float(getattr(self, "action_delay", 0.3)), 0.5)))
            return closed

        def _dismiss_in_window_transient(self) -> bool:
            """Focus the main WeChat window and close any embedded modal.

            The favourites/file-paste confirmation is rendered inside the main
            WeChat window, so neither wmctrl enumeration nor a best-effort
            Escape sent while another X11 client owns focus can see/close it.
            Activate the known main window immediately before Escape.  On the
            ordinary conversation view Escape is a harmless no-op.  WeChat
            4.1.13 does not close the embedded ``发送收藏给`` confirmation with
            Escape, so detect that exact modal after the cheap key press and
            click its unique ``取消`` button.  This OCR path only runs after a
            delivery has already failed verification; it never adds latency to
            the normal send path.
            """
            window_id = str(getattr(self, "window_id", "") or "")
            if not window_id:
                return False
            xfce = _native_xfce_module()
            try:
                xfce._run("xdotool", "windowraise", window_id)
                xfce._run("xdotool", "windowactivate", window_id)
                time.sleep(0.08)
                xfce._xdotool("key", "Escape")
                time.sleep(
                    max(
                        0.1,
                        min(float(getattr(self, "action_delay", 0.3)), 0.2),
                    )
                )
                width = int(getattr(getattr(self, "size_config", None), "width", 0) or 0)
                height = int(getattr(getattr(self, "size_config", None), "height", 0) or 0)
                image_processor = getattr(self, "image_processor", None)
                ocr_processor = getattr(self, "ocr_processor", None)
                if width > 0 and height > 0 and image_processor and ocr_processor:
                    region = [
                        max(0, int(getattr(self, "MSG_TOP_X", 0) or 0) - 220),
                        max(0, int(height * 0.20)),
                        width,
                        max(1, int(height * 0.52)),
                    ]
                    region[2] = max(1, width - region[0])
                    screenshot = image_processor.take_screenshot(region=region)
                    results = (
                        ocr_processor.process_image(image=screenshot)
                        if screenshot is not None
                        else []
                    )
                    labels = [
                        _native_session_text(item.get("label"))
                        for item in results or []
                        if isinstance(item, dict)
                    ]
                    combined = "".join(labels)
                    cancel = [
                        item
                        for item in results or []
                        if isinstance(item, dict)
                        and _native_session_text(item.get("label")) == "取消"
                        and isinstance(item.get("pixel_bbox"), (list, tuple))
                        and len(item.get("pixel_bbox")) >= 4
                    ]
                    if "发送收藏给" in combined and len(cancel) == 1:
                        bbox = cancel[0]["pixel_bbox"]
                        x = region[0] + int((float(bbox[0]) + float(bbox[2])) / 2)
                        y = region[1] + int((float(bbox[1]) + float(bbox[3])) / 2)
                        xfce._xdotool("mousemove", "--sync", str(x), str(y))
                        xfce._xdotool("click", "1")
                        self.logger.warning(
                            "Cancelled embedded WeChat favourite-send confirmation"
                        )
                        time.sleep(
                            max(
                                0.1,
                                min(float(getattr(self, "action_delay", 0.3)), 0.3),
                            )
                        )
                return True
            except Exception as exc:
                self.logger.warning("Failed to dismiss embedded WeChat modal: %s", exc)
                return False

        def activate_input_box(self, offset_x: int = 0) -> bool:
            """Focus a safe point inside the text editor, above its toolbar.

            Upstream derives the input Y coordinate from the send-button
            centre.  In WeChat 4.1.13 that row is the composer toolbar; its
            default X coordinate lands on the favourites button, and the
            second click selects a favourite instead of focusing text input.
            """
            width = int(getattr(getattr(self, "size_config", None), "width", 0) or 0)
            height = int(getattr(getattr(self, "size_config", None), "height", 0) or 0)
            left = int(getattr(self, "MSG_TOP_X", 0) or 0)
            message_width = int(getattr(self, "MSG_WIDTH", 0) or 0)
            input_top = int(getattr(self, "MSG_TOP_Y", 0) or 0) + int(
                getattr(self, "MSG_HEIGHT", 0) or 0
            )
            if width < 700 or height < 900 or message_width <= 0 or input_top <= 0:
                return bool(super().activate_input_box(offset_x=offset_x))
            x = left + max(80, message_width // 3) + int(offset_x or 0)
            x = max(left + 80, min(x, width - 150))
            y = max(input_top + 55, height - 90)
            y = min(y, height - 65)
            try:
                xfce = _native_xfce_module()
                xfce._xdotool("mousemove", "--sync", str(x), str(y))
                xfce._xdotool("click", "1")
                # X delivers the click before any later key event, so only a
                # short settle is needed before clearing or pasting.
                time.sleep(0.05)
                return True
            except Exception as exc:
                self.logger.warning("Failed to focus safe WeChat composer point: %s", exc)
                return False

        def _recover_from_failed_delivery_if_requested(self) -> bool:
            """Run UI cleanup only after collector verification found a failure."""
            if not _RPA_RECOVERY_REQUEST.is_file():
                return False
            self._invalidate_verified_session()
            self.logger.warning("Recovering WeChat UI after an unverified delivery")
            self._dismiss_stale_file_choosers()
            recovered = self._dismiss_in_window_transient()
            if recovered:
                try:
                    _RPA_RECOVERY_REQUEST.unlink(missing_ok=True)
                except OSError as exc:
                    self.logger.warning("Failed to consume RPA recovery request: %s", exc)
            return recovered

        @staticmethod
        def _normalized_window_id(value: Any) -> str:
            """Compare X11 ids regardless of wmctrl/xdotool formatting."""
            text = str(value or "").strip()
            if not text:
                return ""
            try:
                return str(int(text, 0))
            except (TypeError, ValueError):
                return text.lower()

        def _move_window_to_origin(self, window_id: str) -> dict[str, int] | None | bool:
            """Keep absolute screen-coordinate RPA anchored at the X11 origin.

            The upstream manager treats a small X/Y drift as aligned, but this
            adapter deliberately uses absolute screenshot and click coordinates.
            A successful resize is therefore not enough: the origin must be
            re-read after an explicit move before any input is sent.
            """
            geometry = self._window_geometry(window_id)
            if not geometry:
                return None
            if "x" not in geometry or "y" not in geometry:
                self.logger.error(
                    "WeChat window geometry is incomplete before RPA action: window=%s geometry=%s",
                    window_id,
                    geometry,
                )
                return False
            if int(geometry["x"]) == 0 and int(geometry["y"]) == 0:
                return geometry
            try:
                result = _native_xfce_module()._run(
                    "xdotool", "windowmove", "--sync", window_id, "0", "0"
                )
                if result is None or int(getattr(result, "returncode", 1)) != 0:
                    raise RuntimeError(str(getattr(result, "stderr", "") or "").strip())
                time.sleep(max(0.1, min(float(getattr(self, "action_delay", 0.3)), 0.3)))
            except Exception as exc:
                self.logger.warning(
                    "Failed to move WeChat window to origin: window=%s geometry=%s error=%s",
                    window_id,
                    geometry,
                    exc,
                )
                return False
            moved = self._window_geometry(window_id)
            if (
                not moved
                or "x" not in moved
                or "y" not in moved
                or int(moved["x"]) != 0
                or int(moved["y"]) != 0
            ):
                self.logger.error(
                    "WeChat window origin drift remains before RPA action: window=%s geometry=%s",
                    window_id,
                    moved,
                )
                return False
            self.actual_window_geometry = moved
            return moved

        def _activate_main_window_and_verify(self, window_id: str) -> bool:
            """Raise/activate the main window and prove X11 focus followed it."""
            if not window_id:
                # Lightweight test doubles and non-X11 callers do not expose an
                # id; production XFCE always does, so there is nothing to prove
                # in that compatibility case.
                return True
            xfce = _native_xfce_module()
            try:
                for command in (
                    ("xdotool", "windowraise", window_id),
                    ("xdotool", "windowactivate", "--sync", window_id),
                ):
                    result = xfce._run(*command)
                    if result is None or int(getattr(result, "returncode", 1)) != 0:
                        raise RuntimeError(
                            f"{command[1]} failed: "
                            f"{str(getattr(result, 'stderr', '') or '').strip()}"
                        )
                active = xfce._run("xdotool", "getactivewindow")
                if active is None or int(getattr(active, "returncode", 1)) != 0:
                    raise RuntimeError(
                        f"getactivewindow failed: "
                        f"{str(getattr(active, 'stderr', '') or '').strip()}"
                    )
                actual = self._normalized_window_id(getattr(active, "stdout", ""))
                expected = self._normalized_window_id(window_id)
                if not actual or actual != expected:
                    self.logger.error(
                        "WeChat window activation was not proven: expected=%s active=%s",
                        expected,
                        actual,
                    )
                    return False
                return True
            except Exception as exc:
                self.logger.error(
                    "Unable to activate and verify WeChat window %s: %s", window_id, exc
                )
                return False

        _LAYOUT_FIELDS = (
            "SIDE_BAR_WIDTH",
            "SESSION_LIST_WIDTH",
            "TITLE_BAR_HEIGHT",
            "MSG_TOP_X",
            "MSG_TOP_Y",
            "MSG_WIDTH",
            "MSG_HEIGHT",
        )

        def _init_window_part_size(self) -> bool:
            ready = super()._init_window_part_size()
            if ready:
                self._room_layout_active = False
                self._main_layout = {
                    field: int(getattr(self, field, 0) or 0)
                    for field in self._LAYOUT_FIELDS
                }
            return ready

        def _use_main_layout(self) -> None:
            if self._room_layout_active and self._main_layout:
                for field, value in self._main_layout.items():
                    setattr(self, field, value)
            self._room_layout_active = False

        def _use_room_layout(self) -> bool:
            """Describe a fullscreen independent room window.

            It is the main window without the navigation sidebar and session
            list: the title, message pane, composer, and send button keep
            their absolute Y coordinates and only the pane's left edge moves.
            """
            layout = self._main_layout
            width = int(getattr(getattr(self, "size_config", None), "width", 0) or 0)
            if not layout or width <= _ROOM_WINDOW_MESSAGE_LEFT:
                return False
            for field, value in layout.items():
                setattr(self, field, value)
            self.SIDE_BAR_WIDTH = 0
            self.SESSION_LIST_WIDTH = 0
            self.MSG_TOP_X = _ROOM_WINDOW_MESSAGE_LEFT
            self.MSG_WIDTH = width - _ROOM_WINDOW_MESSAGE_LEFT
            self._room_layout_active = True
            return True

        def _room_windows_enabled(self) -> bool:
            return (
                os.environ.get("WECHAT_ROOM_WINDOWS", "1").strip() != "0"
                and self._fullscreen_enabled()
            )

        def _room_window_remark(self, action: Any) -> str:
            if not self._room_windows_enabled():
                return ""
            action_name = getattr(getattr(action, "action_type", None), "name", "")
            target = str(getattr(action, "target", "") or "").strip()
            if action_name not in _ROOM_WINDOW_ACTIONS or not native_session_uses_ui_remark(target):
                return ""
            return native_session_search_target(target)

        def _window_is_fullscreen(self, geometry: dict[str, int] | None) -> bool:
            size = getattr(self, "size_config", None)
            return bool(geometry) and (
                int(geometry.get("x", -1)) == 0
                and int(geometry.get("y", -1)) == 0
                and int(geometry.get("width", 0)) == int(getattr(size, "width", -1))
                and int(geometry.get("height", 0)) == int(getattr(size, "height", -1))
            )

        def _ensure_room_window_fullscreen(self, window_id: str) -> dict[str, int] | None:
            geometry = self._window_geometry(window_id)
            if self._window_is_fullscreen(geometry):
                return geometry
            try:
                _native_xfce_module()._run("wmctrl", "-ir", window_id, "-b", "add,fullscreen")
            except Exception as exc:
                self.logger.warning("Failed to fullscreen room window %s: %s", window_id, exc)
                return None
            started = time.perf_counter()
            while time.perf_counter() - started < 2.0:
                time.sleep(0.05)
                geometry = self._window_geometry(window_id)
                if self._window_is_fullscreen(geometry):
                    return geometry
            self.logger.warning(
                "Room window %s did not become fullscreen: %s", window_id, geometry
            )
            return None

        def _activate_room_window(self, remark: str, target: str) -> bool:
            """Activate the room's fullscreen window and prove its title."""
            window_id = self._room_windows.get(remark)
            if not window_id:
                self._room_window_missing = True
                return False
            started = time.perf_counter()
            try:
                result = _native_xfce_module()._run("xdotool", "getwindowname", window_id)
                name = str(getattr(result, "stdout", "") or "").strip()
                if result is None or int(getattr(result, "returncode", 1)) != 0 or name != remark:
                    raise RuntimeError(f"window title is {name!r}")
            except Exception as exc:
                self.logger.warning(
                    "Room window for %s is no longer usable: window=%s error=%s",
                    remark, window_id, exc,
                )
                self._room_windows.pop(remark, None)
                self._room_window_missing = True
                return False
            geometry = self._ensure_room_window_fullscreen(window_id)
            if geometry is None or not self._activate_main_window_and_verify(window_id):
                return False
            if not self._use_room_layout():
                return False
            matched, _image, difference = self._wait_for_room_route_reference(
                remark,
                "title",
                lambda: self._current_session_title_image(remark),
                attempts=6,
                interval=0.05,
            )
            proof = "pixels"
            if not matched:
                labels = self._current_session_title_labels()
                if not native_session_title_matches(remark, labels):
                    self.logger.warning(
                        "Room window title did not match: target=%s window=%s "
                        "difference=%.2f%% labels=%s",
                        remark,
                        window_id,
                        difference * 100 if difference >= 0 else -1.0,
                        labels,
                    )
                    self._use_main_layout()
                    return False
                self._remember_room_route_reference(
                    remark, "title", self._current_session_title_image(remark)
                )
                proof = "ocr-calibration"
            self._room_window_route = (target, window_id)
            self.actual_window_geometry = geometry
            self.last_window_state = "ready"
            self.window_aligned = True
            self.logger.info(
                "Routed %s through fullscreen room window %s in %.3fs proof=%s",
                remark,
                window_id,
                time.perf_counter() - started,
                proof,
            )
            return True

        def _fast_main_preflight(self, window_id: str) -> bool:
            """Skip upstream's window search and 1.5s settle for a known layout."""
            if (
                not window_id
                or self._main_layout is None
                or not getattr(self, "current_window", None)
            ):
                return False
            geometry = self._window_geometry(window_id)
            if (
                not geometry
                or not self._geometry_matches_current_target(geometry)
                or int(geometry.get("x", -1)) != 0
                or int(geometry.get("y", -1)) != 0
                or not self._activate_main_window_and_verify(window_id)
            ):
                return False
            self.actual_window_geometry = geometry
            self.last_window_state = "ready"
            self.window_aligned = True
            return True

        def init_chat_window(self) -> bool:
            with self._rpa_ui_lock:
                self._room_window_route = None
                self._use_main_layout()
                ready = super().init_chat_window()
                if ready and self._room_windows_enabled():
                    try:
                        self._bootstrap_room_windows()
                    except Exception as exc:
                        self.logger.warning("Room window bootstrap failed: %s", exc)
                return ready

        def _bootstrap_room_windows(self) -> int:
            """Open every pinned managed room as a fullscreen room window."""
            with self._rpa_ui_lock:
                self._room_window_bootstrap_at = time.monotonic()
                self._room_window_missing = False
                self._room_window_route = None
                started = time.perf_counter()
                try:
                    count = self._bootstrap_room_windows_locked()
                finally:
                    self._use_main_layout()
                    self._invalidate_verified_session()
                    window_id = str(getattr(self, "window_id", "") or "")
                    if window_id:
                        self._activate_main_window_and_verify(window_id)
                self.logger.info(
                    "Fullscreen room windows ready in %.1fs: %s",
                    time.perf_counter() - started,
                    sorted(self._room_windows),
                )
                return count

        def _bootstrap_room_windows_locked(self) -> int:
            main_id = str(getattr(self, "window_id", "") or "")
            layout = self._main_layout
            height = int(getattr(getattr(self, "size_config", None), "height", 0) or 0)
            if not main_id or not layout or height <= 0:
                return 0
            self._use_main_layout()
            known: dict[str, str] = {}
            existing: set[str] = set()
            for window in self._all_managed_windows():
                window_id = str(getattr(window, "id", "") or "")
                existing.add(self._normalized_window_id(window_id))
                title = str(getattr(window, "title", "") or "").strip()
                if _ROOM_WINDOW_NAME_RE.fullmatch(title) and title not in known:
                    if self._ensure_room_window_fullscreen(window_id):
                        known[title] = window_id
            self._room_windows = dict(known)
            sidebar = int(layout.get("SIDE_BAR_WIDTH", 0))
            title_height = int(layout.get("TITLE_BAR_HEIGHT", 0))
            if sidebar <= 0 or title_height <= 0:
                return len(known)
            if not self._activate_main_window_and_verify(main_id):
                return len(known)
            xfce = _native_xfce_module()
            x = sidebar + _SIDEBAR_CONTEXT_CLICK_X
            # Pinned rooms are at the top of the session list.
            xfce._xdotool(
                "mousemove", "--sync", str(x), str(title_height + 200),
                "click", "--repeat", "10", "4",
            )
            time.sleep(0.3)
            attempted: set[str] = set()
            rows: list[tuple[str, int]] | None = None
            for _attempt in range(2 * _SIDEBAR_OCR_ROWS):
                # Docked rows stay listed after their window opens. Re-OCR
                # only when a click proved that pinned rows were reordered.
                if rows is None:
                    rows = self._sidebar_room_rows(sidebar, title_height, height)
                pending = [
                    (name, y) for name, y in rows
                    if name not in known and name not in attempted
                ]
                if not pending:
                    break
                name, y = pending[0]
                attempted.add(name)
                opened = self._open_room_window_from_row(x, y, main_id, existing)
                if opened is not None:
                    known[opened[0]] = opened[1]
                    self._room_windows = dict(known)
                if opened is not None and opened[0] != name:
                    rows = None
                if not self._activate_main_window_and_verify(main_id):
                    time.sleep(0.3)
                    if not self._activate_main_window_and_verify(main_id):
                        break
                time.sleep(0.15)
            return len(known)

        def _sidebar_room_rows(
            self, sidebar: int, title_height: int, height: int,
        ) -> list[tuple[str, int]]:
            rows: list[tuple[str, int]] = []
            chunk_height = _SIDEBAR_OCR_ROWS * _SIDEBAR_ROW_HEIGHT
            for chunk in range(2):
                top = title_height + chunk * chunk_height
                if top + chunk_height > height - _SIDEBAR_CONTEXT_MENU_HEIGHT:
                    break
                try:
                    image = self.image_processor.take_screenshot(
                        region=[sidebar, top, 220, chunk_height]
                    )
                    results = self.ocr_processor.process_image(image=image) if image else []
                except Exception as exc:
                    self.logger.warning("Failed to OCR pinned room rows: %s", exc)
                    break
                found = 0
                for item in results or []:
                    if not isinstance(item, dict):
                        continue
                    label = str(item.get("label") or "")
                    leading = label.split(maxsplit=1)[:1]
                    match = re.match(r"萌友\d+群", _native_session_text(leading[0])) if leading else None
                    bbox = item.get("pixel_bbox") or []
                    if not match or not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
                        continue
                    found += 1
                    name = match.group(0)
                    if all(name != existing for existing, _y in rows):
                        rows.append((name, top + int((float(bbox[1]) + float(bbox[3])) / 2)))
                if found < _SIDEBAR_OCR_ROWS:
                    break
            return rows

        def _open_room_window_from_row(
            self, x: int, y: int, main_id: str, existing: set[str],
        ) -> tuple[str, str] | None:
            """Use one row's context menu; the opened window's title names it."""
            xfce = _native_xfce_module()
            xfce._xdotool("mousemove", "--sync", str(x), str(y), "click", "3")
            time.sleep(0.35)
            region = [max(0, x - 30), max(0, y - 12), 260, _SIDEBAR_CONTEXT_MENU_HEIGHT]
            try:
                image = self.image_processor.take_screenshot(region=region)
                results = self.ocr_processor.process_image(image=image) if image else []
            except Exception as exc:
                self.logger.warning("Failed to OCR room context menu: %s", exc)
                results = []
            items = [
                (_native_session_text(item.get("label")), item.get("pixel_bbox") or [])
                for item in results or []
                if isinstance(item, dict)
            ]
            popout = [
                bbox for label, bbox in items
                if _ROOM_WINDOW_POPOUT_LABEL in label
                and isinstance(bbox, (list, tuple)) and len(bbox) >= 4
            ]
            if not any(_ROOM_WINDOW_UNPIN_LABEL in label for label, _bbox in items) or len(popout) != 1:
                xfce._xdotool("key", "Escape")
                time.sleep(0.15)
                self.logger.info(
                    "Skipping session row without a pinned room-window menu: y=%s labels=%s",
                    y, [label for label, _bbox in items],
                )
                return None
            bbox = popout[0]
            click_x = region[0] + int((float(bbox[0]) + float(bbox[2])) / 2)
            click_y = region[1] + int((float(bbox[1]) + float(bbox[3])) / 2)
            xfce._xdotool("mousemove", "--sync", str(click_x), str(click_y), "click", "1")
            main = self._normalized_window_id(main_id)
            window_id = ""
            title = ""
            started = time.perf_counter()
            # WeChat maps the new window as "微信" and renames it to the room
            # remark shortly afterwards, so wait for the final title.
            while time.perf_counter() - started < 3.0:
                time.sleep(0.05)
                active = xfce._run("xdotool", "getactivewindow")
                candidate = self._normalized_window_id(getattr(active, "stdout", ""))
                if candidate and candidate != main:
                    name = xfce._run("xdotool", "getwindowname", candidate)
                    window_id = candidate
                    title = str(getattr(name, "stdout", "") or "").strip()
                    if _ROOM_WINDOW_NAME_RE.fullmatch(title):
                        break
            if not window_id:
                self.logger.warning("No room window appeared for session row y=%s", y)
                return None
            if not _ROOM_WINDOW_NAME_RE.fullmatch(title):
                if window_id not in existing:
                    # A pinned chat outside the managed rooms; leave it docked.
                    xfce._run("wmctrl", "-ic", window_id)
                self.logger.warning("Ignored non-managed room window %r", title)
                return None
            if self._ensure_room_window_fullscreen(window_id) is None:
                return None
            self.logger.info("Opened fullscreen room window %s: %s", window_id, title)
            return title, window_id

        def schedule_room_window_refresh(self) -> None:
            """Reopen missing room windows in the background, at most twice an hour."""
            if (
                not self._room_window_missing
                or self._room_window_refresh_running
                or self._main_layout is None
                or not self._room_windows_enabled()
                or time.monotonic() - self._room_window_bootstrap_at < _ROOM_WINDOW_RETRY_SECONDS
            ):
                return
            self._room_window_refresh_running = True

            def refresh() -> None:
                try:
                    self._bootstrap_room_windows()
                except Exception as exc:
                    self.logger.warning("Room window refresh failed: %s", exc)
                finally:
                    self._room_window_refresh_running = False

            threading.Thread(target=refresh, daemon=True, name="RoomWindowRefresh").start()

        def close_all_windows(self):
            """Close stray WeChat popups using one wmctrl listing.

            Upstream inspects every WeChat X11 window with several xdotool
            calls each; with a dozen room windows that cost most of a second
            after every send. The closing rule is unchanged.
            """
            try:
                result = _native_xfce_module()._run("wmctrl", "-lG")
                if result is None or int(getattr(result, "returncode", 1)) != 0:
                    raise RuntimeError(str(getattr(result, "stderr", "") or "").strip())
            except Exception:
                return super().close_all_windows()
            size = getattr(self, "size_config", None)
            width = int(getattr(size, "width", 0) or 0)
            height = int(getattr(size, "height", 0) or 0)
            main = self._normalized_window_id(getattr(self, "window_id", ""))
            dialogs = ("群公告", "添加群成员", "邀请", "移出群成员", "删除成员")
            for line in str(getattr(result, "stdout", "") or "").splitlines():
                parts = line.split(None, 7)
                if len(parts) < 8:
                    continue
                window_id = self._normalized_window_id(parts[0])
                title = parts[7].strip()
                try:
                    window_width, window_height = int(parts[4]), int(parts[5])
                except ValueError:
                    continue
                if not window_id or window_id == main:
                    continue
                popup = (
                    title.lower() in {"wechat", "weixin", "微信"}
                    and window_width < width
                    and window_height < height
                    and window_width >= 220
                    and window_height >= 120
                )
                if not popup and not any(text in title for text in dialogs):
                    continue
                try:
                    _native_xfce_module()._run("xdotool", "windowclose", window_id)
                    time.sleep(0.1)
                except Exception:
                    continue
            return True

        def _geometry_matches_current_target(self, geometry: dict[str, int]) -> bool:
            matcher = getattr(self, "_geometry_matches_target", None)
            return bool(matcher(geometry)) if callable(matcher) else True

        def ensure_action_ready(self, action: Any = None) -> bool:
            with self._rpa_ui_lock:
                return self._ensure_action_ready_locked(action)

        def _ensure_action_ready_locked(self, action: Any = None) -> bool:
            self._room_window_route = None
            self._use_main_layout()
            self._recover_from_failed_delivery_if_requested()
            remark = self._room_window_remark(action)
            if remark and self._activate_room_window(
                remark, str(getattr(action, "target", "") or "").strip()
            ):
                return True
            self._use_main_layout()
            window_id = str(getattr(self, "window_id", "") or "")
            if window_id and self._move_window_to_origin(window_id) is False:
                self._invalidate_verified_session()
                return False
            target = str(getattr(action, "target", "") or "").strip()
            if self._can_reuse_verified_session(target):
                geom = self._window_geometry(window_id) if window_id else None
                if (
                    geom
                    and self._geometry_matches_current_target(geom)
                    and int(geom.get("x", 0)) == 0
                    and int(geom.get("y", 0)) == 0
                    and self._activate_main_window_and_verify(window_id)
                ):
                    self.actual_window_geometry = geom
                    self.last_window_state = "ready"
                    self.window_aligned = True
                    self.logger.info("Reusing recently verified WeChat session: %s", target)
                    return True
                self._invalidate_verified_session()
            if self._fast_main_preflight(window_id):
                return True
            try:
                ready = super().ensure_action_ready(action)
            except Exception:
                self._invalidate_verified_session()
                raise
            if not ready:
                self._invalidate_verified_session()
                return False
            window_id = str(getattr(self, "window_id", "") or "")
            if window_id:
                geom = self._move_window_to_origin(window_id)
                if not geom or geom is False or not self._geometry_matches_current_target(geom):
                    self._invalidate_verified_session()
                    return False
                if not self._activate_main_window_and_verify(window_id):
                    self._invalidate_verified_session()
                    return False
                self.actual_window_geometry = geom
                self.window_aligned = True
            return True

        def _clear_session_search(self) -> None:
            """Clear the left session-list search box without invoking Ctrl+F.

            In WeChat 4.1.13 Ctrl+F can open the separate network/content
            search window. Chat routing must only touch the visible search box
            at the top of the session list.
            """
            xfce_window_manager = _native_xfce_module()
            delay = max(0.1, min(float(getattr(self, "action_delay", 0.3)), 0.3))
            sidebar = int(getattr(self, "SIDE_BAR_WIDTH", 0) or 0)
            sessions = int(getattr(self, "SESSION_LIST_WIDTH", 0) or 0)
            title_height = int(getattr(self, "TITLE_BAR_HEIGHT", 0) or 0)
            if sidebar <= 0 or sessions <= 0 or title_height <= 20:
                return
            # The pale boundary between the session list and conversation can
            # be over-detected. The visible search box is anchored about 75px
            # from the list's left edge, independent of that right boundary.
            search_x = sidebar + min(75, max(40, sessions - 40))
            # Calibrated for the same fixed desktop as the route pixel regions.
            # TITLE_BAR_HEIGHT describes the conversation pane, not the search
            # field: its current value (52) previously made us click y=44,
            # above the field, leaving the query in the wrong widget.
            search_y = 55
            xfce_window_manager._xdotool(
                "mousemove", "--sync", str(search_x), str(search_y),
                "click", "1", "key", "ctrl+a", "key", "BackSpace",
            )
            time.sleep(delay)

        def _sidebar_first_result_image(self, target: str = "") -> Any | None:
            try:
                return self.image_processor.take_screenshot(
                    # Operator-calibrated against the fixed production window:
                    # unique remark glyphs only, no avatar/badge/preview/time.
                    region=self._room_route_search_region(),
                )
            except Exception as exc:
                self.logger.debug("截取侧栏首条搜索结果失败: %s", exc)
                return None

        def _switch_sidebar_search(self, target: str) -> bool:
            """Route a unique UI remark using two fail-closed pixel proofs.

            Ctrl+F normally focuses the sidebar field when the main window has
            focus, but a transient/focus mismatch can send the same shortcut
            elsewhere.  Clicking the fixed visible field makes routing
            deterministic. The first successful route is OCR-calibrated;
            later routes compare both the first result and selected title with
            persisted per-room RGB references and avoid OCR in the common case.
            """
            search_target = native_session_search_target(target)
            if not native_session_uses_ui_remark(search_target):
                return False
            sidebar = int(getattr(self, "SIDE_BAR_WIDTH", 0) or 0)
            sessions = int(getattr(self, "SESSION_LIST_WIDTH", 0) or 0)
            title_height = int(getattr(self, "TITLE_BAR_HEIGHT", 0) or 0)
            if sidebar <= 0 or sessions <= 0 or title_height <= 20:
                return False
            try:
                _pyautogui, set_clipboard_text = _native_relay_modules()
            except ImportError:
                return False
            xfce_window_manager = _native_xfce_module()
            delay = max(0.25, min(float(getattr(self, "switch_contact_delay", 0.8)), 0.5))
            if not set_clipboard_text(search_target):
                return False
            # A persisted reference means calibration has already proved the
            # unique first result for this exact remark.  If that result does
            # not appear now, do not click a stale/wrong search row and then
            # spend several seconds OCR-verifying the inevitable mismatch.
            # Clear the filter and let the fail-closed recent-session path try
            # the incoming command's newly active room instead.
            has_result_reference = (
                self._load_room_route_reference(search_target, "search") is not None
            )
            result_matched = False
            result_image = None
            result_difference = -1.0
            search_x = sidebar + min(75, max(40, sessions - 40))
            search_y = 55
            # The inner reference wait already samples four frames. Re-pasting
            # the same query three times only adds about two seconds and cannot
            # repair a stale calibration.
            search_attempts = 1
            for search_attempt in range(1, search_attempts + 1):
                xfce_window_manager._xdotool(
                    "mousemove", "--sync", str(search_x), str(search_y),
                    "click", "1", "key", "ctrl+a", "key", "Delete", "key",
                    "ctrl+v",
                )
                time.sleep(delay)
                result_matched, result_image, result_difference = (
                    self._wait_for_room_route_reference(
                        search_target,
                        "search",
                        lambda: self._sidebar_first_result_image(search_target),
                    )
                )
                self.logger.info(
                    "Sidebar room-route result pixel match: %s difference=%.2f%% "
                    "target=%s attempt=%s/%s",
                    result_matched,
                    result_difference * 100 if result_difference >= 0 else -1.0,
                    search_target,
                    search_attempt,
                    search_attempts,
                )
                if result_matched:
                    break
            if has_result_reference and not result_matched:
                self.logger.warning(
                    "Sidebar room-route reference did not appear; "
                    "skipping stale first result: target=%s difference=%.2f%%",
                    search_target,
                    result_difference * 100 if result_difference >= 0 else -1.0,
                )
                self._forget_room_route_reference(search_target, "search")
                self._clear_session_search()
                return False
            first_x, first_y = self._room_route_result_click()
            xfce_window_manager._xdotool(
                "mousemove", "--sync", str(first_x), str(first_y), "click", "1",
            )
            time.sleep(delay)
            title_matched, title_image, title_difference = (
                self._wait_for_room_route_reference(
                    search_target,
                    "title",
                    lambda: self._current_session_title_image(search_target),
                    attempts=10,
                    interval=0.15,
                )
            )
            self.logger.info(
                "Sidebar room-route title pixel match: %s difference=%.2f%% target=%s",
                title_matched,
                title_difference * 100 if title_difference >= 0 else -1.0,
                search_target,
            )
            labels: list[str] = []
            matched = result_matched and title_matched
            if not matched:
                # A stale reference, changed avatar/member count, or first use
                # pays for one exact OCR check. Never learn a reference until
                # the selected title has been proven to be the requested room.
                labels = self._current_session_title_labels()
                matched = native_session_title_matches(search_target, labels)
                if matched:
                    self._remember_room_route_reference(
                        search_target, "search", result_image
                    )
                    if title_image is None:
                        title_image = self._current_session_title_image(search_target)
                    self._remember_room_route_reference(
                        search_target, "title", title_image
                    )
            if not matched:
                self.logger.warning(
                    "Sidebar exact-note first result did not match: "
                    "target=%s result_difference=%.2f%% title_difference=%.2f%% labels=%s",
                    search_target,
                    result_difference * 100 if result_difference >= 0 else -1.0,
                    title_difference * 100 if title_difference >= 0 else -1.0,
                    labels,
                )
                self._clear_session_search()
                return False
            self.logger.info(
                "Selected exact group remark from first sidebar search result: "
                "%s proof=%s",
                search_target,
                "pixels" if result_matched and title_matched else "ocr-calibration",
            )
            self.last_switch_session = target
            self.last_switch_session_time = time.time()
            self.current_session_name = target
            return True

        def _current_session_title_image(self, target: str) -> Any | None:
            try:
                return self.image_processor.take_screenshot(
                    region=self._room_route_title_region(),
                )
            except Exception as exc:
                logging.getLogger(__name__).debug("截取会话标题像素区域失败: %s", exc)
                return None

        def _recent_session_title_proof(
            self, target: str, *, pixels_only: bool = False,
        ) -> tuple[bool, list[str]]:
            """Use a calibrated header before paying for another title OCR."""
            search_target = native_session_search_target(target)
            reference = self._load_room_route_reference(search_target, "title")
            if reference is not None:
                image = self._current_session_title_image(search_target)
                difference = _snapshot_difference_ratio(reference, image)
                if 0 <= difference <= _ROOM_ROUTE_MAX_DIFFERENCE:
                    return True, ["pixel-reference:" + search_target]
                if pixels_only:
                    return False, []
            labels = self._current_session_title_labels()
            matched = native_session_title_matches(target, labels)
            if matched:
                # Recent-row recovery must calibrate the same title proof as
                # the search route, including after a layout/theme change.
                self._remember_room_route_reference(
                    search_target, "title", self._current_session_title_image(search_target)
                )
            return matched, labels

        def _current_session_title_labels(self) -> list[str]:
            x = int(getattr(self, "MSG_TOP_X", 0) or 0)
            width = int(getattr(self, "MSG_WIDTH", 0) or 0)
            if x <= 0 or width <= 0:
                return []
            # The fixed native desktop title starts at y=38. Capture its first
            # line only, including a margin left of the detected pane boundary;
            # OCR must not borrow a group number from a duty suffix or message.
            x = max(0, x - 12)
            width = min(width, _TITLE_OCR_MAX_WIDTH)
            height = 28
            try:
                started = time.perf_counter()
                screenshot = self.image_processor.take_screenshot(
                    region=[x, 30, width, height],
                    save_path="/config/runtime_images/session_title_verify.png",
                )
                if screenshot is None:
                    return []
                results = self.ocr_processor.process_image(image=screenshot)
                self.logger.info(
                    "Session title OCR completed in %.3fs (%sx%s)",
                    time.perf_counter() - started,
                    width,
                    height,
                )
                return [
                    str(item.get("label") or "").strip()
                    for item in results
                    if isinstance(item, dict) and str(item.get("label") or "").strip()
                ]
            except Exception as exc:
                self.logger.warning("Failed to verify selected WeChat session title: %s", exc)
                return []

        def _switch_visible_session_by_ocr(
            self,
            target: str,
            *,
            sidebar: int,
            sessions: int,
            title_height: int,
            height: int,
            row_height: int,
            first_y: int,
            visible_rows: int,
            delay: float,
            _retry_after_cleanup: bool = True,
        ) -> bool | None:
            """Select one exact visible room from a single sidebar OCR pass.

            The old fallback OCRed the header after clicking every visible row,
            which cost several seconds per row on a 2-core host.  One sidebar
            pass identifies a unique row, then the existing header proof still
            fails closed before any text is entered.
            """
            try:
                # Only the rows that can subsequently be clicked need OCR.
                # The former full-height capture was mostly blank on the
                # 1008x1820 headless desktop and dominated CPU inference time.
                capture_height = min(
                    height - title_height,
                    max(1, first_y - title_height) + visible_rows * row_height,
                )
                started = time.perf_counter()
                scan_width = min(sessions, 220)
                screenshot = self.image_processor.take_screenshot(
                    region=[sidebar, title_height, scan_width, capture_height],
                    save_path="/config/runtime_images/session_list_fast.png",
                )
                if screenshot is None:
                    return None
                results = self.ocr_processor.process_image(image=screenshot)
                self.logger.info(
                    "Recent-session OCR completed in %.3fs (%sx%s)",
                    time.perf_counter() - started,
                    scan_width,
                    capture_height,
                )
            except Exception as exc:
                self.logger.warning("Failed to OCR visible WeChat sessions: %s", exc)
                return None

            matched_points: set[tuple[int, int]] = set()
            for item in results or []:
                if not isinstance(item, dict):
                    continue
                label = str(item.get("label") or "")
                matched = native_session_title_matches(target, [label])
                if not matched and native_session_uses_ui_remark(target):
                    # OCR merges the room name and the next preview line into
                    # one block, e.g. "萌友6群 嘿！...". Use its leading name
                    # only to locate a candidate; the selected header still
                    # requires the full exact title/pixel proof below.
                    leading = label.split(maxsplit=1)
                    matched = bool(leading) and native_session_title_matches(
                        target, leading[:1]
                    )
                if not matched:
                    continue
                bbox = item.get("pixel_bbox") or []
                if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
                    continue
                center_x = (float(bbox[0]) + float(bbox[2])) / 2
                center_y = (float(bbox[1]) + float(bbox[3])) / 2
                if 0 <= center_x < scan_width and 0 <= center_y < capture_height:
                    matched_points.add((sidebar + int(center_x), title_height + int(center_y)))
            if len(matched_points) != 1:
                return None

            # Click the detected name itself. Quantizing to fixed 72px rows
            # drifts on the current 65px list and can select a different room.
            x, y = matched_points.pop()
            xfce_window_manager = _native_xfce_module()
            xfce_window_manager._xdotool("mousemove", "--sync", str(x), str(y))
            xfce_window_manager._xdotool("click", "1")
            time.sleep(delay)
            matched, labels = self._recent_session_title_proof(target)
            if not matched:
                self.logger.warning(
                    "Sidebar OCR click did not select target: "
                    "target=%s point=(%s,%s) labels=%s retry=%s",
                    target,
                    x,
                    y,
                    labels,
                    _retry_after_cleanup,
                )
                if not _retry_after_cleanup or not self._dismiss_in_window_transient():
                    return False
                # New messages can reorder sessions during OCR or cleanup.
                # Reacquire the name; never repeat a stale coordinate.
                return self._switch_visible_session_by_ocr(
                    target, sidebar=sidebar, sessions=sessions,
                    title_height=title_height, height=height,
                    row_height=row_height, first_y=first_y,
                    visible_rows=visible_rows, delay=delay,
                    _retry_after_cleanup=False,
                ) is True
            self.logger.info(
                "Selected managed room from sidebar OCR: point=(%s,%s) title_labels=%s",
                x,
                y,
                labels,
            )
            self.last_switch_session = target
            self.last_switch_session_time = time.time()
            self.current_session_name = target
            return True

        def _switch_recent_session(self, target: str) -> bool:
            """Find a just-active managed room in the visible recent-chat list.

            Linux WeChat's global search can rank the similarly named direct
            contact “萌友小酒馆官方” above the original tavern group, and its
            index sometimes lags a rapid group rename in any managed room. A
            command message has just moved its room near the top of the recent
            list, so scan only visible rows and still require the same
            fail-closed title proof.
            """
            sidebar = int(getattr(self, "SIDE_BAR_WIDTH", 0) or 0)
            sessions = int(getattr(self, "SESSION_LIST_WIDTH", 0) or 0)
            title_height = int(getattr(self, "TITLE_BAR_HEIGHT", 0) or 0)
            height = int(getattr(getattr(self, "size_config", None), "height", 0) or 0)
            if sidebar <= 0 or sessions <= 0 or title_height <= 0 or height <= 0:
                return False
            if self._switch_sidebar_search(target):
                return True
            row_height = 65
            first_y = title_height + 54
            visible_rows = max(0, min(10, (height - first_y - 40) // row_height + 1))
            delay = max(0.6, min(float(getattr(self, "switch_contact_delay", 0.8)), 1.0))
            has_title_reference = self._load_room_route_reference(
                native_session_search_target(target), "title"
            ) is not None
            # A command has just made its source room the first recent session.
            # Try that fixed row before paying for a full-sidebar OCR pass;
            # exact title OCR makes this fail closed if another room raced it.
            xfce_window_manager = _native_xfce_module()
            x = sidebar + min(90, max(50, sessions - 40))
            y = first_y
            xfce_window_manager._xdotool("mousemove", "--sync", str(x), str(y))
            xfce_window_manager._xdotool("click", "1")
            time.sleep(delay)
            matched, labels = self._recent_session_title_proof(
                target, pixels_only=has_title_reference,
            )
            if matched:
                self.logger.info(
                    "Selected managed room from fixed first recent row: title_labels=%s",
                    labels,
                )
                self.last_switch_session = target
                self.last_switch_session_time = time.time()
                self.current_session_name = target
                return True
            ocr_switch = self._switch_visible_session_by_ocr(
                target,
                sidebar=sidebar,
                sessions=sessions,
                title_height=title_height,
                height=height,
                row_height=row_height,
                first_y=first_y,
                visible_rows=visible_rows,
                delay=delay,
            )
            if ocr_switch is True:
                return True
            if ocr_switch is False:
                # OCR proved the exact target row, but even a focused Escape
                # cleanup could not activate it. Clicking every other row only
                # wastes seconds and risks moving farther from the target.
                return False
            self._clear_session_search()
            # A missed sidebar label used to cause up to ten full title OCR
            # calls. Scan calibrated title pixels first; only if the entire
            # scan fails do an OCR pass to recover a stale reference safely.
            passes = (True, False) if has_title_reference else (False,)
            for pixels_only in passes:
                for row_index in range(visible_rows):
                    y = first_y + row_index * row_height
                    xfce_window_manager._xdotool("mousemove", "--sync", str(x), str(y))
                    xfce_window_manager._xdotool("click", "1")
                    time.sleep(delay)
                    matched, labels = self._recent_session_title_proof(
                        target, pixels_only=pixels_only,
                    )
                    if matched:
                        self.logger.info(
                            "Selected managed room from recent sessions: "
                            "row=%s title_labels=%s",
                            row_index + 1,
                            labels,
                        )
                        self.last_switch_session = target
                        self.last_switch_session_time = time.time()
                        self.current_session_name = target
                        return True
            return False

        def switch_session(self, target: str) -> bool:
            route = self._room_window_route
            if route is not None and route[0] == str(target or "").strip():
                self.logger.info("Using fullscreen room window for %s", target)
                self.last_switch_session = target
                self.last_switch_session_time = time.time()
                self.current_session_name = target
                return True
            if self._room_layout_active:
                # The prepared room window belongs to another target. Return
                # to the main window before any sidebar coordinate is used.
                self._room_window_route = None
                self._use_main_layout()
                window_id = str(getattr(self, "window_id", "") or "")
                if window_id and not self._activate_main_window_and_verify(window_id):
                    self._invalidate_verified_session()
                    return False
            if self._can_reuse_verified_session(target):
                self.logger.info("Skipping repeated room search for verified session: %s", target)
                return True
            # A failed search can leave any of the probed rooms selected.
            # Invalidate *before* touching UI, including upstream's own cache.
            self._invalidate_verified_session()
            success = False
            try:
                success = self._switch_session_uncached(target)
                if success:
                    self.mark_session_action_success(target)
                return success
            finally:
                if not success:
                    self._invalidate_verified_session()

        def _switch_session_uncached(self, target: str) -> bool:
            managed_recent = _uses_recent_session_fallback(target)
            if managed_recent:
                if self._switch_recent_session(target):
                    return True
                self.logger.error(
                    "Managed room was not found through the sidebar; refusing Ctrl+F fallback: %s",
                    target,
                )
                return False
            search_target = native_session_search_target(target)
            if search_target != target:
                self.logger.info(
                    "Using stable room search target: %s (display name: %s)",
                    search_target,
                    target,
                )
            original_action_delay = float(getattr(self, "action_delay", 0.3))
            original_switch_delay = float(getattr(self, "switch_contact_delay", 0.3))
            try:
                # WeChat's global-search field can retain text from the prior
                # send. Ensure results have time to settle, then require OCR
                # proof of the selected title before an action handler is
                # allowed to type or paste anything into the conversation.
                self.action_delay = max(original_action_delay, 0.6)
                self.switch_contact_delay = max(original_switch_delay, 0.8)
                for attempt in range(1, 3):
                    self._clear_session_search()
                    switched = super().switch_session(search_target)
                    labels = self._current_session_title_labels() if switched else []
                    if switched and native_session_title_matches(target, labels):
                        return True
                    self.logger.error(
                        "Selected WeChat session did not match target (attempt %s/2): "
                        "target=%s title_labels=%s",
                        attempt,
                        search_target,
                        labels,
                    )
                    self._invalidate_verified_session()
                return False
            finally:
                self.action_delay = original_action_delay
                self.switch_contact_delay = original_switch_delay

    return NativeStableRoomWindowManager


def native_rpa_controller_class(base: type) -> type:
    """Serialise RPA actions with the room-window bootstrap.

    Upstream initialises the chat window from its WindowInitLoop thread while
    the RPA worker may already be consuming queued sends. Both drive the same
    mouse and keyboard, so they share the window manager's UI lock.
    """

    class NativeSerializedRPAController(base):
        def execute_action(self, action: Any) -> bool:
            manager = self.window_manager
            lock = getattr(manager, "_rpa_ui_lock", None)
            if lock is None:
                return super().execute_action(action)
            with lock:
                result = super().execute_action(action)
            refresh = getattr(manager, "schedule_room_window_refresh", None)
            if callable(refresh):
                refresh()
            return result

    return NativeSerializedRPAController


def active_wechat_account_dir(
    accounts: Iterable[Any],
    *,
    proc_root: Path = Path("/proc"),
) -> Path | None:
    """Return the account storage currently held open by Linux WeChat.

    Several previously logged-in accounts can remain below xwechat_files. The
    upstream fallback selects the account with the most historical tables,
    which can silently keep reading an old account after a login switch.
    Open database descriptors are authoritative for the running client.
    """
    candidates = list(accounts)
    if not candidates:
        return None
    counts: Counter[Path] = Counter()
    uid = os.getuid()
    for process in proc_root.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != uid:
                continue
            executable = (process / "exe").resolve(strict=True)
            if Path("/opt/wechat") not in executable.parents and executable != Path(
                "/opt/wechat/wechat"
            ):
                continue
            descriptors = process / "fd"
            for descriptor in descriptors.iterdir():
                try:
                    target = descriptor.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue
                if "db_storage" not in target.parts or not target.name.endswith(
                    (".db", ".db-wal", ".db-shm")
                ):
                    continue
                for account in candidates:
                    account_dir = Path(account.account_dir)
                    if target == account_dir or account_dir in target.parents:
                        counts[account_dir] += 1
                        break
        except (OSError, RuntimeError):
            continue
    if not counts:
        return None
    leaders = [path for path, count in counts.items() if count == max(counts.values())]
    if len(leaders) != 1:
        raise RuntimeError("Cannot uniquely identify the active WeChat account from open databases")
    return leaders[0]


def native_scanner_class(base: type) -> type:
    class NativeSqlCipherKeyScanner(base):
        def scan(self, database_paths: Iterable[Path]) -> Any:
            """Scan both legacy plaintext and WeChat 4.1.13 Config.Cipher keys."""
            from wechat_ai_bot.services.core.linux_sqlcipher import (
                SQLITE_HEADER,
                SqlCipherKeyScanResult,
                database_page1,
            )

            started = time.time()
            result = SqlCipherKeyScanResult()
            pages_by_salt: dict[bytes, list[tuple[Path, bytes]]] = {}
            for path in sorted({Path(path) for path in database_paths}):
                try:
                    page = database_page1(path)
                except OSError as exc:
                    result.errors.append(f"{path}: {type(exc).__name__}: {exc}")
                    continue
                if page.startswith(SQLITE_HEADER) or len(page) < 4096:
                    continue
                pages_by_salt.setdefault(page[:16], []).append((path, page))
            if not pages_by_salt:
                result.duration_seconds = time.time() - started
                return result

            found_by_salt: dict[bytes, str] = {}
            seen_candidates: set[bytes] = set()

            def accept(candidate: bytes) -> None:
                if candidate in seen_candidates:
                    return
                seen_candidates.add(candidate)
                result.candidate_count += 1
                self._match_candidate(candidate, pages_by_salt, found_by_salt)

            def publish_found() -> None:
                for salt, raw_key in found_by_salt.items():
                    for path, _page in pages_by_salt.get(salt, []):
                        result.found_keys[path] = raw_key

            for pid in self._wechat_pids():
                result.scanned_pids.append(pid)
                try:
                    memory = open(f"/proc/{pid}/mem", "rb", buffering=0)
                except OSError as exc:
                    result.errors.append(f"pid {pid}: {type(exc).__name__}: {exc}")
                    continue

                with memory:
                    regions = self._readable_regions(pid)
                    cipher_names: set[int] = set()
                    for start, end in regions:
                        carry = b""
                        position = start
                        while position < end:
                            try:
                                memory.seek(position)
                                chunk = memory.read(min(self.chunk_size, end - position))
                            except (OSError, OverflowError):
                                break
                            if not chunk:
                                break
                            data = carry + chunk
                            base_address = position - len(carry)
                            for match in self._hex_key_matches(data):
                                accept(match)
                            for match in re.finditer(re.escape(_CONFIG_CIPHER_NAME), data):
                                cipher_names.add(base_address + match.start())
                            carry = data[-256:]
                            position += len(chunk)

                    # 4.1.13 x86_64 layout: a Config.Cipher name reference is
                    # followed at +0x18 by the config pointer; its payload is
                    # a libc++-style byte string at config+0x90. Probe only
                    # references to the exact name+length pair and fail closed
                    # unless a candidate passes the existing SQLCipher HMAC.
                    references: set[int] = set()
                    patterns = {
                        struct.pack("<Q", address) + struct.pack("<Q", len(_CONFIG_CIPHER_NAME))
                        for address in cipher_names
                    }
                    if patterns:
                        for start, end in regions:
                            carry = b""
                            position = start
                            while position < end:
                                try:
                                    memory.seek(position)
                                    chunk = memory.read(min(self.chunk_size, end - position))
                                except (OSError, OverflowError):
                                    break
                                if not chunk:
                                    break
                                data = carry + chunk
                                base_address = position - len(carry)
                                for pattern in patterns:
                                    for match in re.finditer(re.escape(pattern), data):
                                        references.add(base_address + match.start())
                                carry = data[-256:]
                                position += len(chunk)

                    decoded_payload = False
                    for reference in references:
                        pointer = self._read_process_memory(memory, reference + 0x18, 8)
                        if pointer is None:
                            continue
                        config_address = struct.unpack("<Q", pointer)[0]
                        if not 0x10000 <= config_address < 0x800000000000:
                            continue
                        obj = self._read_process_memory(memory, config_address + 0x90, 0x28)
                        if obj is None:
                            continue
                        data_address = struct.unpack_from("<Q", obj, 8)[0]
                        data_length = struct.unpack_from("<Q", obj, 16)[0]
                        # The reference keyscan accepts payloads up to 8192 bytes
                        # (config_keyscan: data_len <= 8192); a 4 KiB-only bound
                        # would drop a larger Config.Cipher block after the
                        # pointer chain already resolved.  Candidates are still
                        # page-HMAC verified, so a loose bound only costs a read.
                        if not 0x10000 <= data_address < 0x800000000000 or not 0 < data_length <= 8192:
                            continue
                        blob = self._read_process_memory(memory, data_address, int(data_length))
                        if blob is None:
                            continue
                        candidates = decode_config_cipher_keys(blob)
                        if candidates:
                            decoded_payload = True
                        for candidate in candidates:
                            accept(candidate)

                    publish_found()
                    # The main WeChat process owns the complete Config.Cipher
                    # registry. Once decoded, scanning renderer/helper memory
                    # only wastes CPU and cannot add another account's keys.
                    if decoded_payload and result.found_keys:
                        break

            result.duration_seconds = time.time() - started
            return result

        @staticmethod
        def _read_process_memory(memory: Any, address: int, size: int) -> bytes | None:
            try:
                memory.seek(address)
                value = memory.read(size)
                return value if len(value) == size else None
            except (OSError, OverflowError):
                return None

        @staticmethod
        def _hex_key_matches(data: bytes) -> Iterable[bytes]:
            # Keep compatibility with old Linux WeChat releases without
            # depending on a private regex constant from the upstream module.
            for match in _CONFIG_CIPHER_KEY_RE.finditer(data):
                run = match.group(1)
                if len(run) < 64:
                    continue
                try:
                    yield bytes.fromhex(run[:64].decode("ascii"))
                except ValueError:
                    continue

        def _readable_regions(self, pid: int) -> list[tuple[int, int]]:
            # CentOS may expose readable [vsyscall] at ffffffffff600000.
            # Python FileIO.seek takes signed off_t; this kernel mapping is not
            # user-space key storage and raises OverflowError before any read.
            #
            # Upstream drops every mapping larger than max_region_size (256 MB,
            # linux_sqlcipher.py:247) while the reference keyscan has no such
            # cap.  A Config.Cipher registry that happens to sit in a large
            # anonymous mapping would be skipped silently -- the one failure
            # mode this scanner must not have.  4 GiB keeps the guard against a
            # degenerate address space while covering any mapping a real WeChat
            # process can hold (measured readable memory: ~2.7 GB).
            self.max_region_size = max(self.max_region_size, 1 << 32)
            return [(start, end) for start, end in super()._readable_regions(pid)
                    if 0 <= start < end <= (1 << 63)]

        def _wechat_pids(self) -> list[int]:
            # Upstream's command-line substring also matches our Python bot and
            # every shell in /opt/wechat-points. Read only the WeChat executable
            # and its native helpers owned by this service user.
            pids: list[int] = []
            names = {name.casefold() for name in self.process_names}
            for pid in super()._wechat_pids():
                process = Path('/proc') / str(pid)
                try:
                    if process.stat().st_uid != os.getuid():
                        continue
                    executable = (process / 'exe').resolve(strict=True)
                    comm = (process / 'comm').read_text().strip().casefold()
                    if executable.name.casefold().startswith(('python', 'bash', 'sh', 'node', 'uv')):
                        continue
                    if comm in names or Path('/opt/wechat') in executable.parents:
                        pids.append(pid)
                except (OSError, RuntimeError):
                    continue
            return pids

    return NativeSqlCipherKeyScanner


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return int(info.st_dev), int(info.st_ino)


def _database_generation(path: Path) -> tuple[tuple[int, int] | None, ...]:
    """Identify the main file and WAL sidecars held by a cached reader."""
    return tuple(_file_identity(Path(f"{path}{suffix}")) for suffix in ("", "-wal", "-shm"))


_MOUNTINFO_ESCAPE_RE = re.compile(r"\\([0-7]{3})")


def _mountinfo_path(value: str) -> str:
    return _MOUNTINFO_ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 8)), value)


def path_is_on_readonly_mount(
    path: Path,
    *,
    mountinfo_text: str | None = None,
) -> bool:
    """Return whether the longest matching Linux mount is read-only."""
    try:
        resolved = path.resolve(strict=False)
        text = (
            mountinfo_text
            if mountinfo_text is not None
            else Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace")
        )
    except OSError:
        return False
    best_length = -1
    readonly = False
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 6:
            continue
        mount_point = Path(_mountinfo_path(fields[4]))
        try:
            resolved.relative_to(mount_point)
        except ValueError:
            continue
        length = len(mount_point.parts)
        if length > best_length:
            best_length = length
            readonly = "ro" in fields[5].split(",")
    return best_length >= 0 and readonly


def native_database_service_class(base: type) -> type:
    class NativeCurrentAccountDatabaseService(base):
        def __init__(self, user_info: Any, **kwargs: Any):
            self._configured_user_account = user_info.account
            self._native_last_poll_at = 0
            self._native_last_rotation_at = 0
            self._native_message_connection_reopens = 0
            self._native_contact_connection_reopens = 0
            self._native_file_generations: dict[
                Path, tuple[tuple[int, int] | None, ...]
            ] = {}
            self._native_verified_readonly_mounts: set[Path] = set()
            self._native_require_readonly_mount = os.environ.get(
                "WECHAT_REQUIRE_READONLY_DB_MOUNT", ""
            ).strip().lower() in {"1", "true", "yes", "on"}
            super().__init__(user_info=user_info, **kwargs)

        def _connection(self, db_path: Path) -> Any:
            db_path = Path(db_path)
            if (
                self._native_require_readonly_mount
                and db_path not in self._native_verified_readonly_mounts
            ):
                if not path_is_on_readonly_mount(db_path):
                    raise RuntimeError(
                        f"Refusing to open live database outside read-only mount namespace: {db_path}"
                    )
                self._native_verified_readonly_mounts.add(db_path)
            if db_path in self._connections:
                if self._native_file_generations.get(db_path) == _database_generation(db_path):
                    return self._connections[db_path]
                self._rotate_connection(db_path)
            key = self._keys.get(db_path)
            if not key:
                raise RuntimeError('SQLCipher key unavailable for requested database')
            # The production systemd unit bind-mounts xwechat_files read-only
            # inside only this service's mount namespace. SQLite 3.22+ can read
            # WAL mode when existing -wal/-shm files are readable, and the
            # kernel rejects every write/truncate attempt. The writer's shared
            # wal-index remains visible, so an autocommit long connection sees
            # new commits without a copied database or per-event reconnect.
            uri = db_path.resolve().as_uri() + '?mode=ro'
            conn = self._driver.connect(uri, uri=True, check_same_thread=False,
                                        isolation_level=None, cached_statements=0)
            try:
                for sql in (f'PRAGMA key = "x\'{key}\'"', 'PRAGMA busy_timeout = 1000',
                            'PRAGMA query_only = ON', 'select count(*) from sqlite_master'):
                    cursor = conn.execute(sql)
                    try:
                        cursor.fetchall()
                    finally:
                        cursor.close()
            except Exception:
                conn.close()
                raise
            self._connections[db_path] = conn
            self._native_file_generations[db_path] = _database_generation(db_path)
            return conn

        def _drop_connection(self, db_path: Path) -> None:
            self._native_file_generations.pop(Path(db_path), None)
            super()._drop_connection(Path(db_path))

        def _rotate_connection(self, db_path: Path) -> None:
            """Reopen only when the DB/WAL/SHM inode generation changes."""
            self._drop_connection(db_path)
            self._native_last_rotation_at = int(time.time())
            if db_path in {Path(path) for path, _table, _username in self._message_tables()}:
                self._native_message_connection_reopens += 1

        def execute_query(self, db_path: Path, query: str, params: tuple = ()) -> list[tuple]:
            with self._lock:
                for attempt in range(2):
                    try:
                        cursor = self._connection(Path(db_path)).execute(query, params)
                        try:
                            return list(cursor.fetchall())
                        finally:
                            cursor.close()
                    except Exception as error:
                        if attempt or not self._is_recoverable_database_error(error):
                            raise
                        self._drop_connection(Path(db_path))
                        time.sleep(0.05)
            return []

        def check_new_messages(self) -> list:
            with self._lock:
                # inotify wakes a cached, autocommit read connection. The
                # service's read-only mount namespace lets it share WeChat's
                # current WAL index but makes source mutation impossible at
                # the VFS layer. DB/WAL/SHM replacement is detected by inode.
                messages = super().check_new_messages()
                self._native_last_poll_at = int(time.time())
                return messages

        def message_wal_directories(self) -> list[Path]:
            """Return live message directories for the inotify wakeup layer."""
            with self._lock:
                return sorted({
                    Path(path).parent for path, _table, _username in self._message_tables()
                })

        def get_messages_by_username_types(
            self,
            username: str,
            local_types: Iterable[int],
            *,
            start_timestamp: int | None = None,
            end_timestamp: int | None = None,
            order: str = "asc",
            limit: int | None = None,
        ) -> list[tuple]:
            """Read selected native message types without filtering in Python."""
            types = tuple(dict.fromkeys(int(value) for value in local_types))
            if not types:
                return []
            direction = "desc" if str(order).lower() == "desc" else "asc"
            result: list[tuple] = []
            for db_path in self.get_db_path_by_username(username):
                table = self._table_for_username(db_path, username)
                if not table:
                    continue
                clauses = [f"local_type in ({','.join('?' for _ in types)})"]
                params: list[Any] = list(types)
                if start_timestamp is not None:
                    clauses.append("create_time >= ?")
                    params.append(int(start_timestamp))
                if end_timestamp is not None:
                    clauses.append("create_time <= ?")
                    params.append(int(end_timestamp))
                sql = (
                    f"select {self._message_column_sql()} from {self._q(table)} "
                    f"where {' and '.join(clauses)} order by sort_seq {direction}"
                )
                if limit is not None:
                    sql += " limit ?"
                    params.append(max(0, int(limit)))
                result.extend(
                    self._normalize_message_row(row, Path(db_path))
                    for row in self.execute_query(Path(db_path), sql, tuple(params))
                )
            reverse = direction == "desc"
            result.sort(key=lambda row: (row[3] or 0, row[5] or 0), reverse=reverse)
            return result if limit is None else result[: max(0, int(limit))]

        def refresh_contact_snapshot(self) -> bool:
            """Discard the cached contact.db reader before a score preflight.

            This narrow hook is called only for a candidate points message so
            a newly replaced contact DB/WAL generation is opened immediately.
            """
            with self._lock:
                database_path = self._db("contact/contact.db")
                if not database_path:
                    return False
                path = Path(database_path)
                if path in self._connections:
                    self._drop_connection(path)
                    self._native_contact_connection_reopens += 1
                return True

        def get_status(self) -> dict:
            return {**super().get_status(),
                    'last_message_poll_at': self._native_last_poll_at,
                    'last_read_connection_rotation_at': self._native_last_rotation_at,
                    'message_connection_reopens': self._native_message_connection_reopens,
                    'contact_connection_reopens': self._native_contact_connection_reopens,
                    'readonly_mount_required': self._native_require_readonly_mount,
                    'readonly_mount_verified_databases': len(
                        self._native_verified_readonly_mounts
                    )}

        def _select_primary_account(self) -> None:
            configured = self.active_account or self._configured_user_account
            if configured:
                return super()._select_primary_account()
            current_directory = active_wechat_account_dir(self._accounts)
            if current_directory is not None:
                for account in self._accounts:
                    if Path(account.account_dir) == current_directory:
                        self._primary_account = account
                        self.user_info.account = account.account_id
                        self.logger.info(
                            "Selected current Linux WeChat account storage: %s",
                            self._mask(account.account_id),
                        )
                        return
            super()._select_primary_account()

    return NativeCurrentAccountDatabaseService


def native_message_service_class(
    base: type,
    *,
    wakeup_factory: Any = InotifyDirectoryWakeup,
) -> type:
    """Replace fixed 250 ms scans with WAL wakeups plus a bounded fallback."""

    class NativeWalMessageService(base):
        _wal_debounce_seconds = 0.03
        _wal_retry_seconds = (0.05, 0.15)

        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, **kwargs)
            self._wal_wakeup = wakeup_factory(wechat_message_wal_event)

        def _message_directories(self) -> list[Path]:
            getter = getattr(self.db, "message_wal_directories", None)
            if callable(getter):
                return list(getter())
            tables = getattr(self.db, "_message_tables", lambda: ())()
            return sorted({Path(path).parent for path, _table, _username in tables})

        def _message_loop(self) -> None:
            retries: list[float] = []
            try:
                while self.is_running:
                    if self.is_paused:
                        time.sleep(1)
                        continue
                    try:
                        messages = self.db.check_new_messages()
                        self._consecutive_errors = 0
                        if messages:
                            retries.clear()
                            for msg in messages:
                                self.logger.info(
                                    "新数据库消息入队: db=%s table=%s type=%s",
                                    Path(msg[1][-1]).name,
                                    msg[0],
                                    msg[1][2] if len(msg[1]) > 2 else "",
                                )
                                self.message_queue.put(msg)
                            if self.callback:
                                self.callback(messages)
                            # Drain another bounded source page immediately.
                            # A WAL event is coalesced and one upstream query is
                            # capped at 100 rows, so waiting here could strand a
                            # burst until the safety poll.
                            continue
                        elif retries:
                            time.sleep(retries.pop(0))
                            continue

                        self._wal_wakeup.update_directories(self._message_directories())
                        if self._wal_wakeup.wait(self.poll_interval):
                            # IN_MODIFY may precede the SQLite commit marker by
                            # a few milliseconds. Query once after a short
                            # debounce, then twice more before the safety poll.
                            retries = list(self._wal_retry_seconds)
                            time.sleep(self._wal_debounce_seconds)
                            drain = getattr(self._wal_wakeup, "drain", None)
                            if callable(drain):
                                drain()
                    except Empty:
                        time.sleep(1)
                    except Exception as exc:
                        if self.is_running:
                            self.logger.error("数据库消息监听出错: %s", exc, exc_info=True)
                            self._consecutive_errors += 1
                            if self._consecutive_errors >= 3:
                                self._try_refresh_database()
                        time.sleep(1)
            finally:
                self._wal_wakeup.close()

        def get_status(self) -> dict[str, Any]:
            return {
                **super().get_status(),
                "mode": "wal-inotify" if self._wal_wakeup.available else "poll-fallback",
                "wal_watch_count": self._wal_wakeup.watch_count,
                "wal_last_error": self._wal_wakeup.last_error,
            }

    return NativeWalMessageService


def main() -> Any:
    # Upstream logs one INFO line for every decoded row. A first full import can
    # contain tens of thousands of rows and gains no diagnostic value from
    # those lines; warnings/errors remain visible.
    factory_logger = logging.getLogger(
        "wechat_ai_bot.services.core.message_factory_service"
    )
    factory_logger.setLevel(logging.WARNING)
    factory_logger.addFilter(_UnknownMessageNoiseFilter())
    from wechat_ai_bot.common import queues
    queues.get_queue_stats = native_queue_stats(
        queues.get_queue_stats, queues.rpa_task_queue, queues.message_queue
    )
    # debug may have been imported by a plugin before this native entry point.
    from wechat_ai_bot.mcp import debug
    debug.get_queue_stats = queues.get_queue_stats
    from wechat_ai_bot.services.core import async_plugin_runner, processor_service
    tracked_runner = native_async_runner_class(async_plugin_runner.AsyncPluginRunner)
    async_plugin_runner.AsyncPluginRunner = tracked_runner
    processor_service.AsyncPluginRunner = tracked_runner
    processor_service.ProcessorService = native_processor_service_class(
        processor_service.ProcessorService
    )
    from wechat_ai_bot.weixin import message_factory
    message_factory.FACTORY_REGISTRY[message_factory.MessageType.Quote] = (
        native_quote_message_factory_class(message_factory.TextMessageFactory)()
    )
    message_factory.FACTORY_REGISTRY[NATIVE_RELAY_LOCAL_TYPE] = (
        native_relay_message_factory_class(message_factory.TextMessageFactory)()
    )
    from wechat_ai_bot.rpa import ocr_processor
    ocr_processor.OCRProcessor = native_ocr_processor_class(
        ocr_processor.OCRProcessor
    )
    from wechat_ai_bot.services.core import linux_database_service, linux_sqlcipher
    linux_database_service.SqlCipherKeyScanner = native_scanner_class(linux_sqlcipher.SqlCipherKeyScanner)
    linux_database_service.LinuxDatabaseService = native_database_service_class(
        linux_database_service.LinuxDatabaseService
    )
    from wechat_ai_bot.services.core import message_service
    message_service.MessageService = native_message_service_class(
        message_service.MessageService
    )
    from wechat_ai_bot.rpa import xfce_window_manager
    xfce_window_manager.XFCEWindowManager = native_window_manager_class(
        xfce_window_manager.XFCEWindowManager
    )
    from wechat_ai_bot.rpa import controller as rpa_controller, message_sender
    # Upstream inserts 0.5..1.5 seconds of random sleep before *every* send,
    # even though this deployment already has a token-bucket limiter and a
    # serial action queue.  Keep those real safeguards, but remove the pure
    # jitter so a verified same-room reply starts immediately.
    class _ImmediatePreSendJitter:
        @staticmethod
        def uniform(_lower: float, _upper: float) -> float:
            return 0.0

    rpa_controller.random = _ImmediatePreSendJitter()
    rpa_controller.RPAController = native_rpa_controller_class(
        rpa_controller.RPAController
    )
    native_message_sender = native_message_sender_class(message_sender.MessageSender)
    message_sender.MessageSender = native_message_sender
    rpa_controller.MessageSender = native_message_sender
    # Controller imports this public package attribute while registering its
    # handlers. Patch both exports before importing the upstream bot so the
    # feature remains in our compatibility layer and never modifies lib/.
    from wechat_ai_bot.rpa import action_handlers
    from wechat_ai_bot.rpa.action_handlers import send_text_message_handler
    native_text_handler = native_send_text_handler_class(
        send_text_message_handler.SendTextMessageHandler
    )
    send_text_message_handler.SendTextMessageHandler = native_text_handler
    action_handlers.SendTextMessageHandler = native_text_handler
    from wechat_ai_bot.bot import main as upstream_main
    return upstream_main()


if __name__ == '__main__':
    main()
