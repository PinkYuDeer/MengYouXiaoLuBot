from pathlib import Path
from types import SimpleNamespace
import logging
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from wechat_group_stats.linux_bot import (
    active_wechat_account_dir,
    decode_config_cipher_keys,
    extract_native_relay_title,
    extract_native_quote_text,
    native_quote_message_factory_class,
    native_relay_message_factory_class,
    native_rpa_controller_class,
    native_message_sender_class,
    native_ocr_processor_class,
    native_send_text_handler_class,
    native_scanner_class,
    native_session_search_target,
    native_session_uses_ui_remark,
    native_session_title_matches,
    native_window_manager_class,
    native_queue_stats,
    native_async_runner_class,
    native_processor_service_class,
    parse_native_relay_template,
    path_is_on_readonly_mount,
    mention_unique_candidate_pixel_changed,
    mention_unique_candidate_from_caret,
    _UnknownMessageNoiseFilter,
    single_mention_popup_from_diff,
    image_difference_ratio,
    _image_rgb_snapshot,
    _snapshot_changed_columns,
    _snapshot_difference_ratio,
)


class _FakeImage:
    def __init__(self, width, height, pixels=None):
        self.size = (width, height)
        self._pixels = pixels or [(255, 255, 255)] * (width * height)

    def convert(self, _mode):
        return self

    def getdata(self):
        return self._pixels

    def load(self):
        width, _height = self.size

        class Pixels:
            def __getitem__(_self, point):
                x, y = point
                return self._pixels[y * width + x]

        return Pixels()

    def with_rectangle(self, left, top, right, bottom, value=(215, 215, 215)):
        width, height = self.size
        pixels = list(self._pixels)
        for y in range(max(0, top), min(height, bottom + 1)):
            for x in range(max(0, left), min(width, right + 1)):
                pixels[y * width + x] = value
        return _FakeImage(width, height, pixels)


class NativeMessageSenderTests(unittest.TestCase):
    def test_mention_focuses_the_calibrated_lower_composer(self):
        calls = []

        class Upstream:
            logger = SimpleNamespace(warning=lambda *args: None)

            def __init__(self):
                self.window_manager = SimpleNamespace(
                    size_config=SimpleNamespace(width=1008, height=1820),
                    MSG_TOP_X=301,
                    MSG_TOP_Y=52,
                    MSG_WIDTH=707,
                    MSG_HEIGHT=1408,
                    activate_input_box=lambda: False,
                )

        sender = native_message_sender_class(Upstream)()
        xfce = SimpleNamespace(_xdotool=lambda *args: calls.append(args))
        with patch(
            "wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(sender._focus_mention_composer())

        self.assertEqual(calls[-1], ("click", "1"))
        self.assertIn(("mousemove", "--sync", "536", "1730"), calls)

    def test_plain_text_focus_clicks_above_toolbar(self):
        calls = []

        class Upstream:
            logger = SimpleNamespace(warning=lambda *args: None)

            def __init__(self):
                self.action_delay = 0
                self.size_config = SimpleNamespace(width=1008, height=1820)
                self.MSG_TOP_X = 321
                self.MSG_TOP_Y = 63
                self.MSG_WIDTH = 687
                self.MSG_HEIGHT = 1616

            def activate_input_box(self, offset_x=0):
                calls.append(("fallback", offset_x))
                return False

        manager = native_window_manager_class(Upstream)()
        xfce = SimpleNamespace(_xdotool=lambda *args: calls.append(args))
        with patch(
            "wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(manager.activate_input_box())

        self.assertIn(("mousemove", "--sync", "550", "1734"), calls)
        self.assertEqual(calls[-1], ("click", "1"))
        self.assertNotIn(("fallback", 0), calls)

    def test_recovery_clicks_cancel_only_for_favourite_confirmation(self):
        calls = []

        class Upstream:
            logger = SimpleNamespace(warning=lambda *args: None)

            def __init__(self):
                self.action_delay = 0
                self.window_id = "42"
                self.size_config = SimpleNamespace(width=1008, height=1820)
                self.MSG_TOP_X = 321
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **_kwargs: object()
                )
                self.ocr_processor = SimpleNamespace(
                    process_image=lambda **_kwargs: [
                        {"label": "发送收藏给“萌友0群”", "pixel_bbox": [80, 120, 360, 155]},
                        {"label": "取消", "pixel_bbox": [370, 570, 460, 610]},
                        {"label": "发送", "pixel_bbox": [500, 570, 590, 610]},
                    ]
                )

        manager = native_window_manager_class(Upstream)()
        xfce = SimpleNamespace(
            _run=lambda *args: calls.append(("run", *args)) or SimpleNamespace(returncode=0),
            _xdotool=lambda *args: calls.append(args),
        )
        with patch(
            "wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(manager._dismiss_in_window_transient())

        self.assertIn(("key", "Escape"), calls)
        # OCR region begins at x=101, y=364; cancel centre is (415,590).
        self.assertIn(("mousemove", "--sync", "516", "954"), calls)
        self.assertEqual(calls[-1], ("click", "1"))

    def test_failed_native_mention_degrades_to_a_visible_prefix(self):
        events = []

        class Upstream:
            logger = SimpleNamespace(error=lambda *args: None, warning=lambda *args: None)

            @staticmethod
            def _normalize_mention_name(value):
                return str(value).strip().lstrip("@")

        sender = native_message_sender_class(Upstream)()
        sender._focus_mention_composer = lambda: True
        sender._capture_mention_caret_probe = lambda: None
        sender._select_mention_candidate_with_enter = lambda *_args, **_kwargs: False
        mouse = SimpleNamespace(
            press=lambda key: events.append(("press", key)),
            hotkey=lambda *keys: events.append(("hotkey", *keys)),
        )
        with patch(
            "wechat_group_stats.linux_bot._native_relay_modules",
            return_value=(mouse, lambda value: events.append(("clipboard", value)) or True),
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(sender.mention_user("玩家#1234"))

        self.assertIn(("clipboard", "玩家#1234"), events)
        self.assertIn(("clipboard", "@玩家#1234 "), events)

    def test_one_pixel_proves_only_the_bottom_aligned_unique_candidate(self):
        background = (250, 250, 250)
        selected = (213, 213, 215)
        self.assertTrue(mention_unique_candidate_pixel_changed(background, selected))
        self.assertFalse(mention_unique_candidate_pixel_changed(background, background))
        self.assertFalse(mention_unique_candidate_pixel_changed(background, (235, 210, 210)))

    def test_caret_relative_probe_handles_horizontally_shifted_candidate_popup(self):
        before = _FakeImage(220, 80)
        unique = before.with_rectangle(10, 20, 150, 40, value=(213, 213, 215))
        unique = unique.with_rectangle(20, 55, 80, 65, value=(20, 20, 20))
        multiple = before.with_rectangle(10, 20, 150, 40, value=(238, 238, 240))
        multiple = multiple.with_rectangle(20, 55, 42, 65, value=(20, 20, 20))
        baseline = (before, [300, 1000, 220, 80], 1150)

        matched, point, old, new = mention_unique_candidate_from_caret(
            baseline,
            (unique, [300, 1000, 220, 80], 1150),
        )
        self.assertTrue(matched)
        self.assertEqual(point, (380, 1033))
        self.assertEqual((old, new), ((255, 255, 255), (213, 213, 215)))

        matched, point, old, new = mention_unique_candidate_from_caret(
            baseline,
            (multiple, [300, 1000, 220, 80], 1150),
        )
        self.assertFalse(matched)
        self.assertEqual(point, (342, 1033))
        self.assertEqual((old, new), ((255, 255, 255), (238, 238, 240)))

    def test_crops_candidate_ocr_and_clicks_the_proven_row(self):
        clicks = []

        class Upstream:
            logger = SimpleNamespace(info=lambda *args: None, warning=lambda *args: None)

            def _mention_candidate_region(self, _send_button):
                return [300, 900, 700, 500]

            def _find_mention_candidate(self, _mention_name):
                return ({
                    "label": "测试玩家",
                    "pixel_bbox": [40, 120, 140, 150],
                    "mention_score": 2.0,
                }, [300, 1160, 700, 240])

        sender = native_message_sender_class(Upstream)()
        self.assertEqual(sender._mention_candidate_region([0, 0, 0, 0]), [300, 1160, 700, 240])
        mouse = SimpleNamespace(click=lambda x, y: clicks.append((x, y)))
        with patch(
            "wechat_group_stats.linux_bot._native_relay_modules",
            return_value=(mouse, lambda _text: True),
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(sender._select_mention_candidate_with_enter("测试玩家"))
        self.assertEqual(clicks, [(390, 1295)])

    def test_pixel_diff_accepts_exactly_one_compact_candidate_row(self):
        before = _FakeImage(300, 160)
        after = before.with_rectangle(12, 92, 165, 131)
        self.assertTrue(single_mention_popup_from_diff(before, after))

    def test_pixel_diff_rejects_multiple_rows_and_small_noise(self):
        before = _FakeImage(300, 160)
        multiple = before.with_rectangle(12, 52, 165, 131)
        self.assertFalse(single_mention_popup_from_diff(before, multiple))
        noise = before.with_rectangle(20, 115, 35, 126, value=(0, 0, 0))
        self.assertFalse(single_mention_popup_from_diff(before, noise))

    def test_image_difference_ratio_counts_material_pixel_changes(self):
        before = _FakeImage(200, 100)
        after = before.with_rectangle(0, 0, 99, 49)
        self.assertAlmostEqual(image_difference_ratio(before, after), 0.25)

    def test_room_reference_tolerates_translation_but_rejects_changed_glyph(self):
        reference_image = _FakeImage(52, 28).with_rectangle(8, 7, 33, 20, value=(0, 0, 0))
        translated = _FakeImage(52, 28).with_rectangle(10, 9, 35, 22, value=(0, 0, 0))
        changed = translated.with_rectangle(37, 10, 40, 17, value=(0, 0, 0))
        reference = _image_rgb_snapshot(reference_image)
        self.assertEqual(_snapshot_difference_ratio(reference, translated), 0.0)
        self.assertGreater(_snapshot_difference_ratio(reference, changed), 0.005)


class NativeOCRProcessorTests(unittest.TestCase):
    def test_small_ui_crop_uses_fast_detector_and_restores_engine_state(self):
        observed = []

        class Base:
            def __init__(self):
                self.use_remote = False
                self.local_ocr = SimpleNamespace(
                    use_cls=True,
                    text_det=SimpleNamespace(limit_type="min"),
                )

            def process_image(self, image_path=None, image=None):
                observed.append((self.local_ocr.text_det.limit_type, self.local_ocr.use_cls))
                return [{"label": "群标题"}]

        processor = native_ocr_processor_class(Base)()
        image = SimpleNamespace(size=(707, 96))
        self.assertEqual(processor.process_image(image=image), [{"label": "群标题"}])
        self.assertEqual(observed, [("max", False)])
        self.assertEqual(processor.local_ocr.text_det.limit_type, "min")
        self.assertTrue(processor.local_ocr.use_cls)

    def test_large_image_keeps_upstream_ocr_configuration(self):
        observed = []

        class Base:
            def __init__(self):
                self.use_remote = False
                self.local_ocr = SimpleNamespace(
                    use_cls=True,
                    text_det=SimpleNamespace(limit_type="min"),
                )

            def process_image(self, image_path=None, image=None):
                observed.append((self.local_ocr.text_det.limit_type, self.local_ocr.use_cls))
                return []

        processor = native_ocr_processor_class(Base)()
        processor.process_image(image=SimpleNamespace(size=(1008, 1820)))
        self.assertEqual(observed, [("min", True)])


class NativeSqlCipherTests(unittest.TestCase):
    def test_decodes_wechat_4113_config_cipher_payload(self):
        from wechat_group_stats import linux_bot

        key = bytes(range(32))
        plaintext = b"prefix:x'" + key.hex().encode("ascii") + b"':suffix"
        mask = linux_bot._CONFIG_CIPHER_XOR_MASK
        encoded = bytes(value ^ mask[index % len(mask)] for index, value in enumerate(plaintext))
        self.assertEqual(decode_config_cipher_keys(encoded), [key])

    def test_rejects_config_cipher_noise(self):
        self.assertEqual(decode_config_cipher_keys(b"not a cipher payload"), [])

    def test_only_uninformative_upstream_unknown_type_log_is_filtered(self):
        filter_ = _UnknownMessageNoiseFilter()
        noisy = logging.LogRecord("test", logging.ERROR, "", 0,
                                  "该消息类型: -1 未找到对应的工厂", (), None)
        useful = logging.LogRecord("test", logging.ERROR, "", 0,
                                   "数据库读取失败", (), None)
        self.assertFalse(filter_.filter(noisy))
        self.assertTrue(filter_.filter(useful))


class NativeQuoteTests(unittest.TestCase):
    def test_missing_contact_prefix_does_not_prevent_quote_decoding(self):
        xml = (
            'wxid_missing:\n<?xml version="1.0"?>\n<msg><appmsg>'
            '<title>作废</title><type>57</type><refermsg>'
            '<svrid>3678123583506840967</svrid><fromusr>wxid_missing</fromusr>'
            '<chatusr/><displayname>玩家#521608</displayname>'
            '<content>第一名:玩家\n第五名:x\n@萌友小鹿机器人</content>'
            '<msgsource>&lt;msgsource&gt;&lt;atuserlist&gt;wxid_bot&lt;/atuserlist&gt;'
            '&lt;/msgsource&gt;</msgsource></refermsg></appmsg></msg>\n'
        )
        self.assertEqual(
            extract_native_quote_text(xml),
            '作废\n引用：玩家#521608: 第一名:玩家\n第五名:x\n@萌友小鹿机器人',
        )

    def test_keeps_raw_metadata_and_does_not_resolve_nested_quotes(self):
        class Base:
            def create(self, message, user_info, db, contact, room):
                return SimpleNamespace(
                    local_type=message[2], message_content=message[12], content='old',
                    server_id=message[1], real_sender_id=message[4], contact=contact,
                )

        row = [None] * 18
        row[:6] = [25081, 6578396117222222903, 244813135921, 1, 1236, 1792653332]
        row[12] = 'wxid_missing:\n<msg><appmsg><title>作废</title><type>57</type></appmsg></msg>'
        row[15] = 0
        database = SimpleNamespace()  # No referenced-message lookup is needed.
        factory = native_quote_message_factory_class(Base)()
        result = factory.create(tuple(row), None, database, None, None)
        self.assertEqual(result.content, '作废')
        self.assertEqual(result.message_content, row[12])
        self.assertEqual(result.local_type, 244813135921)
        self.assertEqual(result.real_sender_id, 1236)
        self.assertIsNone(result.contact)
        row[12] = 'wxid_missing:\n<msg><appmsg><title>作废'
        with self.assertLogs('wechat_group_stats.linux_bot', level='WARNING'):
            result = factory.create(tuple(row), None, database, None, None)
        self.assertEqual(result.content, '')
        self.assertEqual(result.message_content, row[12])

    def test_does_not_decode_other_types_or_repair_invalid_xml(self):
        for raw in (
            '<msg><appmsg><title>作废</title><type>53</type></appmsg></msg>',
            '<msg><appmsg><title>作废</title><type>57</type>',
            '作废\n引用：某玩家',
        ):
            with self.subTest(raw=raw):
                self.assertEqual(extract_native_quote_text(raw), '')
        self.assertEqual(
            extract_native_quote_text('<msg><appmsg><title>A &amp; B</title><type>57</type></appmsg></msg>'),
            'A & B',
        )


class NativeRelayTests(unittest.TestCase):
    def test_extracts_incoming_4113_relay_title_from_prefixed_xml(self):
        xml = (
            "wxid_sender:\n<?xml version=\"1.0\"?>"
            "<msg><appmsg><title>#接龙\n八排内战\n队长 玩家#1234\n\n"
            "1. 玩家#1234\n2. 另一位#5678</title><type>53</type></appmsg></msg>"
        )
        self.assertEqual(
            extract_native_relay_title(xml),
            "#接龙\n八排内战\n队长 玩家#1234\n\n1. 玩家#1234\n2. 另一位#5678",
        )
        self.assertEqual(
            extract_native_relay_title(xml.replace("<type>53</type>", "<type>5</type>")),
            "",
        )

    def test_relay_factory_keeps_native_metadata_and_exposes_plain_roster(self):
        class Base:
            def create(self, message, user_info, db, contact, room):
                return SimpleNamespace(local_type=message[2], content="old")

        row = [None] * 18
        row[2] = 227633266737
        row[12] = "<msg><appmsg><title>#接龙\n1. 玩家#1234</title><type>53</type></appmsg></msg>"
        row[15] = 0
        message = native_relay_message_factory_class(Base)().create(
            tuple(row), None, None, None, None
        )
        self.assertEqual(message.local_type, 227633266737)
        self.assertEqual(message.content, "#接龙\n1. 玩家#1234")

    def test_parses_only_the_generated_relay_shape(self):
        self.assertEqual(
            parse_native_relay_template(
                "#接龙\n八排内战  今晚欢乐局\n队长 玩家#1234\n\n1.玩家#1234"
            ),
            ("#接龙\n八排内战  今晚欢乐局\n队长 玩家#1234", "玩家#1234"),
        )
        self.assertIsNone(parse_native_relay_template("#接龙\n没有第一位"))
        self.assertIsNone(parse_native_relay_template("普通文本\n1.玩家#1234"))
        self.assertIsNone(parse_native_relay_template("#接龙\n标题\n1.玩家#1234\n2.额外"))

    def test_native_handler_fills_editor_and_never_plain_text_falls_back(self):
        events = []

        class Base:
            def execute(self, action):
                events.append(("plain", action.content))
                return True

            def _cleanup(self):
                events.append(("cleanup",))

        class WindowManager:
            size_config = SimpleNamespace(width=1008, height=1820)
            MSG_TOP_X = 301
            MSG_TOP_Y = 52
            MSG_WIDTH = 707
            MSG_HEIGHT = 1408
            TITLE_BAR_HEIGHT = 52
            action_delay = 0

            def switch_session(self, target):
                events.append(("switch", target))
                return True

            def activate_input_box(self):
                events.append(("activate",))
                return True

        class MessageSender:
            def clear_input_box(self):
                events.append(("clear",))

        results = iter([
            [{"pixel_bbox": [380, 1710, 520, 1770]}],
            [{"pixel_bbox": [380, 1210, 490, 1250]}],
            [],
            [{"pixel_bbox": [380, 1710, 520, 1770]}],
            [{"pixel_bbox": [380, 1210, 490, 1250]}],
            [],
        ])
        regions = []

        class UIHelper:
            def find_text_elements(self, **kwargs):
                events.append(("find", kwargs["text"]))
                regions.append(kwargs["region"])
                return next(results)

            def click_element(self, bbox):
                events.append(("click", bbox))

        clipboard = ""
        active_field = None
        fields = {}

        def set_clipboard(value):
            nonlocal clipboard
            clipboard = value
            events.append(("clipboard", value))
            return True

        def click_field(x, y):
            nonlocal active_field
            active_field = (x, y)
            events.append(("field", x, y))

        def hotkey(*keys):
            nonlocal clipboard
            events.append(("hotkey", *keys))
            if active_field is not None:
                if keys == ("ctrl", "v"):
                    fields[active_field] = clipboard
                elif keys == ("ctrl", "c"):
                    clipboard = fields.get(active_field, "")

        def press(key):
            events.append(("press", key))
            if active_field is not None and key == "delete":
                fields[active_field] = ""

        mouse = SimpleNamespace(click=click_field, hotkey=hotkey, press=press)
        handler = native_send_text_handler_class(Base)()
        handler.window_manager = WindowManager()
        handler.controller = SimpleNamespace(message_sender=MessageSender())
        handler.ui_helper = UIHelper()
        handler.logger = SimpleNamespace(info=lambda *args: None, error=lambda *args: None,
                                         warning=lambda *args: None)
        action = SimpleNamespace(
            content="#接龙\n八排内战\n队长 玩家#1234\n\n1.玩家#1234",
            target="测试群",
            is_chatroom=True,
            at_user_name=None,
        )
        xfce = SimpleNamespace(_xdotool=lambda *args: events.append(("xdotool", *args)))
        with patch(
            "wechat_group_stats.linux_bot._native_relay_modules",
            return_value=(mouse, set_clipboard),
        ), patch(
            "wechat_group_stats.linux_bot._native_clipboard_text", side_effect=lambda: clipboard,
        ), patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce), patch(
            "wechat_group_stats.linux_bot.time.sleep"
        ):
            self.assertTrue(handler.execute(action))
            self.assertTrue(handler.execute(action))

        self.assertNotIn("plain", [event[0] for event in events])
        self.assertIn(("clipboard", "#接龙\n八排内战\n队长 玩家#1234"), events)
        self.assertIn(("clipboard", "玩家#1234"), events)
        self.assertEqual(fields[(520, int(1820 * 0.385))], "#接龙\n八排内战\n队长 玩家#1234")
        self.assertEqual(fields[(520, int(1820 * 0.471))], "玩家#1234")
        self.assertEqual([event for event in events if event[0] == "find"], [
            ("find", "编辑接龙表格"),
            ("find", "发起接龙"),
            ("find", "发起接龙"),
            ("find", "编辑接龙表格"),
            ("find", "发起接龙"),
            ("find", "发起接龙"),
        ])
        # Both post-submit checks and cached-button validation use a small,
        # complete glyph crop. An absent button must not cause a second click.
        self.assertEqual(regions[2], (355, 1198, 160, 64))
        self.assertEqual(regions[4:], [regions[2], regions[2]])
        # Proven controls are clicked directly instead of through upstream's
        # slow human-like pointer movement.
        submit_click = ("xdotool", "mousemove", "--sync", "435", "1230", "click", "1")
        suggestion_click = ("xdotool", "mousemove", "--sync", "450", "1740", "click", "1")
        self.assertEqual(events.count(submit_click), 2)
        self.assertEqual(events.count(suggestion_click), 2)
        self.assertNotIn("click", [event[0] for event in events])

    def test_relay_first_entry_readback_retries_title_paste_and_rejects_unverified_rows(self):
        captain = "顾相夷#5722"
        description = f"#接龙\n八排内战\n队长 {captain}"
        for name, pasted, copy_works, expected in (
            ("stale title on first paste", [description, captain], True, True),
            ("title remains in first entry", [description, description], True, False),
            ("copy does not update clipboard", [captain, captain], False, False),
        ):
            with self.subTest(name=name):
                clipboard = description
                field = ""
                pending_clipboard = None
                remaining_pastes = list(pasted)
                handler = native_send_text_handler_class(type("Base", (), {}))()
                handler.logger = logging.getLogger("test.relay")

                def set_clipboard(value):
                    nonlocal pending_clipboard
                    pending_clipboard = value
                    return True

                def read_clipboard():
                    nonlocal clipboard, pending_clipboard
                    # Simulate xclip returning before the new owner is ready.
                    previous = clipboard
                    if pending_clipboard is not None:
                        clipboard, pending_clipboard = pending_clipboard, None
                    return previous

                def hotkey(*keys):
                    nonlocal clipboard, field
                    if keys == ("ctrl", "v"):
                        self.assertEqual(clipboard, captain)
                        field = remaining_pastes.pop(0)
                    elif keys == ("ctrl", "c") and copy_works:
                        clipboard = field

                def press(key):
                    nonlocal field
                    if key == "delete":
                        field = ""

                mouse = SimpleNamespace(click=lambda *_args: None, hotkey=hotkey, press=press)
                with patch(
                    "wechat_group_stats.linux_bot._native_relay_modules",
                    return_value=(mouse, set_clipboard),
                ), patch(
                    "wechat_group_stats.linux_bot._native_clipboard_text", side_effect=read_clipboard,
                ), patch("wechat_group_stats.linux_bot.time.sleep"):
                    self.assertEqual(handler._fill_field(803, 902, captain), expected)
                self.assertEqual(remaining_pastes, [])
                if expected:
                    self.assertEqual(field, captain)

    def test_native_relay_cancels_before_submit_when_first_entry_cannot_be_verified(self):
        handler = native_send_text_handler_class(type("Base", (), {}))()
        handler.window_manager = SimpleNamespace(
            switch_session=lambda _target: True,
            size_config=SimpleNamespace(width=1920, height=1916),
        )
        handler.logger = logging.getLogger("test.relay")
        action = SimpleNamespace(target="测试群", is_chatroom=True, at_user_name=None)
        with patch.object(handler, "_focus_and_clear_composer", return_value=True), patch.object(
            handler, "_type_relay_marker", return_value=True,
        ), patch.object(handler, "_wait_for_relay_suggestion", return_value=[1, 2, 3, 4]), patch.object(
            handler, "_click_bbox",
        ), patch.object(handler, "_wait_for_relay_editor"), patch.object(
            handler, "_fill_field", side_effect=[True, False],
        ), patch.object(handler, "_find_relay_submit_bbox") as submit, patch.object(
            handler, "_cancel_relay_editor",
        ) as cancel:
            self.assertFalse(handler._execute_native_relay(
                action, "#接龙\n八排内战\n队长 顾相夷#5722", "顾相夷#5722",
            ))
        submit.assert_not_called()
        cancel.assert_called_once()

    def test_relay_submit_cache_is_verified_and_relocated_before_clicking(self):
        handler = native_send_text_handler_class(type("Base", (), {}))()
        handler.window_manager = SimpleNamespace(
            size_config=SimpleNamespace(width=1008, height=1820),
            MSG_TOP_X=301,
        )
        handler.logger = SimpleNamespace(info=lambda *args: None,
                                         error=lambda *args: None,
                                         warning=lambda *args: None)
        stale = [380, 1210, 490, 1250]
        fresh = [450, 1310, 560, 1350]
        handler._remember_relay_bbox("submit", stale)
        regions = []
        results = iter(([], [{"pixel_bbox": fresh}]))

        def find_text(_text, region, *, fuzzy):
            regions.append(region)
            return next(results)

        handler._find_text = find_text
        self.assertEqual(handler._find_relay_submit_bbox(), fresh)
        self.assertEqual(regions, [
            handler._relay_submit_region(stale), handler._relay_editor_region()
        ])
        self.assertEqual(handler._cached_relay_bbox("submit"), fresh)

        # Ambiguous matches in both crops never authorize a submit coordinate.
        buttons = [{"pixel_bbox": stale}, {"pixel_bbox": fresh}]
        handler._find_text = lambda *_args, **_kwargs: buttons
        self.assertIsNone(handler._find_relay_submit_bbox())

    def test_relay_submit_crop_stays_on_screen_and_invalid_bbox_uses_full_editor(self):
        handler = native_send_text_handler_class(type("Base", (), {}))()
        handler.window_manager = SimpleNamespace(
            size_config=SimpleNamespace(width=1008, height=1820),
            MSG_TOP_X=301,
        )
        self.assertEqual(handler._relay_submit_region([0, 0, 60, 20]), (0, 0, 160, 64))
        self.assertEqual(handler._relay_submit_region([950, 1800, 1008, 1820]),
                         (848, 1756, 160, 64))
        self.assertEqual(handler._relay_submit_region([1200, 1200, 1300, 1250]),
                         handler._relay_editor_region())

    def test_relay_submit_pixel_proof_is_opt_in_and_ocr_confirmed(self):
        green = _FakeImage(28, 15, [(7, 193, 96)] * (28 * 15))
        enabled = green.with_rectangle(13, 1, 18, 13, (255, 255, 255))
        changed = enabled.with_rectangle(20, 1, 23, 13, (255, 255, 255))
        disabled = _FakeImage(28, 15, [(180, 200, 185)] * (28 * 15)).with_rectangle(
            13, 1, 18, 13, (255, 255, 255)
        )
        bbox = [861, 1270, 923, 1291]
        for gate, initial, current, expected_ocr in (
            ("1", enabled, enabled, 1),
            ("1", enabled, changed, 2),
            ("1", enabled, disabled, 2),
            ("1", green, green, 2),
            ("0", enabled, enabled, 2),
        ):
            with self.subTest(gate=gate, expected_ocr=expected_ocr, current=current):
                handler = native_send_text_handler_class(type("Base", (), {}))()
                handler.window_manager = SimpleNamespace(
                    size_config=SimpleNamespace(width=1920, height=1916),
                    MSG_TOP_X=301,
                )
                handler.logger = SimpleNamespace(info=lambda *args: None,
                                                 warning=lambda *args: None)
                image = [initial]
                captures = []
                ocr = []

                def screenshot(**kwargs):
                    captures.append(kwargs['region'])
                    return image[0]

                def find_text(*args, **kwargs):
                    ocr.append(args)
                    return [{"pixel_bbox": bbox}]

                handler.image_processor = SimpleNamespace(take_screenshot=screenshot)
                handler._find_text = find_text
                with patch.dict('os.environ', {"WECHAT_RELAY_SUBMIT_PIXEL_CONFIRMED": gate}), \
                        tempfile.TemporaryDirectory() as directory, \
                        patch("wechat_group_stats.linux_bot._ROOM_ROUTE_REFERENCE_DIR",
                              Path(directory)):
                    self.assertEqual(handler._find_relay_submit_bbox(), bbox)
                    image[0] = current
                    self.assertEqual(handler._find_relay_submit_bbox(), bbox)
                self.assertEqual(len(ocr), expected_ocr)
                self.assertTrue(all(region == [863, 1271, 28, 15] for region in captures))
                if gate == "0":
                    self.assertEqual(captures, [])

    def test_relay_submit_pixel_proof_rejects_changed_layout_or_button_position(self):
        handler = native_send_text_handler_class(type("Base", (), {}))()
        handler.window_manager = SimpleNamespace(
            size_config=SimpleNamespace(width=1920, height=1916), MSG_TOP_X=301,
        )
        with patch.dict('os.environ', {"WECHAT_RELAY_SUBMIT_PIXEL_CONFIRMED": "1"}):
            self.assertIsNone(handler._relay_submit_pixel_region([880, 1270, 942, 1291]))
            handler.window_manager.size_config.width = 1008
            self.assertIsNone(handler._relay_submit_pixel_region([861, 1270, 923, 1291]))

    def test_non_relay_text_keeps_upstream_handler(self):
        class Base:
            def execute(self, action):
                return action.content == "普通回复"

        handler = native_send_text_handler_class(Base)()
        self.assertTrue(handler.execute(SimpleNamespace(content="普通回复")))


class NativeRoomSearchTests(unittest.TestCase):
    def test_normal_action_preflight_does_not_run_recovery_cleanup(self):
        closed = []

        class Window:
            def __init__(self, title, window_id):
                self.title = title
                self.id = window_id

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
                debug=lambda *args: None,
            )

            def __init__(self):
                self.action_delay = 0

            def _all_managed_windows(self):
                return [
                    Window("微信", "11"),
                    Window("选择文件", "22"),
                    Window("登录确认", "33"),
                    Window("微信", "44"),
                ]

            def _window_geometry(self, window_id):
                return {
                    "11": {"width": 1008, "height": 1820},
                    "44": {"width": 922, "height": 892},
                }.get(window_id)

            def ensure_action_ready(self, action=None):
                return True

        manager = native_window_manager_class(Upstream)()
        xfce = SimpleNamespace(
            _run=lambda *args: (
                closed.append(args)
                or SimpleNamespace(returncode=0, stderr="")
            ),
        )
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(manager.ensure_action_ready(SimpleNamespace(target="萌友0群")))

        self.assertEqual(closed, [])

    def test_reuses_recent_successful_same_room_without_second_preflight(self):
        calls = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.window_id = "77"
                self.window_aligned = True
                self.actual_window_geometry = {}
                self.last_window_state = "ready"
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **kwargs: _FakeImage(48, 15).with_rectangle(
                        2, 2, 10, 12, (0, 0, 0)
                    ),
                )

            def _window_geometry(self, window_id):
                calls.append(("geometry", window_id))
                return {"x": 0, "y": 0, "width": 1008, "height": 1820}

            def _geometry_matches_target(self, geom):
                return geom["width"] == 1008 and geom["height"] == 1820

            def ensure_action_ready(self, action=None):
                calls.append(("slow-ready", getattr(action, "target", "")))
                return True

            def switch_session(self, target):
                calls.append(("slow-switch", target))
                return True

        def run(*args):
            calls.append(("run", *args))
            if args == ("xdotool", "getactivewindow"):
                return SimpleNamespace(returncode=0, stdout="77\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        xfce = SimpleNamespace(
            _run=run,
            _xdotool=lambda *args: calls.append(("xdotool", *args)),
        )
        manager = native_window_manager_class(Upstream)()
        manager.mark_session_action_success("测试群")
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce):
            self.assertTrue(manager.ensure_action_ready(SimpleNamespace(target="测试群")))
            self.assertTrue(manager.switch_session("测试群"))

        self.assertNotIn(("slow-ready", "测试群"), calls)
        self.assertNotIn(("slow-switch", "测试群"), calls)
        self.assertIn(("geometry", "77"), calls)
        self.assertNotIn(("xdotool", "key", "Escape"), calls)

    def test_preflight_moves_small_window_drift_before_reusing_absolute_coordinates(self):
        calls = []
        geometries = iter((
            {"x": 5, "y": 3, "width": 1008, "height": 1820},
            {"x": 0, "y": 0, "width": 1008, "height": 1820},
            {"x": 0, "y": 0, "width": 1008, "height": 1820},
        ))

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.window_id = "77"
                self.action_delay = 0
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **kwargs: _FakeImage(48, 15).with_rectangle(
                        2, 2, 10, 12, (0, 0, 0)
                    ),
                )

            def _window_geometry(self, _window_id):
                return next(geometries)

            def _geometry_matches_target(self, geom):
                return geom["width"] == 1008 and geom["height"] == 1820

            def ensure_action_ready(self, _action=None):
                calls.append(("slow-ready",))
                return True

        def run(*args):
            calls.append(("run", *args))
            if args[1:] == ("getactivewindow",):
                return SimpleNamespace(returncode=0, stdout="77\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        manager = native_window_manager_class(Upstream)()
        manager.mark_session_action_success("测试群")
        with patch(
            "wechat_group_stats.linux_bot._native_xfce_module",
            return_value=SimpleNamespace(_run=run),
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(manager.ensure_action_ready(SimpleNamespace(target="测试群")))

        self.assertIn(("run", "xdotool", "windowmove", "--sync", "77", "0", "0"), calls)
        self.assertIn(("run", "xdotool", "getactivewindow"), calls)
        self.assertNotIn(("slow-ready",), calls)

    def test_preflight_fails_closed_when_window_drift_cannot_be_fixed(self):
        calls = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.window_id = "77"
                self.action_delay = 0

            def _window_geometry(self, _window_id):
                return {"x": 5, "y": 3, "width": 1008, "height": 1820}

            def ensure_action_ready(self, _action=None):
                calls.append(("slow-ready",))
                return True

        def run(*args):
            calls.append(("run", *args))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        manager = native_window_manager_class(Upstream)()
        with patch(
            "wechat_group_stats.linux_bot._native_xfce_module",
            return_value=SimpleNamespace(_run=run),
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertFalse(manager.ensure_action_ready(SimpleNamespace(target="测试群")))

        self.assertNotIn(("slow-ready",), calls)
        self.assertNotIn(("run", "xdotool", "getactivewindow"), calls)

    def test_preflight_fails_closed_when_activation_lands_on_another_window(self):
        calls = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.window_id = "77"
                self.action_delay = 0

            def _window_geometry(self, _window_id):
                return {"x": 0, "y": 0, "width": 1008, "height": 1820}

            def ensure_action_ready(self, _action=None):
                calls.append(("slow-ready",))
                return True

        def run(*args):
            calls.append(("run", *args))
            if args[1:] == ("getactivewindow",):
                return SimpleNamespace(returncode=0, stdout="88\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        manager = native_window_manager_class(Upstream)()
        with patch(
            "wechat_group_stats.linux_bot._native_xfce_module",
            return_value=SimpleNamespace(_run=run),
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertFalse(manager.ensure_action_ready(SimpleNamespace(target="测试群")))

        self.assertIn(("slow-ready",), calls)
        self.assertIn(("run", "xdotool", "getactivewindow"), calls)

    def _cached_room_manager(self):
        class Upstream:
            logger = logging.getLogger("test.route")
            window_id = "77"

        manager = native_window_manager_class(Upstream)()
        manager.selected = "萌友2群"
        manager._current_session_title_image = lambda _target: (
            _FakeImage(48, 15).with_rectangle(2, 2, 10, 12, (0, 0, 0))
            if manager.selected == "萌友2群" else
            _FakeImage(48, 15).with_rectangle(25, 4, 45, 7, (0, 0, 0))
        )
        manager.mark_session_action_success("萌友2群")
        return manager

    def test_failed_or_interrupted_switch_cannot_reuse_previous_room(self):
        for exception in (False, True):
            with self.subTest(exception=exception):
                manager = self._cached_room_manager()

                def failed_switch(_target):
                    self.assertEqual(manager._recent_verified_target, "")
                    self.assertIsNone(manager.last_switch_session)
                    manager.selected = "萌友4群"
                    if exception:
                        raise RuntimeError("search interrupted")
                    return False

                manager._switch_recent_session = failed_switch
                if exception:
                    with self.assertRaisesRegex(RuntimeError, "interrupted"):
                        manager.switch_session("萌友3群")
                else:
                    self.assertFalse(manager.switch_session("萌友3群"))
                self.assertEqual(manager._recent_verified_target, "")
                self.assertEqual(manager.current_session_name, "")
                searched = []

                def verified_switch(target):
                    searched.append(target)
                    manager.selected = target
                    return True

                manager._switch_recent_session = verified_switch
                self.assertTrue(manager.switch_session("萌友2群"))
                self.assertEqual(searched, ["萌友2群"])
                self.assertEqual(manager.selected, "萌友2群")

    def test_same_window_changed_room_requires_fresh_route(self):
        manager = self._cached_room_manager()
        manager.selected = "萌友4群"
        searched = []
        manager._switch_recent_session = lambda target: searched.append(target) or False
        with patch("wechat_group_stats.linux_bot.time.sleep") as sleep:
            self.assertFalse(manager.switch_session("萌友2群"))
        self.assertEqual(searched, ["萌友2群"])
        sleep.assert_not_called()

    def test_recent_title_pixels_avoid_ocr_and_stale_pixels_can_recalibrate(self):
        manager = self._cached_room_manager()
        reference = manager._recent_verified_title
        manager._load_room_route_reference = lambda *_args: reference
        manager._current_session_title_labels = lambda: self.fail("unexpected title OCR")
        self.assertTrue(manager._recent_session_title_proof("萌友2群")[0])
        manager.selected = "萌友4群"
        self.assertFalse(manager._recent_session_title_proof(
            "萌友2群", pixels_only=True
        )[0])
        manager._current_session_title_labels = lambda: ["萌友2群（493）"]
        learned = []
        manager._remember_room_route_reference = lambda *args: learned.append(args)
        self.assertTrue(manager._recent_session_title_proof("萌友2群")[0])
        self.assertEqual(learned[0][:2], ("萌友2群", "title"))

    def test_recent_linear_fallback_uses_pixels_then_recovers_stale_reference(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                manager = self._cached_room_manager()
                manager.logger = logging.getLogger("test.route")
                manager.SIDE_BAR_WIDTH = 60
                manager.SESSION_LIST_WIDTH = 210
                manager.TITLE_BAR_HEIGHT = 75
                manager.size_config = SimpleNamespace(height=900)
                manager._switch_sidebar_search = lambda _target: False
                manager._switch_visible_session_by_ocr = lambda *_a, **_kw: None
                manager._clear_session_search = lambda: None
                reference = manager._recent_verified_title
                manager._load_room_route_reference = lambda *_a: reference
                if stale:
                    manager._current_session_title_image = lambda _target: _FakeImage(48, 15)
                ocr_calls = []
                manager._current_session_title_labels = lambda: (
                    ocr_calls.append(manager.selected) or [manager.selected]
                )
                manager._remember_room_route_reference = lambda *_a: None
                clicks = []

                def xdotool(*args):
                    if args[0] == "mousemove":
                        manager.selected = "萌友2群" if args[-1] == "259" else "萌友4群"
                    elif args[0] == "click":
                        clicks.append(manager.selected)

                with patch("wechat_group_stats.linux_bot._native_xfce_module",
                           return_value=SimpleNamespace(_xdotool=xdotool)), \
                        patch("wechat_group_stats.linux_bot.time.sleep"):
                    self.assertTrue(manager._switch_recent_session("萌友2群"))
                self.assertEqual(manager.current_session_name, "萌友2群")
                if stale:
                    self.assertEqual(ocr_calls, ["萌友4群", "萌友4群", "萌友2群"])
                else:
                    self.assertEqual(ocr_calls, [])
                    self.assertEqual(len(clicks), 4)

    def test_blank_title_is_never_reused_or_persisted(self):
        import struct
        import zlib

        manager = self._cached_room_manager()
        manager._current_session_title_image = lambda _target: _FakeImage(48, 15)
        manager.mark_session_action_success("萌友2群")
        self.assertFalse(manager._can_reuse_verified_session("萌友2群"))
        with tempfile.TemporaryDirectory() as directory, patch(
            "wechat_group_stats.linux_bot._ROOM_ROUTE_REFERENCE_DIR", Path(directory)
        ):
            manager._remember_room_route_reference("萌友2群", "title", _FakeImage(48, 15))
            self.assertEqual(list(Path(directory).iterdir()), [])
            path = manager._room_route_reference_path("萌友2群", "title")
            for magic, pixels in ((b"WRP3", b"\xff" * (48 * 15 * 3)),
                                  (b"WRP1", _image_rgb_snapshot(
                                      _FakeImage(48, 15).with_rectangle(2, 2, 10, 12)
                                  )[2])):
                with self.subTest(magic=magic):
                    path.write_bytes(magic + struct.pack(">II", 48, 15) + zlib.compress(pixels))
                    manager._room_route_references.clear()
                    self.assertIsNone(manager._load_room_route_reference("萌友2群", "title"))
                    self.assertIsNone(manager._room_route_references[
                        manager._room_route_reference_key("萌友2群", "title")
                    ])

    def test_failed_text_handler_invalidates_route_cache(self):
        for exception in (False, True):
            with self.subTest(exception=exception):
                manager = self._cached_room_manager()

                class Upstream:
                    def execute(self, _action):
                        if exception:
                            raise RuntimeError("send interrupted")
                        return False

                handler = native_send_text_handler_class(Upstream)()
                handler.window_manager = manager
                if exception:
                    with self.assertRaisesRegex(RuntimeError, "interrupted"):
                        handler.execute(SimpleNamespace(content="普通回复", target="萌友2群"))
                else:
                    self.assertFalse(handler.execute(SimpleNamespace(
                        content="普通回复", target="萌友2群"
                    )))
                self.assertEqual(manager._recent_verified_target, "")
                self.assertIsNone(manager.last_switch_session)

    def test_unverified_delivery_marker_triggers_one_cleanup(self):
        calls = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
                debug=lambda *args: None,
            )

            def __init__(self):
                self.window_id = "77"
                self.action_delay = 0

            def _all_managed_windows(self):
                return []

            def _window_geometry(self, _window_id):
                return {"x": 0, "y": 0, "width": 1008, "height": 1820}

            def _geometry_matches_target(self, _geom):
                return True

            def ensure_action_ready(self, action=None):
                calls.append(("slow-ready", getattr(action, "target", "")))
                return True

        def run(*args):
            calls.append(("run", *args))
            if args == ("xdotool", "getactivewindow"):
                return SimpleNamespace(returncode=0, stdout="77\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        xfce = SimpleNamespace(
            _run=run,
            _xdotool=lambda *args: calls.append(("xdotool", *args)),
        )
        manager = native_window_manager_class(Upstream)()
        manager.mark_session_action_success("测试群")
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "recover"
            marker.write_text("1", encoding="ascii")
            with patch(
                "wechat_group_stats.linux_bot._RPA_RECOVERY_REQUEST", marker
            ), patch(
                "wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce
            ), patch("wechat_group_stats.linux_bot.time.sleep"):
                self.assertTrue(manager.ensure_action_ready(SimpleNamespace(target="测试群")))

            self.assertFalse(marker.exists())
            self.assertIn(("xdotool", "key", "Escape"), calls)
            self.assertEqual(manager._recent_verified_target, "")

    def test_uses_stable_group_name_before_mutable_suffix(self):
        self.assertEqual(
            native_session_search_target("炉石萌友小酒馆2群| @联系吹雪"),
            "萌友2群",
        )
        self.assertEqual(
            native_session_search_target("炉石萌友小酒馆4群｜@萌友小鹿机器人"),
            "萌友4群",
        )
        self.assertEqual(
            native_session_search_target("萌友小酒馆0群-内幕群丨关注值班表"),
            "萌友0群",
        )
        self.assertEqual(
            native_session_search_target("炉石萌友小酒馆|小鹿机器人牛逼！"),
            "小鹿机器人牛逼！",
        )
        self.assertTrue(native_session_uses_ui_remark("炉石萌友小酒馆6群|京津冀分群"))
        self.assertFalse(native_session_uses_ui_remark("萌友小酒馆官方"))

    def test_does_not_rewrite_non_group_contacts(self):
        self.assertEqual(native_session_search_target("普通联系人|备注"), "普通联系人|备注")
        self.assertEqual(native_session_search_target("萌友小酒馆官方"), "萌友小酒馆官方")

    def test_ui_only_room_remark_uses_recent_session_path(self):
        from wechat_group_stats.linux_bot import _uses_recent_session_fallback

        self.assertTrue(_uses_recent_session_fallback("萌友0群"))
        self.assertTrue(_uses_recent_session_fallback("萌友6群"))

    def test_original_tavern_title_matches_by_current_unique_suffix(self):
        self.assertTrue(native_session_title_matches(
            "炉石萌友小酒馆|小鹿机器人牛逼！",
            ["炉石萌友小酒馆", "小鹿机器人牛逼！(318)"],
        ))
        self.assertFalse(native_session_title_matches(
            "炉石萌友小酒馆|小鹿机器人牛逼！",
            ["萌友小酒馆官方"],
        ))

    def test_window_manager_switches_with_stable_name(self):
        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
                debug=lambda *args: None,
            )

            def __init__(self):
                self.action_delay = 0
                self.switch_contact_delay = 0
                self.MSG_TOP_X = 300
                self.MSG_WIDTH = 700
                self.TITLE_BAR_HEIGHT = 70
                self.SIDE_BAR_WIDTH = 60
                self.SESSION_LIST_WIDTH = 240
                self.size_config = SimpleNamespace(height=900)
                self.last_switch_session = None
                self.last_switch_session_time = None
                self.current_session_name = ""
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **kwargs: object(),
                )
                self.ocr_processor = SimpleNamespace(
                    process_image=lambda **kwargs: [{"label": "炉石萌友小酒馆2群|新值班人"}],
                )

            def switch_session(self, target):
                self.switched_to = target
                return True

        xfce = SimpleNamespace(_xdotool=lambda *args: None)
        manager = native_window_manager_class(Upstream)()
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(manager.switch_session("炉石萌友小酒馆2群| @旧值班人"))
        self.assertEqual(manager.current_session_name, "炉石萌友小酒馆2群| @旧值班人")
        self.assertFalse(hasattr(manager, "switched_to"))

    def test_exact_ui_remark_calibrates_then_uses_two_pixel_proofs(self):
        calls = []
        ocr_calls = []
        search = _FakeImage(52, 15).with_rectangle(3, 2, 49, 13)
        title = _FakeImage(48, 15).with_rectangle(2, 2, 45, 13)
        screenshots = [
            search,
            title,
            _FakeImage(730, 96),
            search,
            title,
        ]

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
                debug=lambda *args: None,
            )

            def __init__(self):
                self.action_delay = 0
                self.switch_contact_delay = 0
                self.SIDE_BAR_WIDTH = 60
                self.SESSION_LIST_WIDTH = 210
                self.TITLE_BAR_HEIGHT = 52
                self.MSG_TOP_X = 270
                self.MSG_WIDTH = 730
                self.size_config = SimpleNamespace(height=900)
                self.last_switch_session = None
                self.last_switch_session_time = None
                self.current_session_name = ""
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **kwargs: screenshots.pop(0),
                )
                self.ocr_processor = SimpleNamespace(
                    process_image=lambda **kwargs: (
                        ocr_calls.append(kwargs) or [{"label": "萌友2群（493）"}]
                    ),
                )

        manager = native_window_manager_class(Upstream)()
        xfce = SimpleNamespace(_xdotool=lambda *args: calls.append(args))
        mouse = SimpleNamespace()
        with tempfile.TemporaryDirectory() as directory, \
                patch("wechat_group_stats.linux_bot._ROOM_ROUTE_REFERENCE_DIR",
                      Path(directory)), \
                patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce), \
                patch("wechat_group_stats.linux_bot._native_relay_modules",
                      return_value=(mouse, lambda value: value == "萌友2群")), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            # First route pays for exact OCR and records both references.
            self.assertTrue(manager._switch_sidebar_search("萌友2群"))
            self.assertEqual(len(ocr_calls), 1)
            self.assertEqual(len(list(Path(directory).glob("*.rgbz"))), 2)
            # The next route is proven by the search-row and title references;
            # it must not invoke OCR again.
            self.assertTrue(manager._switch_sidebar_search("萌友2群"))
            self.assertEqual(len(ocr_calls), 1)

        self.assertFalse(any("ctrl+f" in call for call in calls))
        self.assertFalse(any("Escape" in call for call in calls))
        self.assertTrue(any("ctrl+v" in call for call in calls))
        self.assertTrue(any(call[:4] == ("mousemove", "--sync", "135", "55") for call in calls))
        self.assertTrue(any(call[:4] == ("mousemove", "--sync", "153", "135") for call in calls))
        self.assertEqual(manager.current_session_name, "萌友2群")

    def test_fullscreen_target_uses_display_and_route_probes_follow_measured_layout(self):
        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.rpa_config = {"window": {"fullscreen": True}}
                self.size_config = SimpleNamespace(width=1008, height=1820)
                self.target_window_size = (1008, 1820)

            def _display_size(self):
                return (1920, 1916)

            def _target_window_size(self):
                raise AssertionError("fullscreen override should not delegate")

        manager = native_window_manager_class(Upstream)()
        manager.SIDE_BAR_WIDTH = 92
        manager.MSG_TOP_X = 420

        self.assertEqual(manager._target_window_size(), (1920, 1916))
        self.assertEqual(manager.size_config.width, 1920)
        self.assertEqual(manager.size_config.height, 1916)
        self.assertEqual(manager._room_route_search_region(), [128, 128, 64, 18])
        self.assertEqual(manager._room_route_result_click(), (185, 135))
        self.assertEqual(manager._room_route_title_region(), [436, 38, 64, 18])
        old_path = manager._room_route_reference_path("萌友2群", "title")
        manager.MSG_TOP_X = 301
        manager.SIDE_BAR_WIDTH = 61
        self.assertEqual(manager._room_route_title_region(), [317, 38, 64, 18])
        self.assertEqual(manager._room_route_search_region(), [128, 128, 64, 18])
        self.assertNotEqual(old_path, manager._room_route_reference_path("萌友2群", "title"))

    def test_fullscreen_resize_requests_ewmh_fullscreen_and_verifies_geometry(self):
        calls = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.rpa_config = {"window": {"fullscreen": True}}
                self.action_delay = 0

            def _window_geometry(self, _window_id):
                return {"x": 0, "y": 0, "width": 1920, "height": 1916}

        def run(*args):
            calls.append(args)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        manager = native_window_manager_class(Upstream)()
        with patch(
            "wechat_group_stats.linux_bot._native_xfce_module",
            return_value=SimpleNamespace(_run=run),
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            geometry = manager._resize_wechat_window("77", 1920, 1916)

        self.assertEqual(geometry, {"x": 0, "y": 0, "width": 1920, "height": 1916})
        self.assertIn(
            ("wmctrl", "-ir", "77", "-b", "add,fullscreen"),
            calls,
        )
        self.assertNotIn(("xdotool", "windowsize", "--sync", "77", "1920", "1916"), calls)

    def test_stale_room_route_reference_never_clicks_the_wrong_first_result(self):
        calls = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
                debug=lambda *args: None,
            )

            def __init__(self):
                self.action_delay = 0
                self.switch_contact_delay = 0
                self.SIDE_BAR_WIDTH = 60
                self.SESSION_LIST_WIDTH = 210
                self.TITLE_BAR_HEIGHT = 75
                self.MSG_TOP_X = 270
                self.MSG_WIDTH = 730
                self.size_config = SimpleNamespace(height=900)

        manager = native_window_manager_class(Upstream)()
        manager._load_room_route_reference = lambda *_args: (1, 1, b"\0\0\0")
        manager._wait_for_room_route_reference = (
            lambda *_args, **_kwargs: (False, _FakeImage(1, 1), 1.0)
        )
        manager._clear_session_search = lambda: calls.append(("clear",))
        xfce = SimpleNamespace(_xdotool=lambda *args: calls.append(args))
        with patch(
            "wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce
        ), patch(
            "wechat_group_stats.linux_bot._native_relay_modules",
            return_value=(SimpleNamespace(), lambda _value: True),
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertFalse(manager._switch_sidebar_search("萌友0群"))

        self.assertIn(("clear",), calls)
        self.assertFalse(any(call[:4] == ("mousemove", "--sync", "153", "135") for call in calls))

    def test_exact_recent_row_retries_once_after_transient_cleanup(self):
        calls = []
        title_labels = iter((["萌友4群"], ["萌友2群（493）"]))
        detections = iter((
            [{"label": "萌友2群（493）", "pixel_bbox": [20, 45, 150, 65]}],
            [{"label": "萌友2群（493）", "pixel_bbox": [20, 110, 150, 130]}],
        ))

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.last_switch_session = None
                self.last_switch_session_time = None
                self.current_session_name = ""
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **_kwargs: object(),
                )
                self.ocr_processor = SimpleNamespace(
                    process_image=lambda **_kwargs: next(detections),
                )

        manager = native_window_manager_class(Upstream)()
        manager._current_session_title_labels = lambda: next(title_labels)
        manager._dismiss_in_window_transient = (
            lambda: calls.append(("cleanup",)) or True
        )
        xfce = SimpleNamespace(_xdotool=lambda *args: calls.append(args))
        with patch(
            "wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce
        ), patch("wechat_group_stats.linux_bot.time.sleep"):
            result = manager._switch_visible_session_by_ocr(
                "萌友2群",
                sidebar=60,
                sessions=210,
                title_height=75,
                height=900,
                row_height=72,
                first_y=100,
                visible_rows=8,
                delay=0.6,
            )

        self.assertTrue(result)
        self.assertEqual(calls.count(("click", "1")), 2)
        self.assertIn(("cleanup",), calls)
        # The room moved while a transient was dismissed. Click the fresh OCR
        # bbox (not a fixed-row estimate and not the old point).
        self.assertIn(("mousemove", "--sync", "145", "130"), calls)
        self.assertIn(("mousemove", "--sync", "145", "195"), calls)

    def test_recent_ocr_stops_after_one_failed_recovery(self):
        calls = []
        manager = native_window_manager_class(type("Upstream", (), {}))()
        manager.logger = SimpleNamespace(info=lambda *a: None, warning=lambda *a: None)
        manager.image_processor = SimpleNamespace(take_screenshot=lambda **k: object())
        manager.ocr_processor = SimpleNamespace(process_image=lambda **k: [{
            "label": "萌友0群", "pixel_bbox": [20, 240, 100, 260],
        }])
        manager._current_session_title_labels = lambda: ["萌友3群"]
        manager._dismiss_in_window_transient = lambda: calls.append(("cleanup",)) or True
        with patch("wechat_group_stats.linux_bot._native_xfce_module",
                   return_value=SimpleNamespace(_xdotool=lambda *a: calls.append(a))), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            result = manager._switch_visible_session_by_ocr(
                "萌友0群", sidebar=61, sessions=240, title_height=52,
                height=1820, row_height=72, first_y=77, visible_rows=10, delay=0.6,
            )
        self.assertFalse(result)
        self.assertEqual(calls.count(("cleanup",)), 1)
        self.assertEqual(calls.count(("click", "1")), 2)
        self.assertIn(("mousemove", "--sync", "121", "302"), calls)

    def test_sidebar_merged_preview_only_locates_candidate_until_header_is_verified(self):
        for selected in ("萌友6群（400）", "萌友4群（300）"):
            with self.subTest(selected=selected):
                calls = []
                manager = native_window_manager_class(type("Upstream", (), {}))()
                manager.logger = logging.getLogger("test.route")
                manager.image_processor = SimpleNamespace(take_screenshot=lambda **k: object())
                manager.ocr_processor = SimpleNamespace(process_image=lambda **k: [{
                    "label": "萌友6群 嘿！别只顾着聊天，小鹿的..",
                    "pixel_bbox": [46, 629, 215, 665],
                }])
                manager._current_session_title_labels = lambda: [selected]
                manager._dismiss_in_window_transient = lambda: False
                with patch("wechat_group_stats.linux_bot._native_xfce_module",
                           return_value=SimpleNamespace(_xdotool=lambda *a: calls.append(a))), \
                        patch("wechat_group_stats.linux_bot.time.sleep"):
                    result = manager._switch_visible_session_by_ocr(
                        "萌友6群", sidebar=73, sessions=228, title_height=52,
                        height=1916, row_height=65, first_y=106, visible_rows=10, delay=0.6,
                    )
                self.assertEqual(result, selected.startswith("萌友6群"))
                self.assertIn(("mousemove", "--sync", "203", "699"), calls)

    def test_original_tavern_scans_recent_sessions_before_unreliable_search(self):
        clicks = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.action_delay = 0
                self.switch_contact_delay = 0
                self.SIDE_BAR_WIDTH = 60
                self.SESSION_LIST_WIDTH = 210
                self.TITLE_BAR_HEIGHT = 75
                self.MSG_TOP_X = 270
                self.MSG_WIDTH = 730
                self.size_config = SimpleNamespace(height=900)
                self.last_switch_session = None
                self.last_switch_session_time = None
                self.current_session_name = ""
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **kwargs: object(),
                )
                self.ocr_processor = SimpleNamespace(
                    process_image=lambda **kwargs: [{
                        "label": (
                            "炉石萌友小酒馆|鹿神牛逼！"
                            if clicks
                            else "炉石萌友小酒馆2群|今日值班"
                        )
                    }],
                )

            def switch_session(self, target):
                raise AssertionError("global search should not run after a recent-row match")

        def xdotool(*args):
            if args and args[0] == "click":
                clicks.append(args)

        manager = native_window_manager_class(Upstream)()
        xfce = SimpleNamespace(_xdotool=xdotool)
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(manager.switch_session("炉石萌友小酒馆|鹿神牛逼！"))

        self.assertEqual(len(clicks), 1)
        self.assertEqual(manager.current_session_name, "炉石萌友小酒馆|鹿神牛逼！")

    def test_numbered_tavern_uses_unique_ui_remark_before_sidebar_scan(self):
        clicks = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.action_delay = 0
                self.switch_contact_delay = 0
                self.SIDE_BAR_WIDTH = 60
                self.SESSION_LIST_WIDTH = 210
                self.TITLE_BAR_HEIGHT = 75
                self.MSG_TOP_X = 270
                self.MSG_WIDTH = 730
                self.size_config = SimpleNamespace(height=900)
                self.last_switch_session = None
                self.last_switch_session_time = None
                self.current_session_name = ""
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **kwargs: object(),
                )
                self.ocr_processor = SimpleNamespace(
                    process_image=lambda **kwargs: [{"label": "萌友1群(318)"}],
                )

            def switch_session(self, target):
                self.switched_to = target
                return True

        manager = native_window_manager_class(Upstream)()
        xfce = SimpleNamespace(
            _xdotool=lambda *args: clicks.append(args) if args and args[0] == "click" else None,
        )
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(manager.switch_session("炉石萌友小酒馆1群"))

        self.assertEqual(len(clicks), 1)
        self.assertFalse(hasattr(manager, "switched_to"))

    def test_insider_room_uses_unique_ui_remark(self):
        clicks = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.action_delay = 0
                self.switch_contact_delay = 0
                self.SIDE_BAR_WIDTH = 60
                self.SESSION_LIST_WIDTH = 210
                self.TITLE_BAR_HEIGHT = 75
                self.MSG_TOP_X = 270
                self.MSG_WIDTH = 730
                self.size_config = SimpleNamespace(height=900)
                self.last_switch_session = None
                self.last_switch_session_time = None
                self.current_session_name = ""
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **kwargs: object(),
                )
                self.ocr_processor = SimpleNamespace(
                    process_image=lambda **kwargs: [{"label": "萌友0群(46)"}],
                )

            def switch_session(self, target):
                self.switched_to = target
                return True

        manager = native_window_manager_class(Upstream)()
        xfce = SimpleNamespace(
            _xdotool=lambda *args: clicks.append(args) if args and args[0] == "click" else None,
        )
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(
                manager.switch_session("萌友小酒馆0群-内幕群丨关注值班表")
            )

        self.assertEqual(len(clicks), 1)
        self.assertFalse(hasattr(manager, "switched_to"))

    def test_visible_sidebar_ocr_selects_one_verified_row_without_linear_scan(self):
        clicks = []
        screenshots = []

        class Upstream:
            logger = SimpleNamespace(
                info=lambda *args: None,
                warning=lambda *args: None,
                error=lambda *args: None,
            )

            def __init__(self):
                self.action_delay = 0
                self.switch_contact_delay = 0
                self.SIDE_BAR_WIDTH = 60
                self.SESSION_LIST_WIDTH = 210
                self.TITLE_BAR_HEIGHT = 75
                self.MSG_TOP_X = 270
                self.MSG_WIDTH = 730
                self.size_config = SimpleNamespace(height=900)
                self.last_switch_session = None
                self.last_switch_session_time = None
                self.current_session_name = ""
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **kwargs: (
                        screenshots.append(kwargs["region"]) or kwargs["region"]
                    ),
                )
                self.ocr_processor = SimpleNamespace(
                    process_image=lambda **kwargs: (
                        [{
                            "label": "萌友小酒馆0群-内幕群丨关注值班表（19）",
                            "pixel_bbox": [20, 150, 190, 176],
                        }]
                        if kwargs["image"][2] == 210
                        else ([{"label": "萌友4群（302）"}] if len(clicks) == 1 else
                              [{"label": "萌友0群（19）"}])
                    ),
                )

            def switch_session(self, target):
                return False

        def xdotool(*args):
            if args and args[0] == "click":
                clicks.append(args)

        manager = native_window_manager_class(Upstream)()
        xfce = SimpleNamespace(_xdotool=xdotool)
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(
                manager.switch_session("萌友小酒馆0群-内幕群丨关注值班表")
            )

        self.assertEqual(len(clicks), 2)
        # Title OCR stays below RapidOCR's 800px fast-path limit.
        self.assertEqual(screenshots[0], [258, 30, 600, 28])
        self.assertEqual(screenshots[1], [60, 75, 210, 704])
        self.assertEqual(manager.current_session_name, "萌友小酒馆0群-内幕群丨关注值班表")

    def test_title_match_is_exact_enough_to_reject_a_similar_managed_group(self):
        self.assertTrue(native_session_title_matches(
            "炉石萌友小酒馆4群",
            ["炉石萌友小酒馆4群|萌友杯专用群", "聊天信息"],
        ))
        self.assertTrue(native_session_title_matches(
            "萌友小酒馆 萌友天津大聚首",
            ["萌友小酒馆", "萌友天津大聚首(238)"],
        ))
        self.assertFalse(native_session_title_matches(
            "炉石萌友小酒馆1群",
            ["炉石萌友小酒馆4群|萌友杯专用群"],
        ))
        self.assertFalse(native_session_title_matches(
            "萌友小酒馆0群-内幕群丨关注值班表",
            ["×", "R口", "馆0群内草群羊注值班表（19）"],
        ))
        self.assertFalse(native_session_title_matches(
            "萌友小酒馆0群-内幕群丨关注值班表",
            ["萌友小酒馆10群-测试群（19）"],
        ))
        for labels in (
            ["萌友4群|联系2群值班"],
            ["无关测试2群"],
            ["萌友4群", "萌友2群"],
            ["萌友20群"],
        ):
            with self.subTest(labels=labels):
                self.assertFalse(native_session_title_matches("萌友2群", labels))
        self.assertTrue(native_session_title_matches("萌友2群", ["口", "萌友", "2群(457)"]))


class NativeQueueStatsTests(unittest.TestCase):
    def test_async_collection_is_counted_from_submission_through_completion(self):
        import asyncio
        from queue import Queue
        from threading import Lock

        class Runner:
            is_running = True

            def submit_task(self, message, context):
                if message == "submit-error":
                    raise RuntimeError("cannot submit")

            async def _process_and_handle_result(self, message, context):
                if message == "process-error":
                    raise RuntimeError("cannot process")

        class Processor:
            def get_status(self):
                return {"is_running": True}

        runner = native_async_runner_class(Runner)()
        processor = native_processor_service_class(Processor)()
        processor.message_queue = Queue()
        processor.session_queues = {"room": Queue()}
        processor.session_queue_lock = Lock()
        processor.async_runner = runner
        collector = SimpleNamespace(
            name="group-stats-collector", _queue=Queue(),
            _worker=SimpleNamespace(is_alive=lambda: True),
        )
        processor.plugin_manager = SimpleNamespace(plugins=[collector])
        queue = processor.session_queues["room"]
        queue.put("message")
        queue.get_nowait()
        self.assertEqual(processor.get_status()["pending_messages"], 1)
        runner.submit_task("message", {})
        queue.task_done()
        self.assertEqual(processor.get_status()["pending_messages"], 1)
        collector._queue.put("message")
        asyncio.run(runner._process_and_handle_result("message", {}))
        # The plugin returns before its writer thread commits the snapshot.
        # Even an empty ingress/session/async pipeline must remain busy here.
        self.assertEqual(processor.get_status()["pending_messages"], 1)
        collector._queue.get_nowait()
        self.assertEqual(processor.get_status()["pending_messages"], 1)
        collector._queue.task_done()
        self.assertEqual(processor.get_status()["pending_messages"], 0)
        runner.submit_task("process-error", {})
        with self.assertRaisesRegex(RuntimeError, "cannot process"):
            asyncio.run(runner._process_and_handle_result("process-error", {}))
        with self.assertRaisesRegex(RuntimeError, "cannot submit"):
            runner.submit_task("submit-error", {})
        self.assertEqual(processor.get_status(), {"is_running": True, "pending_messages": 0})
        collector._worker = SimpleNamespace(is_alive=lambda: False)
        self.assertIsNone(processor.get_status()["pending_messages"])
        processor.plugin_manager.plugins = []
        self.assertIsNone(processor.get_status()["pending_messages"])

    def test_dequeued_action_is_still_unfinished(self):
        from queue import Queue

        queue = Queue()
        stats = native_queue_stats(lambda: {"message_queue": {"size": 0}}, queue)
        queue.put("send")
        self.assertEqual(stats()["rpa_task_queue"], {"size": 1, "empty": False, "unfinished": 1})
        queue.get_nowait()
        self.assertEqual(stats()["rpa_task_queue"], {"size": 0, "empty": True, "unfinished": 1})
        queue.task_done()
        self.assertEqual(stats()["rpa_task_queue"], {"size": 0, "empty": True, "unfinished": 0})
        self.assertEqual(stats()["message_queue"], {"size": 0})

    def test_collector_backlog_is_included_until_processing_finishes(self):
        from queue import Queue

        rpa, messages = Queue(), Queue()
        stats = native_queue_stats(lambda: {}, rpa, messages)
        messages.put("incoming")
        messages.get_nowait()
        self.assertEqual(stats()["message_queue"], {"size": 0, "empty": True, "unfinished": 1})
        self.assertEqual(stats()["rpa_task_queue"]["unfinished"], 0)
        messages.task_done()
        self.assertEqual(stats()["message_queue"]["unfinished"], 0)

    def test_window_manager_fails_closed_after_two_wrong_titles(self):
        class Upstream:
            logger = SimpleNamespace(info=lambda *args: None, error=lambda *args: None)

            def __init__(self):
                self.action_delay = 0
                self.switch_contact_delay = 0
                self.MSG_TOP_X = 300
                self.MSG_WIDTH = 700
                self.TITLE_BAR_HEIGHT = 70
                self.last_switch_session = None
                self.last_switch_session_time = None
                self.current_session_name = ""
                self.switch_count = 0
                self.image_processor = SimpleNamespace(
                    take_screenshot=lambda **kwargs: object(),
                )
                self.ocr_processor = SimpleNamespace(
                    process_image=lambda **kwargs: [{"label": "炉石萌友小酒馆4群"}],
                )

            def switch_session(self, target):
                self.switch_count += 1
                return True

        xfce = SimpleNamespace(_xdotool=lambda *args: None)
        manager = native_window_manager_class(Upstream)()
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=xfce), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertFalse(manager.switch_session("炉石萌友小酒馆1群"))
        self.assertEqual(manager.switch_count, 0)
        self.assertEqual(manager.current_session_name, "")


class NativeScannerTests(unittest.TestCase):
    def test_skips_signed_offset_overflow_and_keeps_user_memory(self):
        class Upstream:
            # Upstream's default; the adapter raises its own bound (see below).
            max_region_size = 256 * 1024 * 1024

            def _readable_regions(self, pid):
                return [(4096, 8192), (0xffffffffff600000, 0xffffffffff601000),
                        (-1, 1), (10, 10), ((1 << 63) - 4096, 1 << 63)]

        scanner = native_scanner_class(Upstream)()
        self.assertEqual(scanner._readable_regions(1),
                         [(4096, 8192), ((1 << 63) - 4096, 1 << 63)])
        # Upstream skips every mapping larger than 256 MB (linux_sqlcipher.py:247),
        # which would silently hide a Config.Cipher registry held in a large
        # anonymous mapping; the adapter raises the bound to 4 GiB.
        self.assertEqual(scanner.max_region_size, 1 << 32)

    def test_does_not_scan_bot_shell_or_another_users_process(self):
        class Upstream:
            process_names = {'wechat', 'WeChatAppEx'}
            def _wechat_pids(self):
                return [1, 2, 3, 4]
        def resolve(path, **kwargs):
            return Path({1: '/opt/wechat/wechat', 2: '/opt/wechat-points/.venv/bin/python3',
                         3: '/usr/bin/bash', 4: '/opt/wechat/wechat'}[int(path.parent.name)])
        with patch.object(Path, 'stat', side_effect=lambda path=None: None) as stat, \
                patch.object(Path, 'resolve', autospec=True, side_effect=resolve), \
                patch.object(Path, 'read_text', return_value='wechat'), \
                patch('wechat_group_stats.linux_bot.os.getuid', return_value=1000, create=True):
            stat.side_effect = [SimpleNamespace(st_uid=1000), SimpleNamespace(st_uid=1000),
                                SimpleNamespace(st_uid=1000), SimpleNamespace(st_uid=2000)]
            self.assertEqual(native_scanner_class(Upstream)()._wechat_pids(), [1])

    def test_current_wechat_open_files_select_active_account(self):
        accounts = [
            SimpleNamespace(account_dir=Path("/data/old")),
            SimpleNamespace(account_dir=Path("/data/current")),
        ]
        proc_root = Path("/proc-test")

        def iterdir(path):
            text = str(path)
            if text == str(proc_root):
                return iter([proc_root / "101", proc_root / "self"])
            if text == str(proc_root / "101" / "fd"):
                return iter([
                    proc_root / "101" / "fd" / "1",
                    proc_root / "101" / "fd" / "2",
                    proc_root / "101" / "fd" / "3",
                ])
            return iter([])

        def resolve(path, **kwargs):
            text = str(path)
            if path.name == "exe":
                return Path("/opt/wechat/wechat")
            return {
                "1": Path("/data/current/db_storage/contact/contact.db"),
                "2": Path("/data/current/db_storage/message/message_0.db"),
                "3": Path("/data/old/db_storage/contact/contact.db"),
            }[path.name]

        with patch.object(Path, "iterdir", autospec=True, side_effect=iterdir), \
                patch.object(Path, "resolve", autospec=True, side_effect=resolve), \
                patch.object(Path, "stat", autospec=True,
                             return_value=SimpleNamespace(st_uid=1000)), \
                patch("wechat_group_stats.linux_bot.os.getuid", return_value=1000, create=True):
            selected = active_wechat_account_dir(accounts, proc_root=proc_root)

        self.assertEqual(selected, Path("/data/current"))


class NativeSnapshotTests(unittest.TestCase):
    def test_mountinfo_uses_longest_readonly_mount(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            database = root / "account" / "db_storage" / "message" / "message_0.db"
            parent = root.parent
            text = (
                f"10 1 8:1 / {parent} rw,relatime - ext4 /dev/root rw\n"
                f"11 10 8:1 / {root} ro,relatime - ext4 /dev/root rw\n"
            )
            self.assertTrue(path_is_on_readonly_mount(database, mountinfo_text=text))

    def test_required_readonly_mount_fails_closed_before_sqlite_open(self):
        import os, sqlite3, threading
        from wechat_group_stats.linux_bot import native_database_service_class

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "message.db"
            sqlite3.connect(path).close()

            class Upstream:
                def __init__(self, user_info):
                    self._driver = sqlite3
                    self._connections = {}
                    self._keys = {path: "00"}
                    self._lock = threading.RLock()

            with patch.dict(os.environ, {"WECHAT_REQUIRE_READONLY_DB_MOUNT": "1"}), patch(
                "wechat_group_stats.linux_bot.path_is_on_readonly_mount", return_value=False
            ):
                reader = native_database_service_class(Upstream)(SimpleNamespace(account=""))
                with self.assertRaisesRegex(RuntimeError, "read-only mount namespace"):
                    reader._connection(path)
                self.assertEqual(reader._connections, {})

    def test_type_filtered_native_history_query_is_ordered_and_bounded(self):
        import sqlite3, tempfile, threading
        from wechat_group_stats.linux_bot import native_database_service_class

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "message.db"
            connection = sqlite3.connect(path)
            columns = [
                "local_id", "server_id", "local_type", "sort_seq", "real_sender_id",
                "create_time", "status", "upload_status", "download_status", "server_seq",
                "origin_source", "source", "message_content", "compress_content",
                "packed_info_data", "WCDB_CT_message_content", "WCDB_CT_source",
            ]
            connection.execute(
                "create table messages (" + ",".join(f'\"{column}\"' for column in columns) + ")"
            )
            for local_id, local_type, created in ((1, 1, 100), (2, 227633266737, 200),
                                                   (3, 227633266737, 300)):
                values = [local_id, local_id, local_type, created, 0, created] + [0] * 11
                connection.execute(
                    "insert into messages values (" + ",".join("?" for _ in values) + ")",
                    values,
                )
            connection.commit()

            class Upstream:
                def __init__(self, user_info):
                    self._configured_user_account = ""
                    self._lock = threading.RLock()

                def get_db_path_by_username(self, username): return [path]
                def _table_for_username(self, db_path, username): return "messages"
                def _message_column_sql(self): return ",".join(f'\"{column}\"' for column in columns)
                def _q(self, value): return f'\"{value}\"'
                def _normalize_message_row(self, row, db_path): return tuple(row) + (str(db_path),)

            reader = native_database_service_class(Upstream)(SimpleNamespace(account=""))
            # The adapter intentionally owns execute_query; isolate this test
            # to the type-filter query builder with a live SQLite fixture.
            reader.execute_query = lambda db_path, query, params=(): list(
                connection.execute(query, params).fetchall()
            )
            rows = reader.get_messages_by_username_types(
                "room", (227633266737,), start_timestamp=150, order="desc", limit=1
            )
            self.assertEqual([row[0] for row in rows], [3])
            self.assertEqual(rows[0][17], str(path))
            connection.close()

    def test_readonly_namespace_connection_stays_cached_and_preserves_cursor(self):
        import os, sqlite3, tempfile, threading
        from wechat_group_stats.linux_bot import native_database_service_class
        with tempfile.TemporaryDirectory() as directory:
            message_dir=Path(directory)/'message';message_dir.mkdir()
            path=message_dir/'message_0.db'
            contact_path=Path(directory)/'contact.db'
            writer=sqlite3.connect(path)
            writer.execute('pragma journal_mode=wal')
            writer.execute('create table messages(local_id integer)')
            writer.execute('insert into messages values (1)');writer.commit()
            contact_writer=sqlite3.connect(contact_path)
            contact_writer.execute('create table contacts(local_id integer)')
            contact_writer.execute('insert into contacts values (1)');contact_writer.commit()
            class Upstream:
                def __init__(self,user_info):
                    self._driver=sqlite3;self._connections={};self._keys={path:'00',contact_path:'00'}
                    self._lock=threading.RLock();self._table_sequences={path:1}
                def _drop_connection(self,path):
                    self._connections.pop(path).close()
                def _is_recoverable_database_error(self,error): return False
                def get_status(self): return {'available':True}
                def _message_tables(self): return [(path,'messages','room')]
                def check_new_messages(self):
                    rows=self.execute_query(path,'select local_id from messages where local_id>?',
                                            (self._table_sequences[path],))
                    if rows:self._table_sequences[path]=max(r[0] for r in rows)
                    return rows
            reader=native_database_service_class(Upstream)(SimpleNamespace(account=''))
            self.assertEqual(reader.check_new_messages(),[])
            self.assertIsNone(reader._connections[path].isolation_level)
            opened_path=Path(reader._connections[path].execute('pragma database_list').fetchone()[2])
            self.assertEqual(opened_path.resolve(),path.resolve())
            self.assertEqual(reader.execute_query(contact_path,'select * from contacts'),[(1,)])
            contact_connection=reader._connections[contact_path]
            first_message_connection=reader._connections[path]
            writer.execute('insert into messages values (2)');writer.commit()
            self.assertEqual(reader.check_new_messages(),[(2,)])
            self.assertIs(first_message_connection,reader._connections[path])
            self.assertIs(contact_connection,reader._connections[contact_path])
            writer.execute('insert into messages values (3)');writer.commit()
            self.assertEqual(reader.check_new_messages(),[(3,)])
            self.assertIs(first_message_connection,reader._connections[path])
            self.assertEqual(reader._table_sequences[path],3)
            self.assertGreater(reader.get_status()['last_message_poll_at'],0)
            self.assertEqual(reader.get_status()['message_connection_reopens'],0)

            # DB/WAL/SHM replacement rotates the cached source reader.
            writer.close()
            previous_connection=reader._connections[path]
            if os.name == 'posix':
                replacement=message_dir/'message_0.new'
                other=sqlite3.connect(replacement)
                other.execute('create table messages(local_id integer)')
                other.execute('insert into messages values (1)');other.commit();other.close()
                os.replace(replacement,path)
                for suffix in ('-wal','-shm'):
                    sidecar=Path(str(path)+suffix)
                    if sidecar.exists():
                        sidecar.unlink()
                self.assertEqual(reader.execute_query(path,'select local_id from messages'),[(1,)])
            else:
                from wechat_group_stats import linux_bot as linux_bot_module
                generation=((123456789,987654321),None,None)
                with patch.object(linux_bot_module,'_database_generation',return_value=generation):
                    self.assertEqual(
                        reader.execute_query(path,'select local_id from messages'),[(1,),(2,),(3,)]
                    )
            self.assertIsNot(previous_connection,reader._connections[path])
            self.assertEqual(reader.get_status()['message_connection_reopens'],1)
            self.assertGreater(reader.get_status()['last_read_connection_rotation_at'],0)

            reader._drop_connection(path);reader._drop_connection(contact_path)
            contact_writer.close()

    def test_score_roster_refresh_reopens_only_contact_database(self):
        import sqlite3, tempfile, threading
        from wechat_group_stats.linux_bot import native_database_service_class
        with tempfile.TemporaryDirectory() as directory:
            contact_path = Path(directory) / "contact.db"
            writer = sqlite3.connect(contact_path)
            writer.execute("create table contacts(local_id integer)")
            writer.execute("insert into contacts values (1)")
            writer.commit()

            class Upstream:
                def __init__(self, user_info):
                    self._driver = sqlite3
                    self._connections = {}
                    self._keys = {contact_path: "00"}
                    self._lock = threading.RLock()

                def _db(self, relative_path):
                    return contact_path if relative_path == "contact/contact.db" else None

                def _drop_connection(self, path):
                    self._connections.pop(path).close()

                def get_status(self):
                    return {"available": True}

            reader = native_database_service_class(Upstream)(SimpleNamespace(account=""))
            self.assertEqual(reader.execute_query(contact_path, "select * from contacts"), [(1,)])
            original_connection = reader._connections[contact_path]
            self.assertTrue(reader.refresh_contact_snapshot())
            self.assertNotIn(contact_path, reader._connections)
            self.assertEqual(reader.get_status()["contact_connection_reopens"], 1)
            self.assertEqual(reader.execute_query(contact_path, "select * from contacts"), [(1,)])
            self.assertIsNot(original_connection, reader._connections[contact_path])
            reader._drop_connection(contact_path)
            writer.close()

class _XFakeRun:
    """Minimal xdotool/wmctrl double that tracks the active X11 window."""

    def __init__(self, active="100", names=None, geometries=None, popouts=None):
        self.calls = []
        self.active = active
        self.names = dict(names or {})
        self.geometries = geometries if geometries is not None else {}
        self.popouts = dict(popouts or {})
        self.wmctrl_list = ""

    def run(self, *args):
        self.calls.append(args)
        stdout = ""
        if args[:2] == ("xdotool", "windowactivate"):
            self.active = args[-1]
        elif args == ("xdotool", "getactivewindow"):
            stdout = self.active + "\n"
        elif args[:2] == ("xdotool", "getwindowname"):
            name = self.names.get(args[2], "")
            if isinstance(name, list):
                # A new WeChat window is renamed after it is first mapped.
                name = name.pop(0) if len(name) > 1 else name[0]
            stdout = name + "\n"
        elif args[:2] == ("wmctrl", "-ir") and args[-1] == "add,fullscreen":
            self.geometries[args[2]] = {"x": 0, "y": 0, "width": 1920, "height": 1916}
        elif args == ("wmctrl", "-lG"):
            stdout = self.wmctrl_list
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    def xdotool(self, *args):
        self.calls.append(("xdotool", *args))
        if len(args) >= 6 and args[0] == "mousemove" and args[4:6] == ("click", "1"):
            opened = self.popouts.get((int(args[2]), int(args[3])))
            if opened:
                self.active = opened

    def module(self):
        return SimpleNamespace(_run=self.run, _xdotool=self.xdotool)


def _room_window_upstream(shots=None, labels=None):
    class Upstream:
        logger = logging.getLogger("test.room-window")

        def __init__(self):
            self.window_id = "100"
            self.action_delay = 0
            self.switch_contact_delay = 0
            self.rpa_config = {"window": {"fullscreen": True}}
            self.size_config = SimpleNamespace(width=1920, height=1916)
            self.SIDE_BAR_WIDTH = 73
            self.SESSION_LIST_WIDTH = 228
            self.TITLE_BAR_HEIGHT = 52
            self.MSG_TOP_X = 301
            self.MSG_TOP_Y = 52
            self.MSG_WIDTH = 1619
            self.MSG_HEIGHT = 1504
            self.current_window = {"MSG_TOP_X": 301}
            self.last_switch_session = None
            self.last_switch_session_time = None
            self.current_session_name = ""
            self.calls = []
            self.image_processor = SimpleNamespace(
                take_screenshot=lambda **kwargs: (
                    (shots.append(kwargs["region"]) if shots is not None else None)
                    or _FakeImage(64, 18).with_rectangle(2, 2, 12, 14, (0, 0, 0))
                ),
            )
            self.ocr_processor = SimpleNamespace(
                process_image=lambda **kwargs: [{"label": label} for label in labels or []]
            )

        def _init_window_part_size(self):
            return True

        def _window_geometry(self, window_id):
            return {"x": 0, "y": 0, "width": 1920, "height": 1916}

        def _geometry_matches_target(self, geometry):
            return geometry["width"] == 1920 and geometry["height"] == 1916

        def ensure_action_ready(self, action=None):
            self.calls.append(("slow-ready", getattr(action, "target", "")))
            return True

        def switch_session(self, target):
            self.calls.append(("slow-switch", target))
            return True

    return Upstream


class NativeRoomWindowTests(unittest.TestCase):
    def _action(self, target, kind="SEND_TEXT_MESSAGE"):
        return SimpleNamespace(target=target, action_type=SimpleNamespace(name=kind))

    def _manager(self, **kwargs):
        manager = native_window_manager_class(_room_window_upstream(**kwargs))()
        self.assertTrue(manager._init_window_part_size())
        return manager

    def test_managed_room_routes_through_its_fullscreen_window(self):
        manager = self._manager()
        manager._room_windows = {"萌友0群": "200"}
        regions = []

        def wait(target, area, capture, **_kwargs):
            regions.append((target, area, manager._room_route_title_region()))
            return True, capture(), 0.0

        manager._wait_for_room_route_reference = wait
        x11 = _XFakeRun(names={"200": "萌友0群"})
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=x11.module()):
            self.assertTrue(manager.ensure_action_ready(self._action("萌友0群")))
            self.assertTrue(manager.switch_session("萌友0群"))
            manager.mark_session_action_success("萌友0群")

        self.assertEqual(regions, [("萌友0群", "title", [17, 38, 64, 18])])
        self.assertEqual((manager.MSG_TOP_X, manager.MSG_WIDTH, manager.SIDE_BAR_WIDTH),
                         (1, 1919, 0))
        self.assertIn(("xdotool", "windowactivate", "--sync", "200"), x11.calls)
        self.assertEqual(manager.calls, [])
        # A room-window send says nothing about the main window's selection.
        self.assertEqual(manager._recent_verified_target, "")

        # A different chat restores the measured main layout and skips the
        # upstream window search because the main window is already aligned.
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=x11.module()):
            self.assertTrue(manager.ensure_action_ready(self._action("测试联系人")))
        self.assertEqual((manager.MSG_TOP_X, manager.MSG_WIDTH, manager.SIDE_BAR_WIDTH),
                         (301, 1619, 73))
        self.assertEqual(x11.active, "100")
        self.assertEqual(manager.calls, [])

    def test_room_window_needs_matching_title_and_supported_action(self):
        manager = self._manager(labels=["萌友4群(12)"])
        manager._room_windows = {"萌友0群": "200"}
        manager._wait_for_room_route_reference = lambda *_args, **_kwargs: (False, None, 0.3)
        x11 = _XFakeRun(names={"200": "萌友0群"})
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=x11.module()):
            self.assertTrue(manager.ensure_action_ready(self._action("萌友0群")))
            self.assertIsNone(manager._room_window_route)
            self.assertEqual(manager.MSG_TOP_X, 301)
            self.assertEqual(x11.active, "100")

            # Other actions keep the main-window route even for managed rooms.
            x11.calls.clear()
            self.assertTrue(manager.ensure_action_ready(self._action("萌友0群", "PAT")))
        self.assertNotIn(("xdotool", "getwindowname", "200"), x11.calls)

    def test_missing_or_renamed_room_window_is_dropped_and_refreshed_later(self):
        manager = self._manager()
        manager._room_windows = {"萌友0群": "200"}
        x11 = _XFakeRun(names={"200": "萌友3群"})
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=x11.module()):
            self.assertTrue(manager.ensure_action_ready(self._action("萌友0群")))
        self.assertEqual(manager._room_windows, {})
        self.assertTrue(manager._room_window_missing)
        started = []
        with patch("wechat_group_stats.linux_bot.threading.Thread") as thread:
            thread.return_value.start = lambda: started.append(True)
            manager._room_window_bootstrap_at = time.monotonic()
            manager.schedule_room_window_refresh()
            self.assertEqual(started, [])
            manager._room_window_bootstrap_at = 0.0
            manager.schedule_room_window_refresh()
        self.assertEqual(started, [True])

    def test_bootstrap_opens_only_pinned_managed_rooms(self):
        class Window:
            def __init__(self, title, window_id):
                self.title = title
                self.id = window_id

        rows = [("萌友0群 你好", 40), ("萌友3群", 100), ("萌友5群", 160), ("萌友9群", 220)]
        pinned = {"萌友0群", "萌友3群", "萌友5群"}

        def process_image(image):
            left, top, width, _height = image
            if width == 220:
                return [{"label": label, "pixel_bbox": [10, y, 100, y + 20]}
                        for label, y in rows]
            row = next(label for label, y in rows if top == 52 + y + 10 - 12)
            menu = [{"label": "独立窗口显示", "pixel_bbox": [40, 160, 140, 180]}]
            if row.split()[0] in pinned:
                menu.insert(0, {"label": "取消置顶", "pixel_bbox": [40, 5, 120, 25]})
            return menu

        manager = self._manager()
        sidebar_scans = []
        manager.image_processor = SimpleNamespace(take_screenshot=lambda **kwargs: kwargs["region"])
        manager.ocr_processor = SimpleNamespace(process_image=lambda **kwargs: (
            sidebar_scans.append(True) if kwargs["image"][2] == 220 else None
        ) or process_image(kwargs["image"]))
        manager._all_managed_windows = lambda: [Window("微信", "100"), Window("萌友3群", "300")]
        geometries = {
            "100": {"x": 0, "y": 0, "width": 1920, "height": 1916},
            "300": {"x": 0, "y": 0, "width": 1920, "height": 1916},
            "400": {"x": 300, "y": 200, "width": 900, "height": 700},
            "500": {"x": 300, "y": 200, "width": 900, "height": 700},
        }
        manager._window_geometry = lambda window_id: geometries.get(window_id)
        menu_click = lambda y: (180 - 30 + 90, 52 + y + 10 - 12 + 170)
        x11 = _XFakeRun(
            names={"100": "微信", "300": "萌友3群", "400": ["微信", "微信", "萌友0群"],
                   "500": "文件传输助手"},
            geometries=geometries,
            popouts={menu_click(40): "400", menu_click(160): "500"},
        )
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=x11.module()), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertEqual(manager._bootstrap_room_windows(), 2)

        self.assertEqual(manager._room_windows, {"萌友3群": "300", "萌友0群": "400"})
        # Rows stay listed after their window opens, so one OCR pass suffices.
        self.assertEqual(len(sidebar_scans), 1)
        self.assertIn(("wmctrl", "-ir", "400", "-b", "add,fullscreen"), x11.calls)
        # A pinned chat outside the managed rooms is returned to the main window.
        self.assertIn(("wmctrl", "-ic", "500"), x11.calls)
        # The unpinned room's menu is dismissed without clicking any item.
        self.assertIn(("xdotool", "key", "Escape"), x11.calls)
        self.assertNotIn(menu_click(220), [
            (int(call[3]), int(call[4])) for call in x11.calls
            if call[:3] == ("xdotool", "mousemove", "--sync") and call[-2:] == ("click", "1")
        ])
        self.assertEqual(x11.active, "100")
        self.assertEqual(manager.MSG_TOP_X, 301)

    def test_close_all_windows_uses_one_listing_and_keeps_room_windows(self):
        manager = self._manager()
        x11 = _XFakeRun()
        x11.wmctrl_list = "\n".join([
            "0x00000064  0 0 0 1920 1916 host 微信",
            "0x000000c8  0 0 0 1920 1916 host 萌友0群",
            "0x0000012c  0 300 200 922 892 host 微信",
            "0x00000190  0 300 200 600 500 host 群公告",
            "0x000001f4  0 0 0 100 80 host 微信",
        ])
        with patch("wechat_group_stats.linux_bot._native_xfce_module", return_value=x11.module()), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(manager.close_all_windows())
        closed = [call[2] for call in x11.calls if call[:2] == ("xdotool", "windowclose")]
        self.assertEqual(closed, ["300", "400"])

    def test_controller_serialises_actions_with_room_window_bootstrap(self):
        observed = []
        scheduled = []
        manager = self._manager()
        manager.schedule_room_window_refresh = lambda: scheduled.append(True)

        class Base:
            def __init__(self):
                self.window_manager = manager

            def execute_action(self, action):
                result = []
                probe = threading.Thread(
                    target=lambda: result.append(manager._rpa_ui_lock.acquire(blocking=False))
                )
                probe.start()
                probe.join()
                observed.append(result[0])
                return True

        controller = native_rpa_controller_class(Base)()
        self.assertTrue(controller.execute_action(SimpleNamespace()))
        self.assertEqual(observed, [False])
        self.assertEqual(scheduled, [True])


class NativeFastSendTests(unittest.TestCase):
    def _sender(self, state):
        class Upstream:
            logger = logging.getLogger("test.fast-send")

            def __init__(self):
                self.window_manager = SimpleNamespace(
                    MSG_TOP_X=1,
                    activate_input_box=lambda: state["events"].append("focus") or True,
                    get_icon_position=lambda _name: [1804, 1866, 1902, 1902],
                    image_processor=SimpleNamespace(take_screenshot=capture),
                )

            def send_message(self, message, clear_input_box=True, activate_input_box=True):
                state["events"].append(("upstream", message))
                return True

        def capture(region):
            if region[2:] == [1, 1]:
                state["button_reads"] += 1
                green = state["text"] and not state["sent"]
                return _FakeImage(1, 1, [(0, 195, 117) if green else (237, 237, 237)])
            state["composer_reads"] += 1
            if state["pasted"] is not None and state["composer_reads"] >= state["pasted"]:
                state["text"] = state["paste_visible"]
            image = _FakeImage(region[2], region[3])
            return image.with_rectangle(4, 4, 30, 20, (0, 0, 0)) if state["text"] else image

        return native_message_sender_class(Upstream)()

    def _state(self, paste_visible=True):
        return {"events": [], "text": False, "sent": False, "pasted": None,
                "paste_visible": paste_visible, "composer_reads": 0, "button_reads": 0}

    def _run(self, state, sender):
        def hotkey(*keys):
            state["events"].append(("hotkey", *keys))
            if keys == ("ctrl", "v"):
                # The paste becomes visible two composer frames later.
                state["pasted"] = state["composer_reads"] + 2

        def xdotool(*args):
            state["events"].append(("xdotool", *args))
            if args[-2:] == ("click", "1"):
                state["sent"] = True

        mouse = SimpleNamespace(hotkey=hotkey, press=lambda key: state["events"].append(("press", key)))
        with patch("wechat_group_stats.linux_bot._native_relay_modules",
                   return_value=(mouse, lambda value: state["events"].append(("clipboard", value)) or True)), \
                patch("wechat_group_stats.linux_bot._native_xfce_module",
                      return_value=SimpleNamespace(_xdotool=xdotool)), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            return sender.send_message("你好")

    def test_clicks_send_only_after_paste_is_visible_and_stable(self):
        state = self._state()
        self.assertTrue(self._run(state, self._sender(state)))
        events = state["events"]
        click = ("xdotool", "mousemove", "--sync", "1853", "1884", "click", "1")
        self.assertEqual(events.count(click), 1)
        self.assertLess(events.index(("hotkey", "ctrl", "v")), events.index(click))
        self.assertGreaterEqual(state["composer_reads"], state["pasted"] + 1)
        self.assertNotIn(("upstream", "你好"), events)

    def test_invisible_paste_is_never_sent(self):
        state = self._state(paste_visible=False)
        with patch("wechat_group_stats.linux_bot.time.perf_counter",
                   side_effect=[float(value) for value in range(1000)]):
            self.assertFalse(self._run(state, self._sender(state)))
        self.assertFalse(any(event[-2:] == ("click", "1") for event in state["events"]
                             if isinstance(event, tuple)))

    def test_caret_blink_is_not_a_pasted_message(self):
        blank = _image_rgb_snapshot(_FakeImage(40, 20))
        caret = _image_rgb_snapshot(_FakeImage(40, 20).with_rectangle(10, 2, 11, 17, (0, 0, 0)))
        text = _image_rgb_snapshot(_FakeImage(40, 20).with_rectangle(4, 4, 30, 16, (0, 0, 0)))
        self.assertEqual(_snapshot_changed_columns(blank, caret), 2)
        self.assertEqual(_snapshot_changed_columns(blank, text), 27)

    def test_mention_waits_for_two_moved_unique_candidate_frames(self):
        sender = native_message_sender_class(type("Upstream", (), {
            "logger": logging.getLogger("test.mention-wait"),
        }))()
        sender._capture_mention_caret_probe = lambda: ("frame",)
        frames = iter([
            (False, (100, 10), None, None),  # caret after the bare @
            (True, (100, 5), None, None),    # paste not rendered yet
            (True, (150, 5), None, None),
            (True, (150, 5), None, None),
        ])
        with patch("wechat_group_stats.linux_bot.mention_unique_candidate_from_caret",
                   side_effect=lambda *_args: next(frames)), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertTrue(sender._wait_for_unique_mention_candidate(("base",), ("at",)))

        single = iter([(False, (100, 10), None, None), (True, (150, 5), None, None)])
        with patch("wechat_group_stats.linux_bot.mention_unique_candidate_from_caret",
                   side_effect=lambda *_args: next(single, (False, None, None, None))), \
                patch("wechat_group_stats.linux_bot.time.sleep"):
            self.assertFalse(sender._wait_for_unique_mention_candidate(
                ("base",), ("at",), timeout=0.05
            ))


class NativeRelayReferenceTests(unittest.TestCase):
    def _handler(self, image):
        handler = native_send_text_handler_class(type("Base", (), {}))()
        handler.window_manager = SimpleNamespace(
            size_config=SimpleNamespace(width=1920, height=1916),
            MSG_TOP_X=1, MSG_TOP_Y=52, MSG_WIDTH=1919, MSG_HEIGHT=1504,
        )
        handler.logger = logging.getLogger("test.relay-reference")
        handler.image_processor = SimpleNamespace(take_screenshot=lambda **_kwargs: image[0])
        return handler

    def test_relay_suggestion_reference_survives_restart_and_rejects_changes(self):
        glyphs = _FakeImage(108, 30).with_rectangle(10, 8, 40, 20, (0, 0, 0))
        image = [glyphs]
        bbox = [67, 1844, 167, 1866]
        with tempfile.TemporaryDirectory() as directory, \
                patch("wechat_group_stats.linux_bot._ROOM_ROUTE_REFERENCE_DIR", Path(directory)):
            self._handler(image)._remember_relay_suggestion(bbox)
            restarted = self._handler(image)
            self.assertEqual(restarted._wait_for_relay_suggestion(timeout=0.01), bbox)
            image[0] = _FakeImage(108, 30).with_rectangle(60, 8, 100, 20, (0, 0, 0))
            self.assertIsNone(self._handler(image)._wait_for_relay_suggestion(timeout=0.01))
            # The main window has a different composer, so it calibrates anew.
            main = self._handler([glyphs])
            main.window_manager.MSG_TOP_X = 301
            self.assertIsNone(main._wait_for_relay_suggestion(timeout=0.01))

    def test_submit_reference_is_shared_by_main_and_room_windows(self):
        green = _FakeImage(28, 15, [(7, 193, 96)] * (28 * 15)).with_rectangle(
            13, 1, 18, 13, (255, 255, 255)
        )
        bbox = [861, 1270, 923, 1291]
        with tempfile.TemporaryDirectory() as directory, \
                patch("wechat_group_stats.linux_bot._ROOM_ROUTE_REFERENCE_DIR", Path(directory)), \
                patch.dict("os.environ", {"WECHAT_RELAY_SUBMIT_PIXEL_CONFIRMED": "1"}):
            room = self._handler([green])
            room._find_text = lambda *_args, **_kwargs: [{"pixel_bbox": list(bbox)}]
            self.assertEqual(room._find_relay_submit_bbox(), bbox)
            main = self._handler([green])
            main.window_manager.MSG_TOP_X = 301
            main._find_text = lambda *_args, **_kwargs: self.fail("restored proof must skip OCR")
            self.assertEqual(main._find_relay_submit_bbox(), bbox)

    def test_room_window_relay_fields_are_centred_on_the_editor(self):
        handler = self._handler([None])
        self.assertEqual(handler._relay_field_x(), 803)
        handler.window_manager.size_config.width = 1008
        handler.window_manager.MSG_TOP_X = 301
        handler.window_manager.MSG_WIDTH = 707
        self.assertEqual(handler._relay_field_x(), 520)


if __name__ == '__main__':
    unittest.main()
