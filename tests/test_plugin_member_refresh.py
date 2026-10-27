from __future__ import annotations

import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


def _install_minimal_upstream_stubs() -> None:
    """Make collector-plugin unit tests runnable without installing upstream.

    The collector's data-only tests deliberately do not depend on the upstream
    RPA project.  These stubs let this test exercise the collector's scheduling
    decisions while keeping the root test environment equally lightweight.
    """

    def package(name: str) -> types.ModuleType:
        module = types.ModuleType(name)
        module.__path__ = []  # type: ignore[attr-defined]
        sys.modules[name] = module
        return module

    package("wechat_ai_bot")
    models = types.ModuleType("wechat_ai_bot.models")

    class ChatRoom:
        @classmethod
        def from_db_row(cls, _row):  # pragma: no cover - import-only stub
            return cls()

    class Contact:
        @classmethod
        def from_db_row(cls, _row):  # pragma: no cover - import-only stub
            return cls()

    models.ChatRoom = ChatRoom
    models.Contact = Contact
    sys.modules[models.__name__] = models

    package("wechat_ai_bot.plugins")
    interface = types.ModuleType("wechat_ai_bot.plugins.interface")

    class Plugin:
        def __init__(self, bot=None):  # pragma: no cover - import-only stub
            self.bot = bot

    class PluginExcuteContext:
        pass

    interface.Plugin = Plugin
    interface.PluginExcuteContext = PluginExcuteContext
    sys.modules[interface.__name__] = interface

    package("wechat_ai_bot.rpa")
    package("wechat_ai_bot.rpa.action_handlers")
    send_file = types.ModuleType(
        "wechat_ai_bot.rpa.action_handlers.send_file_handler"
    )
    send_file.SendFileAction = type("SendFileAction", (), {})
    sys.modules[send_file.__name__] = send_file
    send_text = types.ModuleType(
        "wechat_ai_bot.rpa.action_handlers.send_text_message_handler"
    )
    send_text.SendTextMessageAction = type("SendTextMessageAction", (), {})
    sys.modules[send_text.__name__] = send_text

    package("wechat_ai_bot.weixin")
    message_classes = types.ModuleType("wechat_ai_bot.weixin.message_classes")
    message_classes.MessageType = SimpleNamespace(Unknown=0, System=10000)
    sys.modules[message_classes.__name__] = message_classes
    message_content = types.ModuleType("wechat_ai_bot.weixin.message_content")
    message_content.message_content_text = lambda value: value
    sys.modules[message_content.__name__] = message_content
    package("wechat_ai_bot.weixin.parser")
    package("wechat_ai_bot.weixin.parser.util")
    package("wechat_ai_bot.weixin.parser.util.protocbuf")
    roomdata = types.ModuleType(
        "wechat_ai_bot.weixin.parser.util.protocbuf.roomdata_pb2"
    )
    roomdata.ChatRoomData = type("ChatRoomData", (), {})
    sys.modules[roomdata.__name__] = roomdata


try:
    plugin_module = importlib.import_module("wechat_group_stats_plugin.plugin")
except ModuleNotFoundError:
    # Root unit tests intentionally do not install the upstream GUI/RPA stack.
    # Avoid making the new scheduling coverage conditional on it.
    _install_minimal_upstream_stubs()
    sys.modules.pop("wechat_group_stats_plugin.plugin", None)
    plugin_module = importlib.import_module("wechat_group_stats_plugin.plugin")


GroupStatsCollectorPlugin = plugin_module.GroupStatsCollectorPlugin
MessageSnapshot = importlib.import_module(
    "wechat_group_stats_plugin.store"
).MessageSnapshot

ROOM_A = "room-a@chatroom"
ROOM_B = "room-b@chatroom"


def _snapshot(
    *,
    room: str = ROOM_A,
    created_at: int = 1000,
    content: str = "结果 @萌友小鹿机器人",
    local_type: int = 1,
) -> MessageSnapshot:
    return MessageSnapshot(
        room,
        "测试群",
        1,
        "score-message",
        local_type,
        1,
        "wxid_new",
        "新玩家",
        "新玩家",
        content,
        content,
        created_at,
    )


class PluginMemberRefreshTests(unittest.TestCase):
    def _plugin(self, *, sync_result: bool = True) -> GroupStatsCollectorPlugin:
        plugin = object.__new__(GroupStatsCollectorPlugin)
        plugin.bot = SimpleNamespace(
            database_service=SimpleNamespace(refresh_contact_snapshot=Mock())
        )
        plugin.logger = Mock()
        plugin._last_member_sync_by_room = {}
        plugin._last_live_member_sync_by_room = {}
        plugin._database_ready = Mock(return_value=True)
        plugin._sync_room = Mock(return_value=sync_result)
        return plugin

    def test_stale_score_candidate_refreshes_only_its_room_before_scoring(self) -> None:
        plugin = self._plugin()
        store = Mock()
        candidate = _snapshot(created_at=1000)

        with patch.object(plugin_module.time, "time", return_value=1001):
            self.assertTrue(plugin._refresh_scoring_room_if_stale(store, candidate))

        plugin._sync_room.assert_called_once_with(store, ROOM_A, require_live=True)
        plugin.bot.database_service.refresh_contact_snapshot.assert_called_once_with()
        self.assertEqual(plugin._last_live_member_sync_by_room, {ROOM_A: 1001})
        self.assertEqual(plugin._last_member_sync_by_room, {ROOM_A: 1001})

    def test_fresh_score_or_non_candidate_does_not_refresh(self) -> None:
        plugin = self._plugin()
        store = Mock()
        plugin._last_live_member_sync_by_room[ROOM_A] = 1001

        self.assertTrue(plugin._refresh_scoring_room_if_stale(store, _snapshot()))
        self.assertTrue(
            plugin._refresh_scoring_room_if_stale(
                store, _snapshot(content="普通聊天", created_at=1001)
            )
        )
        self.assertTrue(
            plugin._refresh_scoring_room_if_stale(
                store, _snapshot(local_type=3, created_at=1001)
            )
        )
        plugin._sync_room.assert_not_called()

    def test_same_second_snapshot_is_not_assumed_fresh(self) -> None:
        """Second-resolution timestamps require a strictly later roster."""
        plugin = self._plugin()
        store = Mock()
        plugin._last_live_member_sync_by_room[ROOM_A] = 1000

        with patch.object(plugin_module.time, "time", return_value=1001):
            self.assertTrue(plugin._refresh_scoring_room_if_stale(store, _snapshot()))

        plugin._sync_room.assert_called_once_with(store, ROOM_A, require_live=True)

    def test_candidate_filter_matches_supported_mentions(self) -> None:
        plugin = self._plugin()
        self.assertTrue(
            plugin._is_scoring_candidate(
                _snapshot(content="结果 @隐蔽之裤＃566925")
            )
        )
        self.assertTrue(
            plugin._is_scoring_candidate(_snapshot(content="结果 @萌友小鹿机器人"))
        )
        self.assertFalse(
            plugin._is_scoring_candidate(
                _snapshot(content="结果 @萌友小鹿机器人小号")
            )
        )

    def test_live_sync_clock_is_per_room(self) -> None:
        plugin = self._plugin()
        store = Mock()
        plugin._last_live_member_sync_by_room[ROOM_A] = 5000

        with patch.object(plugin_module.time, "time", return_value=1001):
            self.assertTrue(
                plugin._refresh_scoring_room_if_stale(
                    store, _snapshot(room=ROOM_B, created_at=1000)
                )
            )

        plugin._sync_room.assert_called_once_with(store, ROOM_B, require_live=True)
        self.assertEqual(plugin._last_live_member_sync_by_room[ROOM_A], 5000)
        self.assertEqual(plugin._last_live_member_sync_by_room[ROOM_B], 1001)

    def test_initial_periodic_sync_does_not_suppress_strict_score_preflight(self) -> None:
        """A startup/cache-capable roster pass is not proof of a live roster."""
        plugin = self._plugin()
        plugin.plugin_config = SimpleNamespace(member_refresh_seconds=300)
        plugin._target_room_usernames = Mock(return_value=[ROOM_A])
        store = Mock()

        with patch.object(plugin_module.time, "time", return_value=1000):
            plugin._refresh_members_if_due(store, force=True)

        plugin._sync_room.assert_called_once_with(store, ROOM_A)
        self.assertEqual(plugin._last_member_sync_by_room, {ROOM_A: 1000})
        self.assertEqual(plugin._last_live_member_sync_by_room, {})

        plugin._sync_room.reset_mock(return_value=True)
        plugin._sync_room.return_value = True
        with patch.object(plugin_module.time, "time", return_value=1002):
            self.assertTrue(
                plugin._refresh_scoring_room_if_stale(
                    store, _snapshot(created_at=1001)
                )
            )
        plugin._sync_room.assert_called_once_with(store, ROOM_A, require_live=True)
        self.assertEqual(plugin._last_live_member_sync_by_room, {ROOM_A: 1002})

    def test_failed_live_sync_does_not_advance_clock_and_is_retried(self) -> None:
        plugin = self._plugin(sync_result=False)
        store = Mock()
        candidate = _snapshot()

        with patch.object(plugin_module.time, "sleep"), patch.object(
            plugin_module.time, "time", return_value=1001
        ):
            self.assertFalse(plugin._refresh_scoring_room_if_stale(store, candidate))

        self.assertEqual(plugin._sync_room.call_count, 2)
        self.assertNotIn(ROOM_A, plugin._last_live_member_sync_by_room)
        self.assertNotIn(ROOM_A, plugin._last_member_sync_by_room)

        plugin._sync_room.reset_mock(return_value=True)
        plugin._sync_room.return_value = True
        with patch.object(plugin_module.time, "time", return_value=1002):
            self.assertTrue(plugin._refresh_scoring_room_if_stale(store, candidate))
        plugin._sync_room.assert_called_once_with(store, ROOM_A, require_live=True)
        self.assertEqual(plugin._last_live_member_sync_by_room[ROOM_A], 1002)

    def test_live_preflight_rejects_cached_roster_when_live_read_is_missing(self) -> None:
        """`require_live=True` must never silently use the startup cache."""
        plugin = object.__new__(GroupStatsCollectorPlugin)
        plugin.bot = SimpleNamespace(database_service=SimpleNamespace())
        plugin.logger = Mock()
        plugin._live_chat_room = Mock(return_value=None)
        plugin._current_chat_room = Mock(return_value=object())
        store = Mock()

        self.assertFalse(plugin._sync_room(store, ROOM_A, require_live=True))
        plugin._live_chat_room.assert_called_once_with(
            plugin.bot.database_service, ROOM_A
        )
        plugin._current_chat_room.assert_not_called()
        store.sync_group.assert_not_called()

    def test_native_relay_migration_scans_history_once_then_uses_overlap(self) -> None:
        plugin = object.__new__(GroupStatsCollectorPlugin)
        row = tuple([1, 2, 227633266737, 3, 4, 1000, *([0] * 12)])
        getter = Mock(return_value=[row])
        message = SimpleNamespace()
        plugin.bot = SimpleNamespace(
            database_service=SimpleNamespace(get_messages_by_username_types=getter),
            message_factory_service=SimpleNamespace(create_message=Mock(return_value=message)),
        )
        plugin.logger = Mock()
        plugin._target_room_usernames = Mock(return_value=[ROOM_A])
        relay_snapshot = SimpleNamespace(content="#接龙\n1. 玩家#1234")
        plugin._snapshot_message = Mock(return_value=relay_snapshot)
        plugin._store_message = Mock()
        store = Mock()
        store.get_meta.return_value = 0

        with patch.object(plugin_module.time, "time", return_value=2000):
            plugin._backfill_native_relays(store)

        getter.assert_called_once_with(
            ROOM_A,
            (227633266737,),
            start_timestamp=None,
            order="asc",
            limit=None,
        )
        plugin._store_message.assert_called_once_with(store, relay_snapshot)
        store.set_meta.assert_called_once_with(
            f"native_relay_backfill_at:{ROOM_A}", 2000
        )

        getter.reset_mock()
        store.get_meta.return_value = 5000
        with patch.object(plugin_module.time, "time", return_value=6000):
            plugin._backfill_native_relays(store)
        self.assertEqual(getter.call_args.kwargs["start_timestamp"], 1400)


class BatchEnrichmentCacheTests(unittest.TestCase):
    def _plugin(self) -> GroupStatsCollectorPlugin:
        plugin = object.__new__(GroupStatsCollectorPlugin)
        plugin.bot = SimpleNamespace(database_service=SimpleNamespace())
        plugin.logger = Mock()
        plugin._database_ready = Mock(return_value=True)
        plugin._live_room_members = Mock(
            return_value={"wxid_new": SimpleNamespace(displayName="群里的新玩家")}
        )
        plugin._live_contact = Mock(
            return_value=SimpleNamespace(nick_name="新玩家", display_name="")
        )
        return plugin

    def test_bulk_pass_reads_each_roster_and_contact_once(self) -> None:
        plugin = self._plugin()
        store = Mock()
        store.member_sender_details.return_value = None

        with plugin._batch_enrichment():
            enriched = [
                plugin._enrich_message_sender(store, _snapshot(created_at=1000 + index))
                for index in range(3)
            ]

        self.assertEqual(plugin._live_room_members.call_count, 1)
        # One sender contact plus one room contact for the display name.
        self.assertEqual(plugin._live_contact.call_count, 2)
        self.assertEqual(
            {item.sender_room_nickname for item in enriched}, {"群里的新玩家"},
        )
        self.assertIsNone(plugin._enrichment_cache)

    def test_live_messages_always_read_the_current_roster(self) -> None:
        plugin = self._plugin()
        plugin._enrichment_cache = None
        store = Mock()
        store.member_sender_details.return_value = None

        for index in range(2):
            plugin._enrich_message_sender(store, _snapshot(created_at=1000 + index))

        self.assertEqual(plugin._live_room_members.call_count, 2)


class CollectorWorkerResilienceTests(unittest.TestCase):
    def _plugin(self) -> GroupStatsCollectorPlugin:
        plugin = object.__new__(GroupStatsCollectorPlugin)
        plugin.plugin_config = SimpleNamespace(
            database_path=":memory:", recall_match_window_seconds=300,
        )
        plugin.logger = Mock()
        plugin._stop = plugin_module.threading.Event()
        plugin._queue = plugin_module.queue.Queue()
        plugin._last_heartbeat = 0.0
        plugin._initialize_retry_at = 0.0
        return plugin

    def test_maintenance_errors_do_not_end_the_only_writer_thread(self) -> None:
        plugin = self._plugin()
        store = Mock()
        maintenance_calls = 0

        def failing_reconcile(_store) -> None:
            nonlocal maintenance_calls
            maintenance_calls += 1
            if maintenance_calls >= 3:
                plugin._stop.set()
            raise RuntimeError("transient WeChat database read error")

        plugin._initialize_if_ready = Mock()
        plugin._refresh_members_if_due = Mock()
        plugin._reconcile_recalls_if_due = Mock(side_effect=failing_reconcile)
        plugin._process_recall_reconcile_requests = Mock()
        plugin._reconcile_senders_if_due = Mock()
        plugin._queue.put(_snapshot())
        plugin._refresh_scoring_room_if_stale = Mock()
        plugin._store_message = Mock()
        plugin._queue_member_query_if_needed = Mock()

        with patch.object(plugin_module, "CollectorStore", return_value=store):
            plugin._worker_loop()

        self.assertEqual(maintenance_calls, 3)
        plugin._store_message.assert_called_once()
        # Later steps in the same pass still ran after the failing one.
        self.assertEqual(plugin._process_recall_reconcile_requests.call_count, 3)
        self.assertEqual(plugin._reconcile_senders_if_due.call_count, 3)
        store.close.assert_called_once_with()

    def test_failed_initialization_is_retried_after_backoff(self) -> None:
        plugin = self._plugin()
        store = Mock()
        plugin._initialize_if_ready = Mock(side_effect=RuntimeError("backfill failed"))
        plugin._run_maintenance = Mock(side_effect=lambda *_args, **_kwargs: plugin._stop.set())

        with patch.object(plugin_module, "CollectorStore", return_value=store), patch.object(
            plugin_module.time, "time", return_value=1000.0,
        ):
            plugin._worker_loop()

        plugin._initialize_if_ready.assert_called_once_with(store)
        self.assertEqual(
            plugin._initialize_retry_at,
            1000.0 + plugin_module.INITIALIZE_RETRY_SECONDS,
        )
        store.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
