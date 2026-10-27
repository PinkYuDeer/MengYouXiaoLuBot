from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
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

    def test_meta_claim_is_at_most_once(self):
        self.assertTrue(self.store.claim_meta_once("query:1", {"status": "queued"}))
        self.assertFalse(self.store.claim_meta_once("query:1", {"status": "queued"}))

    def test_group_display_name_is_updated_for_stable_room_id(self):
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群（新群名）", "owner", 500, 1010),
            [MemberSnapshot(ROOM, "wxid_alice", "群昵称Alice", "Alice", "", "", "", 0)],
        )

        row = self.store.connection.execute(
            "select display_name from groups where room_username=?",
            (ROOM,),
        ).fetchone()
        self.assertEqual(row["display_name"], "测试群（新群名）")

    def test_member_departure_requires_two_consecutive_missing_snapshots(self):
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1010),
            [],
        )
        first = self.store.connection.execute(
            """
            select active, missing_since_at, missing_sync_count, left_at
            from group_members where room_username=? and member_username=?
            """,
            (ROOM, "wxid_alice"),
        ).fetchone()
        self.assertEqual(tuple(first), (1, 1010, 1, None))
        self.assertEqual(
            self.store.connection.execute(
                "select count(*) from member_events where event_type='left'"
            ).fetchone()[0],
            0,
        )

        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1020),
            [],
        )

        confirmed = self.store.connection.execute(
            """
            select active, missing_since_at, missing_sync_count, left_at
            from group_members where room_username=? and member_username=?
            """,
            (ROOM, "wxid_alice"),
        ).fetchone()
        self.assertEqual(tuple(confirmed), (0, 1010, 2, 1010))
        event = self.store.connection.execute(
            """
            select event_type, occurred_at, detected_at, last_seen_at, source
            from member_events where member_username='wxid_alice'
            """
        ).fetchone()
        self.assertEqual(tuple(event), ("left", 1010, 1020, 1000, "roster_diff"))

    def test_transient_member_list_gap_does_not_create_departure(self):
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1010),
            [],
        )
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1020),
            [MemberSnapshot(ROOM, "wxid_alice", "群昵称Alice", "Alice", "", "", "", 0)],
        )

        row = self.store.connection.execute(
            """
            select active, missing_since_at, missing_sync_count, left_at
            from group_members where member_username='wxid_alice'
            """
        ).fetchone()
        self.assertEqual(tuple(row), (1, None, 0, None))
        self.assertEqual(
            self.store.connection.execute(
                "select count(*) from member_events"
            ).fetchone()[0],
            0,
        )

    def test_new_member_and_rejoin_are_recorded(self):
        bob = MemberSnapshot(ROOM, "wxid_bob", "群昵称Bob", "Bob", "", "", "", 0)
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1010),
            [
                MemberSnapshot(ROOM, "wxid_alice", "群昵称Alice", "Alice", "", "", "", 0),
                bob,
            ],
        )
        joined = self.store.connection.execute(
            "select event_type from member_events where member_username='wxid_bob'"
        ).fetchone()
        self.assertEqual(joined["event_type"], "joined")

        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1020),
            [MemberSnapshot(ROOM, "wxid_alice", "群昵称Alice", "Alice", "", "", "", 0)],
        )
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1030),
            [MemberSnapshot(ROOM, "wxid_alice", "群昵称Alice", "Alice", "", "", "", 0)],
        )
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1040),
            [
                MemberSnapshot(ROOM, "wxid_alice", "群昵称Alice", "Alice", "", "", "", 0),
                bob,
            ],
        )

        events = [
            row["event_type"]
            for row in self.store.connection.execute(
                """
                select event_type from member_events
                where member_username='wxid_bob' order by occurred_at
                """
            )
        ]
        self.assertEqual(events, ["joined", "left", "rejoined"])
        current = self.store.connection.execute(
            "select active, left_at from group_members where member_username='wxid_bob'"
        ).fetchone()
        self.assertEqual(tuple(current), (1, None))

    def test_schema_migration_does_not_duplicate_native_member_events(self):
        bob = MemberSnapshot(ROOM, "wxid_bob", "群昵称Bob", "Bob", "", "", "", 0)
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1010),
            [
                MemberSnapshot(ROOM, "wxid_alice", "群昵称Alice", "Alice", "", "", "", 0),
                bob,
            ],
        )
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1020),
            [bob],
        )
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1030),
            [bob],
        )
        database = self.store.path
        self.store.close()
        self.store = CollectorStore(database)

        events = [
            tuple(row)
            for row in self.store.connection.execute(
                """
                select member_username, event_type, source
                from member_events order by occurred_at, member_username
                """
            )
        ]
        self.assertEqual(
            events,
            [
                ("wxid_bob", "joined", "roster_diff"),
                ("wxid_alice", "left", "roster_diff"),
            ],
        )

    def test_real_nickname_change_is_recorded(self):
        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1010),
            [MemberSnapshot(ROOM, "wxid_alice", "新群昵称Alice", "Alice", "", "", "", 0)],
        )

        event = self.store.connection.execute(
            """
            select event_type, previous_room_nickname, room_nickname
            from member_events where member_username='wxid_alice'
            """
        ).fetchone()
        self.assertEqual(tuple(event), ("renamed", "群昵称Alice", "新群昵称Alice"))

    def test_stale_blank_replay_cannot_erase_resolved_sender(self):
        resolved = MessageSnapshot(
            ROOM,
            "测试群",
            1,
            "sender-stable",
            1,
            1000,
            "wxid_alice",
            "群昵称Alice",
            "Alice",
            "正文",
            "wxid_alice:\n正文",
            1000,
            True,
        )
        self.store.upsert_message(resolved)
        self.store.upsert_message(
            MessageSnapshot(
                ROOM,
                "测试群",
                1,
                "sender-stable",
                1,
                1000,
                "",
                "",
                "",
                "正文",
                "wxid_alice:\n正文",
                1000,
            )
        )

        row = self.store.connection.execute(
            """
            select sender_username, sender_room_nickname,
                   sender_global_nickname, sender_room_nickname_is_explicit
            from messages where message_key = 'sender-stable'
            """
        ).fetchone()
        self.assertEqual(row["sender_username"], "wxid_alice")
        self.assertEqual(row["sender_room_nickname"], "群昵称Alice")
        self.assertEqual(row["sender_global_nickname"], "Alice")
        self.assertEqual(row["sender_room_nickname_is_explicit"], 1)

    def test_self_sent_marker_is_persisted_and_updated(self):
        message = MessageSnapshot(
            ROOM, "测试群", 20, "self-sent", 1, 1020,
            "wxid_robot", "小鹿", "小鹿", "发送测试", "发送测试", 1020,
            is_self_sent=True,
        )
        self.store.upsert_message(message)

        row = self.store.connection.execute(
            "select is_self_sent from messages where message_key = 'self-sent'"
        ).fetchone()
        self.assertEqual(row["is_self_sent"], 1)

    def test_incomplete_sender_rows_are_available_for_reconciliation(self):
        self.store.upsert_message(
            MessageSnapshot(
                ROOM,
                "测试群",
                2,
                "missing-sender",
                1,
                1001,
                "",
                "",
                "",
                "正文",
                "wxid_alice:\n正文",
                1001,
            )
        )

        snapshots = self.store.incomplete_sender_snapshots()

        self.assertEqual([item.message_key for item in snapshots], ["missing-sender"])
        self.assertEqual(snapshots[0].raw_content, "wxid_alice:\n正文")
        self.assertEqual(
            self.store.member_sender_details(ROOM, "wxid_alice"),
            ("群昵称Alice", "Alice"),
        )

    def test_sender_reconciliation_preserves_self_sent_marker(self):
        self.store.upsert_message(
            MessageSnapshot(
                ROOM, "测试群", 21, "self-sent-incomplete", 1, 1021,
                "wxid_robot", "", "", "发送测试", "发送测试", 1021,
                is_self_sent=True,
            )
        )

        snapshots = self.store.incomplete_sender_snapshots()
        self.assertEqual(len(snapshots), 1)
        repaired = replace(
            snapshots[0],
            sender_room_nickname="小鹿",
            sender_global_nickname="小鹿",
        )
        self.store.upsert_message(repaired)

        row = self.store.connection.execute(
            """
            select sender_room_nickname, is_self_sent from messages
            where message_key = 'self-sent-incomplete'
            """
        ).fetchone()
        self.assertEqual(row["sender_room_nickname"], "小鹿")
        self.assertEqual(row["is_self_sent"], 1)
        self.assertEqual(self.store.incomplete_sender_snapshots(), [])

    def test_member_sync_upgrades_a_fallback_name_to_explicit_room_nickname(self):
        self.store.upsert_message(
            MessageSnapshot(
                ROOM,
                "测试群",
                3,
                "fallback-name",
                1,
                1002,
                "wxid_new",
                "New User",
                "New User",
                "正文",
                "wxid_new:\n正文",
                1002,
                False,
            )
        )

        self.store.sync_group(
            GroupSnapshot(ROOM, "测试群", "owner", 500, 1100),
            [
                MemberSnapshot(
                    ROOM,
                    "wxid_new",
                    "新玩家#51234",
                    "New User",
                    "",
                    "",
                    "",
                    0,
                )
            ],
        )

        row = self.store.connection.execute(
            """
            select sender_room_nickname, sender_room_nickname_is_explicit
            from messages where message_key = 'fallback-name'
            """
        ).fetchone()
        self.assertEqual(row["sender_room_nickname"], "新玩家#51234")
        self.assertEqual(row["sender_room_nickname_is_explicit"], 1)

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

    def test_in_place_recall_preserves_original_text_and_invalidates_exact_message(self):
        self.store.upsert_message(
            MessageSnapshot(
                ROOM, "测试群", 3, "server-3", 1, 3000,
                "wxid_alice", "群昵称Alice", "Alice", "积分原文", "积分原文", 3000,
            )
        )
        result = self.store.record_recall(
            RecallSnapshot(
                ROOM, "server-3", "server-3", 3, "群昵称Alice",
                '"群昵称Alice" 撤回了一条消息', (),
                '<sysmsg type="revokemsg"><content>"群昵称Alice" 撤回了一条消息</content></sysmsg>',
                3010,
            ),
            exact_message_key="server-3",
        )

        self.assertIsNotNone(result)
        self.assertEqual(result["matched_message_key"], "server-3")
        self.assertEqual(result["match_method"], "in_place_rewrite")
        self.assertEqual(result["match_confidence"], "exact")
        row = self.store.connection.execute(
            "select local_type, content, is_valid, invalid_reason from messages where message_key='server-3'"
        ).fetchone()
        self.assertEqual(row["local_type"], 1)
        self.assertEqual(row["content"], "积分原文")
        self.assertEqual(row["is_valid"], 0)
        self.assertEqual(row["invalid_reason"], "recalled")
        event = self.store.connection.execute(
            "select matched_message_key, match_method, match_confidence from recall_events where event_key='server-3'"
        ).fetchone()
        self.assertEqual(event["matched_message_key"], "server-3")
        self.assertEqual(event["match_method"], "in_place_rewrite")
        self.assertEqual(event["match_confidence"], "exact")

    def test_valid_scoring_server_ids_only_returns_live_score_candidates(self):
        for local_id, server_id, content, is_valid in (
            (4, "score-live", "结果 @隐蔽之裤#566925", 1),
            (5, "chat-live", "普通聊天", 1),
            (6, "score-recalled", "结果 @隐蔽之裤#566925", 0),
            (7, "new-bot-live", "结果 @萌友小鹿机器人", 1),
            (8, "new-bot-recalled", "结果 @萌友小鹿机器人", 0),
        ):
            self.store.upsert_message(
                MessageSnapshot(
                    ROOM, "测试群", local_id, server_id, 1, local_id,
                    "wxid_alice", "群昵称Alice", "Alice", content, content, local_id,
                )
            )
            if not is_valid:
                self.store.connection.execute(
                    "update messages set is_valid=0, invalid_reason='recalled' where message_key=?",
                    (server_id,),
                )
        self.store.connection.commit()

        self.assertEqual(self.store.valid_scoring_server_ids(ROOM), ("new-bot-live", "score-live"))
        self.assertEqual(self.store.valid_scoring_server_ids(ROOM, marker="566925"), ("score-live",))
        self.assertEqual(
            self.store.valid_scoring_server_ids(ROOM, created_after=5),
            ("new-bot-live",),
        )
        self.assertEqual(
            self.store.valid_scoring_server_ids(ROOM, created_before=7),
            ("score-live",),
        )
        self.assertEqual(
            self.store.valid_scoring_server_ids(ROOM, limit=1),
            ("new-bot-live",),
        )
        self.assertEqual(
            self.store.valid_scoring_server_ids(ROOM, limit=None),
            ("new-bot-live", "score-live"),
        )

    def test_recall_reconcile_request_lifecycle(self):
        # The host-written queue lives outside the collector database.
        self.assertIsNone(self.store.connection.execute(
            "select 1 from sqlite_master where name='recall_reconcile_requests'"
        ).fetchone())
        self.assertEqual(
            Path(self.store.request_connection.execute(
                "pragma database_list"
            ).fetchone()["file"]).name,
            "recall_reconcile_requests.db",
        )
        self.store.request_connection.execute(
            """
            insert into recall_reconcile_requests (
                request_id, room_username, start_at, end_at, requested_at
            ) values ('request-1', ?, 100, 200, 300)
            """,
            (ROOM,),
        )
        self.store.request_connection.commit()

        pending = self.store.pending_recall_reconcile_requests()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["request_id"], "request-1")

        self.store.finish_recall_reconcile_request(
            "request-1",
            checked_count=8,
            changed_count=1,
        )

        self.assertEqual(self.store.pending_recall_reconcile_requests(), ())
        row = self.store.request_connection.execute(
            """
            select status, checked_count, changed_count, error
            from recall_reconcile_requests where request_id = 'request-1'
            """
        ).fetchone()
        self.assertEqual(dict(row), {
            "status": "completed",
            "checked_count": 8,
            "changed_count": 1,
            "error": "",
        })

    def test_unmatched_recall_event_can_be_upgraded_by_in_place_reconciliation(self):
        recall = RecallSnapshot(
            ROOM, "late-server", "late-server", 7, "群昵称Alice",
            '"群昵称Alice" 撤回了一条消息', (), "<sysmsg />", 7010,
        )
        first = self.store.record_recall(recall)
        self.assertEqual(first["match_confidence"], "unmatched")
        self.store.record_recall(replace(
            recall, event_key="other-unmatched", event_server_id="other-unmatched",
        ))
        cursor = self.store.connection.execute(
            "select max(rowid) from recall_events"
        ).fetchone()[0]
        self.store.upsert_message(
            MessageSnapshot(
                ROOM, "测试群", 7, "late-server", 1, 7000,
                "wxid_alice", "群昵称Alice", "Alice", "迟到原文", "迟到原文", 7000,
            )
        )

        upgraded = self.store.record_recall(recall, exact_message_key="late-server")

        self.assertEqual(upgraded["changed"], "1")
        self.assertEqual(upgraded["matched_message_key"], "late-server")
        self.assertEqual(upgraded["match_method"], "in_place_rewrite")
        event = self.store.connection.execute(
            "select rowid, matched_message_key, match_method, match_confidence from recall_events where event_key='late-server'"
        ).fetchone()
        self.assertEqual(event["matched_message_key"], "late-server")
        self.assertEqual(event["match_confidence"], "exact")
        # A realtime reader that already passed the unmatched row sees it again.
        self.assertGreater(event["rowid"], cursor)
        self.assertEqual(
            self.store.connection.execute(
                "select count(*) from recall_events where event_key='late-server'"
            ).fetchone()[0],
            1,
        )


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
