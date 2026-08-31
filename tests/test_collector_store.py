from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from wechat_group_stats_plugin.revoke import parse_recall
from wechat_group_stats_plugin.store import (
    CollectorStore,
    GroupSnapshot,
    MemberSnapshot,
    MessageSnapshot,
    RecallSnapshot,
)


ROOM = "room@chatroom"
class CollectorStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = CollectorStore(Path(self.temp.name) / "stats.db")
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1000),
            [MemberSnapshot(ROOM, "wxid_alice", "群昵称Alice", "Alice", "", "", "", 0)],
        )

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_group_nickname_is_persisted(self):
        row = self.store.connection.execute(
            "select room_nickname from group_members where room_username=? and member_username=?",
            (ROOM, "wxid_alice"),
        ).fetchone()
        self.assertEqual(row["room_nickname"], "群昵称Alice")

    def test_recall_invalidates_latest_message_by_unique_actor(self):
        self.store.upsert_message(
            MessageSnapshot(
                ROOM, "测试群", 1, "server-1", 1, 1000,
                "wxid_alice", "群昵称Alice", "Alice", "待撤回", "待撤回", 1000,
            )
        )
        result = self.store.record_recall(
            RecallSnapshot(
                ROOM, "recall-1", "recall-1", 2, "群昵称Alice",
                '"群昵称Alice" 撤回了一条消息', (), "<sysmsg />", 1010,
            )
        )
        self.assertEqual(result["matched_message_key"], "server-1")
        row = self.store.connection.execute(
            "select is_valid, invalid_reason from messages where message_key='server-1'"
        ).fetchone()
        self.assertEqual(row["is_valid"], 0)
        self.assertEqual(row["invalid_reason"], "recalled")

    def test_exact_server_id_has_exact_confidence(self):
        self.store.upsert_message(
            MessageSnapshot(
                ROOM, "测试群", 1, "server-2", 1, 1000,
                "wxid_alice", "群昵称Alice", "Alice", "待撤回", "待撤回", 1000,
            )
        )
        result = self.store.record_recall(
            RecallSnapshot(
                ROOM, "recall-2", "recall-2", 2, "", "撤回了一条消息",
                ("server-2",), "<sysmsg />", 1010,
            )
        )
        self.assertEqual(result["match_confidence"], "exact")


class RevokeParserTest(unittest.TestCase):
    def test_parse_recall(self):
        parsed = parse_recall(
            '<sysmsg type="revokemsg"><revokemsg><newmsgid>123</newmsgid>'
            '<content>"群昵称Alice" 撤回了一条消息</content></revokemsg></sysmsg>'
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.actor_display_name, "群昵称Alice")
        self.assertEqual(parsed.target_server_ids, ("123",))

    def test_non_recall_is_ignored(self):
        self.assertIsNone(parse_recall('<sysmsg type="pat"><pat /></sysmsg>'))

    def test_parse_factory_json_recall(self):
        parsed = parse_recall(
            '{"sysmsg":{"@type":"revokemsg","revokemsg":'
            '{"content":"\\\"群昵称Alice\\\" 撤回了一条消息","revoketime":"0"}}}'
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.actor_display_name, "群昵称Alice")


if __name__ == "__main__":
    unittest.main()
