from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from wechat_group_stats.realtime import (
    RealtimeEvent,
    _event_anomalies,
    _ensure_configured_leaderboard_snapshots,
    _enqueue_due_season_cutover,
    _feedback_text_digest,
    _feedback_text_digests,
    _nonrepeating_pool_choice,
    _new_state,
    _message_state_key,
    _recall_template_key,
    _realtime_name,
    _room_acks,
    _send_anomalies,
    _send_text_attempt,
    completion_message,
    due_scheduled_messages,
    enqueue_events,
    handle_manual_void,
    load_realtime_messages,
    load_state,
    parse_pinned_update,
    parse_random_pool_update,
    publish_day,
    read_new_events,
    send_completion_feedback,
    send_due_scheduled_messages,
    send_immediate_feedback,
    send_room_ack,
    update_pinned_content,
    update_random_pool,
    verify_feedback_deliveries,
    write_day_snapshot,
)
from wechat_group_stats.rooms import RoomRow
from wechat_group_stats import realtime
from wechat_group_stats.points import load_score_invalidations


ROOM = "123456789@chatroom"
NOTICE_ROOM = "987654321@chatroom"


class RealtimeSeasonCutoverTests(unittest.TestCase):
    def test_predeclares_single_and_doubles_query_namespaces_without_overwrite(self) -> None:
        state = _new_state()
        state["leaderboard_snapshots"]["S3"] = {"保留#1234": {"points": 1}}
        seasons = (
            realtime.online_points.Season(
                "S3", date(2026, 8, 3), date(2026, 9, 20), date(2026, 8, 31), (),
            ),
            realtime.online_points.Season(
                "S4", date(2026, 9, 21), date(2026, 10, 25), date(2026, 9, 21), (),
            ),
        )

        with mock.patch.object(realtime.online_points, "load_seasons", return_value=seasons):
            added = _ensure_configured_leaderboard_snapshots(state)

        self.assertEqual(added, ("doubles:S3", "S4", "doubles:S4"))
        self.assertEqual(
            state["leaderboard_snapshots"]["S3"],
            {"保留#1234": {"points": 1}},
        )
        self.assertEqual(state["leaderboard_snapshots"]["S4"], {})
        self.assertEqual(state["leaderboard_snapshots"]["doubles:S4"], {})

    def test_midnight_cutover_queues_previous_day_once(self) -> None:
        state = _new_state()
        seasons = (
            realtime.online_points.Season(
                "S3", date(2026, 8, 3), date(2026, 9, 20), date(2026, 8, 31), (),
            ),
            realtime.online_points.Season(
                "S4", date(2026, 9, 21), date(2026, 10, 25), date(2026, 9, 21), (),
            ),
        )
        now_at = datetime(2026, 9, 21, 0, 0, 1, tzinfo=ZoneInfo("Asia/Shanghai"))

        with mock.patch.object(realtime.online_points, "load_seasons", return_value=seasons):
            first = _enqueue_due_season_cutover(state, now_at, settle_seconds=60)
            second = _enqueue_due_season_cutover(state, now_at, settle_seconds=60)

        self.assertEqual(first, "S4")
        self.assertIsNone(second)
        batch = state["pending"]["2026-09-20\0"]
        self.assertEqual(batch["day"], "2026-09-20")
        self.assertEqual(batch["due_at"], int(now_at.timestamp()) + 60)
        self.assertEqual(batch["events"][0]["message_key"], "season-cutover:S4")
        self.assertEqual(
            state["season_cutovers"]["S4"]["source_day"],
            "2026-09-20",
        )


class RealtimeMirrorCacheTests(unittest.TestCase):
    """The bounded source-mirror check must never outlive a collector restart."""

    def setUp(self) -> None:
        realtime._DEEP_MIRROR_CHECKS.clear()
        self.database = Path("group_stats.db")
        self.rooms = ("first@chatroom", "second@chatroom")

    def tearDown(self) -> None:
        realtime._DEEP_MIRROR_CHECKS.clear()

    def test_rpa_recovery_request_is_written_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "recover"
            realtime._request_rpa_recovery(marker)
            self.assertTrue(marker.is_file())
            self.assertGreater(int(marker.read_text(encoding="ascii")), 0)
            self.assertEqual(list(marker.parent.glob(".*.tmp")), [])

    def test_changed_collector_epoch_invalidates_valid_ttl_entry(self) -> None:
        realtime._record_deep_mirror_check(
            self.database,
            self.rooms,
            epoch=("bot-start-1", "collector-start-1"),
            now=100,
        )

        self.assertFalse(realtime._needs_deep_mirror_check(
            self.database,
            tuple(reversed(self.rooms)),
            epoch=("bot-start-1", "collector-start-1"),
            now=101,
        ))
        self.assertTrue(realtime._needs_deep_mirror_check(
            self.database,
            self.rooms,
            epoch=("bot-start-2", "collector-start-2"),
            now=101,
        ))

    def test_missing_restart_epoch_is_fail_closed(self) -> None:
        # A full check without a durable epoch cannot safely establish a TTL;
        # every subsequent batch must compare the source mirror again.
        realtime._record_deep_mirror_check(
            self.database,
            self.rooms,
            epoch=None,
            now=100,
        )
        self.assertTrue(realtime._needs_deep_mirror_check(
            self.database,
            self.rooms,
            epoch=None,
            now=101,
        ))

        realtime._record_deep_mirror_check(
            self.database,
            self.rooms,
            epoch=("bot-start-1",),
            now=100,
        )
        self.assertTrue(realtime._needs_deep_mirror_check(
            self.database,
            self.rooms,
            epoch=None,
            now=101,
        ))


class RealtimeResumeTests(unittest.TestCase):
    def test_collector_backfill_marker_must_belong_to_current_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "stats.db"
            connection = sqlite3.connect(database)
            connection.executescript(
                """
                create table collector_meta (key text primary key, value text);
                insert into collector_meta values ('collector_started_at', '200');
                insert into collector_meta values ('collector_database_ready', '1');
                insert into collector_meta values ('backfill_completed_at', '199');
                """
            )
            connection.close()

            self.assertFalse(realtime._collector_backfill_complete(database))
            connection = sqlite3.connect(database)
            connection.execute(
                "update collector_meta set value='200' where key='backfill_completed_at'"
            )
            connection.commit()
            connection.close()
            self.assertTrue(realtime._collector_backfill_complete(database))

    def test_resume_keeps_only_scoring_events_and_expires_interactive_retry(self) -> None:
        state = _new_state(message_rowid=10, recall_rowid=3)
        state["feedback_attempts"] = {
            "old-query": {"status": "sent"},
            "score-result": {"status": "sent"},
        }
        state["feedback_delivery"] = {
            "old-query": {
                "status": "pending",
                "delivery_kind": "interactive",
                "resume_after_restart": False,
            },
            "score-result": {
                "status": "pending",
                "delivery_kind": "score_result",
                "resume_after_restart": True,
            },
        }
        events = [
            RealtimeEvent("bot_summary", ROOM, "query", 100),
            RealtimeEvent("bot_car_invite", ROOM, "car", 101),
            RealtimeEvent("message", ROOM, "score", 102),
            RealtimeEvent("recall", ROOM, "score", 103),
            RealtimeEvent("manual_void", ROOM, "older-score", 104),
        ]

        result = realtime._resume_from_collector_snapshot(
            state,
            events,
            message_cursor=25,
            recall_cursor=8,
            now=200,
            settle_seconds=30,
        )

        self.assertEqual(result, {
            "observed": 5,
            "scoring": 3,
            "expired_commands": 2,
            "expired_deliveries": 1,
        })
        self.assertEqual(state["message_rowid"], 25)
        self.assertEqual(state["recall_rowid"], 8)
        pending_events = [
            row
            for batch in state["pending"].values()
            for row in batch["events"]
        ]
        self.assertEqual(
            {(row["kind"], row["message_key"]) for row in pending_events},
            {("message", "score"), ("recall", "score"),
             ("manual_void", "older-score")},
        )
        self.assertEqual(
            state["feedback_delivery"]["old-query"]["status"],
            "expired_on_resume",
        )
        self.assertEqual(
            state["feedback_attempts"]["old-query"]["status"],
            "expired_on_resume",
        )
        self.assertEqual(state["feedback_delivery"]["score-result"]["status"], "pending")


class RealtimeEventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            create table messages (
                room_username text, message_key text, created_at integer,
                local_type integer, content text, raw_content text
            );
            create table recall_events (
                room_username text, matched_message_key text,
                occurred_at integer
            );
            """
        )

    def tearDown(self) -> None:
        self.connection.close()

    def test_realtime_publish_keeps_synchronous_reconcile(self) -> None:
        class SeasonStub:
            name = "S3"

        def publish_points(args, *, day_result_callback, leaderboard_result_callback, performance_result_callback):
            self.assertTrue(args.local_authoritative)
            self.assertFalse(hasattr(args, "skip_reconcile"))
            day_result_callback(date(2026, 9, 9), [])
            leaderboard_result_callback(SeasonStub(), {
                "玩家#1234": realtime.online_points.PointTotals(24, 15, 24, 5),
            })
            performance_result_callback(SeasonStub(), {
                "玩家#1234": realtime.online_points.SeasonPerformance(
                    games=5, ranked_games=5, wins=3, championships=1,
                    longest_win_streak=2, longest_championship_streak=1,
                ),
            })
            return {"season": "S3"}

        def publish_captains(_args, *, precomputed_day_results, reconcile):
            # A single-mode realtime pass cannot safely replace the shared
            # captain day sheet after doubles were added to that board.
            self.assertIsNone(precomputed_day_results)
            self.assertFalse(reconcile)
            return {"ok": True}

        with mock.patch(
            "wechat_group_stats.realtime.online_points.run", side_effect=publish_points,
        ), mock.patch(
            "wechat_group_stats.realtime.online_points._load_captain_config",
            return_value=("https://example.invalid/captains", Path("captains.xlsx")),
        ), mock.patch(
            "wechat_group_stats.realtime.captain_points.run", side_effect=publish_captains,
        ), mock.patch(
            "wechat_group_stats.realtime.write_day_snapshot",
            return_value=(Path("snapshot.json"), {"input_digest": "test"}),
        ):
            result, captains, _, boards, _, _ = publish_day(
                "2026-09-09",
                trust=True,
                online_config=Path("online.json"),
                database=Path("messages.db"),
                realtime_url="https://example.invalid/points",
                realtime_output=Path("points.xlsx"),
            )
        self.assertEqual(result, {"season": "S3"})
        self.assertEqual(captains, {"ok": True})
        player = boards["S3"]["玩家#1234"]
        self.assertEqual(player["games"], 15)
        self.assertEqual(player["performance"]["games"], 5)
        self.assertEqual(realtime._query_performance_lines(player), [
            "胜率：60.0%", "夺冠率：20.0%",
        ])

    def test_realtime_doubles_publish_rebuilds_shared_captain_board(self) -> None:
        class SeasonStub:
            name = "S3"

        captured = [{"room_username": "doubles@chatroom", "car_table": []}]

        def publish_doubles(_args, *, day_result_callback, leaderboard_result_callback, performance_result_callback):
            day_result_callback(date(2026, 9, 9), captured)
            leaderboard_result_callback(SeasonStub(), {
                "玩家#1234": realtime.online_points.PointTotals(24, 4, 24, 4),
            })
            performance_result_callback(SeasonStub(), {
                "玩家#1234": realtime.online_points.SeasonPerformance(
                    games=4, ranked_games=4, wins=3, championships=2,
                    longest_win_streak=3, longest_championship_streak=2,
                ),
            })
            return {"season": "S3"}

        def publish_captains(args, *, precomputed_day_results, reconcile):
            self.assertTrue(args.local_authoritative)
            # The actual configured board has both modes, so a doubles-only
            # pass must rebuild all rooms rather than drop that day's singles.
            self.assertIsNone(precomputed_day_results)
            self.assertFalse(reconcile)
            return {"ok": "doubles"}

        with mock.patch(
            "wechat_group_stats.realtime.doubles_points.run", side_effect=publish_doubles,
        ), mock.patch(
            "wechat_group_stats.realtime.online_points._load_captain_config",
            return_value=("https://example.invalid/captains", Path("captains.xlsx")),
        ), mock.patch(
            "wechat_group_stats.realtime.captain_points.run", side_effect=publish_captains,
        ), mock.patch(
            "wechat_group_stats.realtime.load_room_table",
            return_value=(
                RoomRow("单打群", "2", "single@chatroom", "single"),
                RoomRow("双打群", "3", "doubles@chatroom", "doubles"),
            ),
        ), mock.patch(
            "wechat_group_stats.realtime.write_day_snapshot",
            return_value=(Path("snapshot.json"), {"input_digest": "test"}),
        ):
            result, captains, results, boards, _, _ = publish_day(
                "2026-09-09",
                trust=True,
                online_config=Path("online.json"),
                database=Path("messages.db"),
                realtime_url="https://example.invalid/points",
                realtime_output=Path("points.xlsx"),
                profiles=("doubles",),
            )

        self.assertEqual(result["profiles"]["doubles"]["season"], "S3")
        self.assertEqual(captains, {"ok": "doubles"})
        self.assertEqual(results, captured)
        self.assertNotIn("S3", boards)
        player = boards["doubles:S3"]["玩家#1234"]
        self.assertEqual(realtime._query_performance_lines(player), [
            "胜率：75.0%", "夺冠率：50.0%",
        ])

    def test_publish_phase_falls_back_to_offline_build_after_daily_quota(self) -> None:
        reset_at = int(datetime(
            2026, 9, 22, 8, 0, 5, tzinfo=ZoneInfo("Asia/Shanghai")
        ).timestamp())
        publication = (
            {"season": "S4"},
            {"ok": True},
            [],
            {"S4": {}},
            Path("snapshot.json"),
            {"input_digest": "digest"},
        )
        with mock.patch.object(
            realtime, "realtime_target",
            return_value=("https://example.invalid/points", Path("points.xlsx")),
        ), mock.patch.object(
            realtime, "publishing_lock", return_value=nullcontext(),
        ), mock.patch.object(
            realtime, "load_room_table",
            return_value=(RoomRow("测试群", "2", ROOM, "single"),),
        ), mock.patch.object(
            realtime, "require_live_collector", new=mock.AsyncMock(return_value="epoch"),
        ), mock.patch.object(
            realtime, "_needs_deep_mirror_check", return_value=False,
        ), mock.patch.object(
            realtime,
            "publish_day",
            side_effect=(
                realtime.online_points.KdocsError(
                    "今日调用次数已达上限，将于 2026-09-22 08:00:00 恢复"
                ),
                publication,
            ),
        ) as publish:
            artifacts = realtime._publish_phase(
                "2026-09-21",
                trust=True,
                online_config=Path("online.json"),
                database=Path("messages.db"),
            )

        self.assertEqual(artifacts.cloud_deferred_until, reset_at)
        self.assertFalse(publish.call_args_list[0].kwargs["local_only"])
        self.assertTrue(publish.call_args_list[1].kwargs["local_only"])

    def test_publish_phase_falls_back_to_offline_build_after_auth_401(self) -> None:
        now = int(datetime(
            2026, 9, 22, 11, 40, tzinfo=ZoneInfo("Asia/Shanghai")
        ).timestamp())
        publication = (
            {"season": "S4"}, {"ok": True}, [], {"S4": {}},
            Path("snapshot.json"), {"input_digest": "digest"},
        )
        error = realtime.online_points.KdocsError(
            '金山文档调用失败（drive.get-file-info）：Error: HTTP 401: '
            '{"code":401,"message":"Unauthorized"}'
        )
        self.assertEqual(realtime._kdocs_auth_retry_at(error, now=now), now + 600)
        self.assertEqual(realtime._kdocs_auth_retry_at(ValueError(str(error)), now=now), 0)
        with mock.patch.object(
            realtime, "realtime_target",
            return_value=("https://example.invalid/points", Path("points.xlsx")),
        ), mock.patch.object(
            realtime, "publishing_lock", return_value=nullcontext(),
        ), mock.patch.object(
            realtime, "load_room_table",
            return_value=(RoomRow("测试群", "2", ROOM, "single"),),
        ), mock.patch.object(
            realtime, "require_live_collector", new=mock.AsyncMock(return_value="epoch"),
        ), mock.patch.object(
            realtime, "_needs_deep_mirror_check", return_value=False,
        ), mock.patch.object(
            realtime.time, "time", return_value=now,
        ), mock.patch.object(
            realtime, "publish_day", side_effect=(error, publication),
        ) as publish:
            artifacts = realtime._publish_phase(
                "2026-09-22", trust=True,
                online_config=Path("online.json"), database=Path("messages.db"),
            )

        self.assertEqual(artifacts.cloud_deferred_until, now + 600)
        self.assertFalse(publish.call_args_list[0].kwargs["local_only"])
        self.assertTrue(publish.call_args_list[1].kwargs["local_only"])

    def test_poll_detects_score_and_its_later_recall_and_advances_all_rows(self) -> None:
        score = "第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁\n@萌友小鹿机器人"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "ordinary", 100, 1, "闲聊", "闲聊"),
                (ROOM, "score", 200, 1, score, score),
                ("other@chatroom", "other", 300, 1, score, score),
            ],
        )
        state = _new_state()

        events, message_cursor, recall_cursor = read_new_events(
            self.connection, state, [ROOM]
        )

        self.assertEqual([(item.kind, item.message_key) for item in events], [("message", "score")])
        self.assertEqual(message_cursor, 3)
        self.assertEqual(recall_cursor, 0)

        state["message_rowid"] = message_cursor
        self.connection.execute(
            "insert into recall_events values (?, ?, ?)", (ROOM, "score", 400)
        )
        events, message_cursor, recall_cursor = read_new_events(
            self.connection, state, [ROOM]
        )
        self.assertEqual([(item.kind, item.message_key) for item in events], [("recall", "score")])
        self.assertEqual(message_cursor, 3)
        self.assertEqual(recall_cursor, 1)

    def test_score_and_recall_events_mention_only_an_unambiguous_explicit_sender(self) -> None:
        self.connection.executescript(
            """
            alter table messages add column sender_username text not null default '';
            alter table messages add column sender_room_nickname text not null default '';
            alter table messages add column sender_room_nickname_is_explicit integer not null default 0;
            alter table messages add column is_self_sent integer not null default 0;
            create table group_members (
                room_username text not null,
                member_username text not null,
                room_nickname text not null,
                active integer not null
            );
            """
        )
        score = "第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁\n@萌友小鹿机器人"
        self.connection.execute(
            """
            insert into messages (
                room_username, message_key, created_at, local_type, content, raw_content,
                sender_username, sender_room_nickname,
                sender_room_nickname_is_explicit, is_self_sent
            ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ROOM, "unique", 200, 1, score, score, "wxid-unique", "报分者", 1, 0),
        )
        self.connection.execute(
            "insert into group_members values (?, ?, ?, 1)",
            (ROOM, "wxid-unique", "报分者"),
        )

        # A new score report needs the same guarded sender lookup as a
        # subsequent recall.  It must only return a native @ target when the
        # room nickname maps to this one active sender.
        events, message_cursor, _ = read_new_events(
            self.connection, _new_state(), [ROOM],
        )
        self.assertEqual([(event.kind, event.message_key) for event in events], [
            ("message", "unique"),
        ])
        self.assertEqual(message_cursor, 1)
        self.assertEqual(events[0].sender_mention_name, "报分者")

        self.connection.execute(
            "insert into recall_events values (?, ?, ?)", (ROOM, "unique", 400)
        )

        events, _, recall_cursor = read_new_events(
            self.connection, _new_state(message_rowid=1), [ROOM],
        )

        self.assertEqual(recall_cursor, 1)
        self.assertEqual(events[0].sender_mention_name, "报分者")

        self.connection.execute(
            """
            insert into messages (
                room_username, message_key, created_at, local_type, content, raw_content,
                sender_username, sender_room_nickname,
                sender_room_nickname_is_explicit, is_self_sent
            ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ROOM, "duplicate", 300, 1, score, score, "wxid-first", "同名", 1, 0),
        )
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, 1)",
            [(ROOM, "wxid-first", "同名"), (ROOM, "wxid-second", "同名")],
        )
        self.connection.execute(
            "insert into recall_events values (?, ?, ?)", (ROOM, "duplicate", 500)
        )
        events, _, recall_cursor = read_new_events(
            self.connection,
            _new_state(message_rowid=2, recall_rowid=1),
            [ROOM],
        )
        self.assertEqual(recall_cursor, 2)
        self.assertEqual(events[0].sender_mention_name, "")

    def test_recall_is_detected_after_original_score_text_was_overwritten(self) -> None:
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?)",
            (ROOM, "score", 200, 1, "你撤回了一条消息", "你撤回了一条消息"),
        )
        self.connection.execute(
            "insert into recall_events values (?, ?, ?)", (ROOM, "score", 400)
        )
        state = _new_state(message_rowid=1)
        state["processed_messages"][_message_state_key(ROOM, "score")] = {
            "status": "scored",
        }
        events, _, recall_cursor = read_new_events(self.connection, state, [ROOM])
        self.assertEqual([(item.kind, item.message_key) for item in events], [("recall", "score")])
        self.assertEqual(recall_cursor, 1)

    def test_recall_is_detected_while_overwritten_score_is_still_pending(self) -> None:
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?)",
            (ROOM, "score", 200, 1, "你撤回了一条消息", "你撤回了一条消息"),
        )
        self.connection.execute(
            "insert into recall_events values (?, ?, ?)", (ROOM, "score", 400)
        )
        state = _new_state(message_rowid=1)
        state["pending"]["1970-01-01\0" + ROOM] = {
            "day": "1970-01-01", "room_username": ROOM,
            "due_at": 500,
            "rooms": [ROOM],
            "events": [{
                "kind": "message", "room_username": ROOM,
                "message_key": "score", "created_at": 200, "content": "",
            }],
            "attempts": 0,
        }
        events, _, _ = read_new_events(self.connection, state, [ROOM])
        self.assertEqual([(item.kind, item.message_key) for item in events], [("recall", "score")])

    def test_settle_window_restarts_for_later_same_day_score(self) -> None:
        state = _new_state()
        events = [
            RealtimeEvent("message", ROOM, "one", 1788883200),
            RealtimeEvent("message", ROOM, "two", 1788883260),
        ]
        enqueue_events(state, events[:1], now=1000, settle_seconds=90)
        enqueue_events(state, events[1:], now=1030, settle_seconds=90)

        batch = next(iter(state["pending"].values()))
        self.assertEqual(batch["due_at"], 1120)
        self.assertEqual({row["message_key"] for row in batch["events"]}, {"one", "two"})

    def test_manual_void_uses_same_quiet_window_and_publish_batch_as_scores(self) -> None:
        state = _new_state()
        score = RealtimeEvent("message", ROOM, "new-score", 1788883200)
        void = RealtimeEvent("manual_void", ROOM, "old-score", 1788883260)
        enqueue_events(state, [score], now=1000, settle_seconds=90)
        enqueue_events(state, [void], now=1030, settle_seconds=90)

        batch = next(iter(state["pending"].values()))
        request = realtime._new_publish_request(state, score.day, now=1120)

        self.assertEqual(batch["due_at"], 1120)
        self.assertEqual(
            {(event.kind, event.message_key) for event in request.events},
            {("message", "new-score"), ("manual_void", "old-score")},
        )

    def test_new_room_event_restarts_the_shared_daily_window(self) -> None:
        state = _new_state()
        first = RealtimeEvent("message", ROOM, "old", 1788883200)
        enqueue_events(state, [first], now=950, settle_seconds=60)
        old_key = next(iter(state["pending"]))
        enqueue_events(
            state,
            [RealtimeEvent("message", "other@chatroom", "new", 1788883260)],
            now=1030,
            settle_seconds=60,
        )
        self.assertEqual(state["pending"][old_key]["due_at"], 1090)
        new_batch = next(
            batch for batch in state["pending"].values()
            if batch["room_username"] == "other@chatroom"
        )
        self.assertEqual(new_batch["due_at"], 1090)

    def test_background_publish_snapshot_keeps_events_that_arrive_while_building(self) -> None:
        state = _new_state()
        first = RealtimeEvent("message", ROOM, "first", 1788883200)
        later = RealtimeEvent("message", ROOM, "later", 1788883260)
        enqueue_events(state, [first], now=1000, settle_seconds=60)

        request = realtime._new_publish_request(state, first.day, now=1060)
        realtime._mark_inflight(state, request)
        enqueue_events(state, [later], now=1061, settle_seconds=60)
        realtime._finish_request_events(
            state, request, now=1120, settle_seconds=60,
        )

        self.assertIsNone(state["inflight"])
        self.assertEqual(len(state["pending"]), 1)
        batch = next(iter(state["pending"].values()))
        self.assertEqual([row["message_key"] for row in batch["events"]], ["later"])
        self.assertEqual(batch["due_at"], 1180)

    def test_failed_background_publish_retries_snapshot_without_delaying_later_event(self) -> None:
        state = _new_state()
        first = RealtimeEvent("message", ROOM, "first", 1788883200)
        later = RealtimeEvent("message", ROOM, "later", 1788883260)
        enqueue_events(state, [first], now=1000, settle_seconds=60)
        request = realtime._new_publish_request(state, first.day, now=1060)
        realtime._mark_inflight(state, request)
        enqueue_events(state, [later], now=1061, settle_seconds=60)

        realtime._retry_request_events(
            state,
            request,
            now=1120,
            retry_seconds=300,
            settle_seconds=60,
        )

        batch = next(iter(state["pending"].values()))
        self.assertIsNone(state["inflight"])
        self.assertEqual(batch["due_at"], 1180)
        self.assertEqual(batch["attempts"], 0)
        self.assertEqual(
            {row["message_key"] for row in batch["events"]},
            {"first", "later"},
        )

    def test_load_state_migrates_legacy_day_wide_batch_without_dropping_events(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = _new_state()
            state["schema_version"] = 1
            state["pending"] = {
                "1970-01-01": {
                    "due_at": 500,
                    "rooms": [ROOM, "other@chatroom"],
                    "events": [
                        asdict(RealtimeEvent("message", ROOM, "one", 100)),
                        asdict(RealtimeEvent("recall", "other@chatroom", "two", 101)),
                    ],
                    "attempts": 2,
                },
            }
            path.write_text(json.dumps(state), encoding="utf-8")
            migrated = load_state(path)
            persisted = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(migrated["schema_version"], 2)
        self.assertEqual(persisted["schema_version"], 2)
        self.assertEqual(len(migrated["pending"]), 2)
        for batch in migrated["pending"].values():
            self.assertEqual(batch["due_at"], 500)
            self.assertEqual(batch["attempts"], 2)
            self.assertEqual(len(batch["events"]), 1)

    def test_state_contract_rejects_unknown_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                load_state(path)

    def test_existing_state_persists_new_scheduled_announcement_checkpoint_map(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = _new_state()
            state.pop("scheduled_announcements")
            path.write_text(json.dumps(state), encoding="utf-8")
            loaded = load_state(path)
            persisted = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["scheduled_announcements"], {})
        self.assertEqual(persisted["scheduled_announcements"], {})

    def test_existing_state_adds_kdocs_quota_circuit_breaker_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = _new_state()
            state.pop("kdocs_retry_at")
            state.pop("kdocs_pending_days")
            path.write_text(json.dumps(state), encoding="utf-8")
            loaded = load_state(path)
            persisted = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["kdocs_retry_at"], 0)
        self.assertEqual(loaded["kdocs_pending_days"], {})
        self.assertEqual(persisted["kdocs_retry_at"], 0)
        self.assertEqual(persisted["kdocs_pending_days"], {})

    def test_kdocs_daily_quota_defers_and_coalesces_one_upload_per_day(self) -> None:
        retry_at = realtime._kdocs_quota_retry_at(realtime.online_points.KdocsError(
            "今日调用次数已达上限，将于 2026-09-22 08:00:00 恢复"
        ))
        expected = int(datetime(
            2026, 9, 22, 8, 0, 5, tzinfo=ZoneInfo("Asia/Shanghai")
        ).timestamp())
        self.assertEqual(retry_at, expected)

        state = _new_state()
        state["kdocs_retry_at"] = retry_at
        state["kdocs_pending_days"] = {"2026-09-21": retry_at}
        self.assertEqual(
            realtime._queue_due_cloud_uploads(
                state, now=retry_at - 1, settle_seconds=60,
            ),
            (),
        )
        self.assertEqual(
            realtime._queue_due_cloud_uploads(
                state, now=retry_at, settle_seconds=60,
            ),
            ("2026-09-21",),
        )
        self.assertEqual(
            realtime._queue_due_cloud_uploads(
                state, now=retry_at + 1, settle_seconds=60,
            ),
            (),
        )
        batch = next(iter(state["pending"].values()))
        self.assertEqual(batch["events"][0]["kind"], "config")
        self.assertEqual(batch["events"][0]["message_key"], "kdocs-upload:2026-09-21")

    def test_due_cloud_upload_merges_with_doubles_and_publishes_all_profiles(self) -> None:
        created_at = int(datetime(
            2026, 9, 21, 12, tzinfo=ZoneInfo("Asia/Shanghai"),
        ).timestamp())
        retry_at = created_at + 86400
        score = RealtimeEvent("message", "doubles@chatroom", "score", created_at)
        state = _new_state()
        state["kdocs_retry_at"] = retry_at
        state["kdocs_pending_days"] = {score.day: retry_at}
        enqueue_events(state, [score], now=retry_at - 10, settle_seconds=60)
        batch = next(iter(state["pending"].values()))
        due_at = batch["due_at"]

        queued = realtime._queue_due_cloud_uploads(
            state, now=retry_at, settle_seconds=60,
        )
        request = realtime._new_publish_request(state, score.day, now=due_at)

        self.assertEqual(queued, (score.day,))
        self.assertEqual(len(state["pending"]), 1)
        self.assertEqual(batch["due_at"], due_at)
        self.assertEqual(
            {(event.kind, event.room_username, event.message_key) for event in request.events},
            {("message", "doubles@chatroom", "score"),
             ("config", "", f"kdocs-upload:{score.day}")},
        )
        publication = (
            {"season": "S4"}, {"ok": True}, [], {"S4": {}, "doubles:S4": {}},
            Path("snapshot.json"), {"input_digest": "digest"},
        )
        with mock.patch.object(
            realtime, "realtime_target",
            return_value=("https://example.invalid/points", Path("points.xlsx")),
        ), mock.patch.object(
            realtime, "publishing_lock", return_value=nullcontext(),
        ), mock.patch.object(
            realtime, "load_room_table",
            return_value=(
                RoomRow("单打群", "2", ROOM, "single"),
                RoomRow("双打群", "3", "doubles@chatroom", "doubles"),
            ),
        ), mock.patch.object(
            realtime, "require_live_collector", new=mock.AsyncMock(return_value="epoch"),
        ), mock.patch.object(
            realtime, "_needs_deep_mirror_check", return_value=False,
        ), mock.patch.object(
            realtime, "publish_day", return_value=publication,
        ) as publish:
            realtime._publish_phase(
                request.day, request.events, trust=True,
                online_config=Path("online.json"), database=Path("messages.db"),
            )

        publish.assert_called_once()
        self.assertEqual(publish.call_args.kwargs["profiles"], ("single", "doubles"))
        self.assertFalse(publish.call_args.kwargs["local_only"])

    def test_due_cloud_upload_repeated_polls_preserve_due_at_and_cooldown(self) -> None:
        created_at = int(datetime(
            2026, 9, 21, 12, tzinfo=ZoneInfo("Asia/Shanghai"),
        ).timestamp())
        retry_at = created_at + 86400
        score = RealtimeEvent("message", ROOM, "score", created_at)
        for with_score in (False, True):
            with self.subTest(with_score=with_score):
                state = _new_state()
                state["kdocs_retry_at"] = retry_at
                state["kdocs_pending_days"] = {score.day: retry_at}
                if with_score:
                    enqueue_events(state, [score], now=retry_at - 20, settle_seconds=60)
                self.assertEqual(
                    realtime._queue_due_cloud_uploads(
                        state, now=retry_at, settle_seconds=60,
                    ),
                    (score.day,),
                )
                queued_state = json.dumps(state, sort_keys=True)

                for now in (retry_at + 1, retry_at + 30, retry_at + 60):
                    self.assertEqual(
                        realtime._queue_due_cloud_uploads(
                            state, now=now, settle_seconds=60,
                        ),
                        (),
                    )
                    self.assertEqual(json.dumps(state, sort_keys=True), queued_state)

    def test_due_cloud_upload_does_not_requeue_an_inflight_upload(self) -> None:
        created_at = int(datetime(
            2026, 9, 21, 12, tzinfo=ZoneInfo("Asia/Shanghai"),
        ).timestamp())
        retry_at = created_at + 86400
        day = "2026-09-21"
        for keep_pending in (False, True):
            with self.subTest(keep_pending=keep_pending):
                state = _new_state()
                state["kdocs_retry_at"] = retry_at
                state["kdocs_pending_days"] = {day: retry_at}
                realtime._queue_due_cloud_uploads(
                    state, now=retry_at, settle_seconds=60,
                )
                request = realtime._new_publish_request(state, day, now=retry_at + 60)
                realtime._mark_inflight(state, request)
                if not keep_pending:
                    # The durable snapshot must independently prevent a
                    # duplicate when its event is absent from pending.
                    state["pending"].clear()
                inflight_state = json.dumps(state, sort_keys=True)

                self.assertEqual(
                    realtime._queue_due_cloud_uploads(
                        state, now=retry_at + 61, settle_seconds=60,
                    ),
                    (),
                )
                self.assertEqual(json.dumps(state, sort_keys=True), inflight_state)

    def test_due_cloud_upload_queues_next_request_while_only_scores_are_inflight(self) -> None:
        created_at = int(datetime(
            2026, 9, 21, 12, tzinfo=ZoneInfo("Asia/Shanghai"),
        ).timestamp())
        retry_at = created_at + 86400
        score = RealtimeEvent("message", ROOM, "score", created_at)
        state = _new_state()
        state["kdocs_retry_at"] = retry_at
        state["kdocs_pending_days"] = {score.day: retry_at}
        enqueue_events(state, [score], now=retry_at - 60, settle_seconds=60)
        request = realtime._new_publish_request(state, score.day, now=retry_at)
        realtime._mark_inflight(state, request)
        batch = next(iter(state["pending"].values()))

        self.assertEqual(
            realtime._queue_due_cloud_uploads(
                state, now=retry_at + 1, settle_seconds=60,
            ),
            (score.day,),
        )
        self.assertEqual(batch["due_at"], retry_at)
        self.assertEqual(request.events, (score,))
        self.assertNotIn(
            ["config", "", f"kdocs-upload:{score.day}"],
            state["inflight"]["event_ids"],
        )

        realtime._finish_request_events(
            state, request, now=retry_at + 10, settle_seconds=60,
        )
        next_request = realtime._new_publish_request(state, score.day, now=retry_at + 70)

        self.assertIsNone(state["inflight"])
        self.assertEqual(
            [(event.kind, event.room_username, event.message_key) for event in next_request.events],
            [("config", "", f"kdocs-upload:{score.day}")],
        )

    def test_pinned_update_is_only_an_event_in_the_notice_room(self) -> None:
        command = "@萌友小鹿机器人 更新公告\n新内容\nhttps://example.test"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "not-authorized", 100, 1, command, command),
                (NOTICE_ROOM, "authorized", 101, 1, command, command),
            ],
        )
        events, message_cursor, _ = read_new_events(
            self.connection,
            _new_state(),
            [ROOM],
            command_room_username=NOTICE_ROOM,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "update_pinned")
        self.assertEqual(events[0].room_username, NOTICE_ROOM)
        self.assertEqual(events[0].content, "新内容\nhttps://example.test")
        self.assertEqual(message_cursor, 2)

    def test_update_pinned_parser_requires_content_on_following_line(self) -> None:
        self.assertEqual(
            parse_pinned_update("@萌友小鹿机器人 更新公告\n第一行\n第二行"),
            "第一行\n第二行",
        )
        # Keep the former wording as a hidden compatibility alias.
        self.assertEqual(
            parse_pinned_update("@萌友小鹿机器人 更新置頂\n第一行\n第二行"),
            "第一行\n第二行",
        )
        self.assertIsNone(parse_pinned_update("@萌友小鹿机器人 更新公告 第一行"))

    def test_update_pinned_preserves_circled_and_fullwidth_body_characters(self) -> None:
        body = "① 今晚八排\n② 请勿迟到\nＡ组"
        self.assertEqual(
            parse_pinned_update(f"@萌友小鹿机器人\u2005更新公告\r\n{body}"),
            body,
        )

    def test_event_reader_preserves_circled_pinned_body_before_nfkc(self) -> None:
        body = "① 今晚八排\n② 请勿迟到\nＡ组"
        command = f"@萌友小鹿机器人 更新公告\n{body}"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?)",
            (NOTICE_ROOM, "circled", 101, 1, command, command),
        )
        events, _, _ = read_new_events(
            self.connection, _new_state(), [], command_room_username=NOTICE_ROOM,
        )
        self.assertEqual([(event.kind, event.content) for event in events], [
            ("update_pinned", body),
        ])

    def test_random_pool_update_parser_preserves_display_text(self) -> None:
        command = "@萌友小鹿机器人 更新随机池 03\n① 第一条\nＡ组第二条"
        self.assertEqual(
            parse_random_pool_update(command),
            ("03", ("① 第一条", "Ａ组第二条")),
        )

    def test_announcement_is_public_but_admin_commands_stay_in_notice_room(self) -> None:
        commands = [
            (ROOM, "ordinary", "@萌友小鹿机器人 公告"),
            (NOTICE_ROOM, "announcement", "@萌友小鹿机器人 公告"),
            (NOTICE_ROOM, "catalog", "@萌友小鹿机器人 随机池"),
            (NOTICE_ROOM, "update", "@萌友小鹿机器人 更新随机池 03\n新文案"),
        ]
        self.connection.executemany(
            "insert into messages values (?, ?, 101, 1, ?, ?)",
            [(room, key, content, content) for room, key, content in commands],
        )
        events, _, _ = read_new_events(
            self.connection, _new_state(), [ROOM],
            command_room_username=NOTICE_ROOM,
        )
        self.assertEqual(
            [(event.kind, event.message_key) for event in events],
            [
                ("bot_announcement", "ordinary"),
                ("bot_announcement", "announcement"),
                ("bot_random_pool", "catalog"),
                ("update_random_pool", "update"),
            ],
        )

    def test_day_snapshot_persists_contract_watermark_and_input_digest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "stats.db"
            connection = sqlite3.connect(database)
            connection.executescript(
                """
                create table messages (value text);
                create table recall_events (value text);
                create table collector_meta (key text primary key, value text);
                insert into messages values ('one');
                insert into recall_events values ('one');
                insert into collector_meta values ('collector_heartbeat_at', '1234');
                """
            )
            connection.close()
            source = root / "aliases.csv"
            source.write_text("header\n", encoding="utf-8")
            result = {"analysis_schema_version": 2, "room_username": ROOM}
            with mock.patch(
                "wechat_group_stats.realtime.assert_analysis_contract",
                side_effect=lambda value: value,
            ), mock.patch(
                "wechat_group_stats.realtime.scoring_input_paths",
                return_value=(source,),
            ):
                path, payload = write_day_snapshot(
                    "2026-09-09",
                    [result],
                    trust=True,
                    database=database,
                    directory=root / "snapshots",
                )
            saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved, payload)
        self.assertEqual(payload["input_watermark"]["message_rowid"], 1)
        self.assertEqual(payload["input_watermark"]["recall_rowid"], 1)
        self.assertEqual(payload["input_watermark"]["collector_heartbeat_at"], "1234")
        self.assertEqual(payload["rooms"], [ROOM])
        self.assertEqual(len(payload["input_digest"]), 64)


class RealtimeOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_void_persists_and_sends_source_room_receipt(self) -> None:
        event = RealtimeEvent(
            "manual_void",
            ROOM,
            "score-message",
            1788883200,
            content="void-command",
            sender_mention_name="玩家#1234",
        )
        state = _new_state()
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "wechat_group_stats.realtime._send_text_attempt",
            new=mock.AsyncMock(return_value="sent"),
        ) as send:
            root = Path(directory)
            result = await handle_manual_void(
                event,
                state,
                root / "state.json",
                database=root / "messages.db",
                invalidations_path=root / "invalidations.csv",
            )

        self.assertEqual(result, event)
        self.assertEqual(send.await_args.args[0], ROOM)
        receipt = send.await_args.args[1]
        self.assertIn("2026-09-09", receipt)
        self.assertNotIn("score-message", receipt)
        self.assertIn(
            receipt,
            {
                template.replace("{日期}", "2026-09-09")
                for template in realtime.VOID_RECEIPT_POOL
            },
        )
        self.assertEqual(
            state["feedback_pool_choices"]["manual-void-receipt"].replace(
                "{日期}", "2026-09-09",
            ),
            receipt,
        )
        self.assertEqual(send.await_args.kwargs["at_user_name"], "玩家#1234")

    async def test_failed_void_receipt_does_not_block_the_saved_invalidation(self) -> None:
        event = RealtimeEvent(
            "manual_void", ROOM, "score-message", 1788883200, content="void-command",
        )
        state = _new_state()
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "wechat_group_stats.realtime._send_text_attempt",
            new=mock.AsyncMock(side_effect=RuntimeError("MCP unavailable")),
        ), contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            invalidations = root / "invalidations.csv"
            persisted = await realtime.apply_manual_voids(
                [event],
                state,
                root / "state.json",
                database=root / "messages.db",
                send_ack=True,
                invalidations_path=invalidations,
            )
            saved = load_score_invalidations(invalidations)

        self.assertTrue(persisted)
        self.assertEqual(saved, {(ROOM, "score-message")})

    async def test_unsaved_void_keeps_the_cursor_for_retry(self) -> None:
        event = RealtimeEvent(
            "manual_void", ROOM, "score-message", 1788883200, content="void-command",
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "wechat_group_stats.realtime.record_score_invalidation",
            side_effect=OSError("disk full"),
        ), mock.patch(
            "wechat_group_stats.realtime._send_text_attempt", new=mock.AsyncMock(),
        ) as send, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            persisted = await realtime.apply_manual_voids(
                [event],
                _new_state(),
                root / "state.json",
                database=root / "messages.db",
                send_ack=True,
            )

        self.assertFalse(persisted)
        send.assert_not_awaited()

    def test_message_config_uses_formal_delivery_after_cutover(self) -> None:
        config = load_realtime_messages(
            Path(__file__).resolve().parents[1] / "config/在线积分表.json",
            pinned_override_path=None,
        )
        self.assertEqual(config["feedback_destination"], "source_and_notice")
        self.assertEqual(config["scheduled_destination"], "managed_rooms")
        self.assertEqual(config["scheduled_extra_rooms"], [])
        self.assertEqual(len(config["received_pool"]), 5)
        self.assertEqual(len(config["completed_pool"]), 5)
        self.assertEqual(len(config["recall_pool"]), 5)
        self.assertEqual(len(config["scheduled"][0]["intro_pool"]), 5)
        self.assertEqual(
            config["scheduled"][0]["times"],
            ["09:00", "12:00", "15:00", "18:00", "21:00", "22:00", "23:00"],
        )

    def test_scheduled_extra_rooms_are_validated_and_deduplicated(self) -> None:
        source = Path(__file__).resolve().parents[1] / "config/在线积分表.json"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            payload = json.loads(source.read_text(encoding="utf-8"))
            payload["realtime_messages"]["scheduled_extra_rooms"] = [{
                "room_username": "extra@chatroom",
                "display_name": "公告测试群",
                "bot_reply": "测试回复",
            }] * 2
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            config = load_realtime_messages(path, pinned_override_path=None)
            self.assertEqual(len(config["scheduled_extra_rooms"]), 1)

            payload["realtime_messages"]["scheduled_extra_rooms"] = [{
                "room_username": "not-a-chatroom",
                "display_name": "双打3群",
            }]
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "room_username"):
                load_realtime_messages(path, pinned_override_path=None)

    def test_pinned_update_only_replaces_the_scheduled_body(self) -> None:
        source = Path(__file__).resolve().parents[1] / "config/在线积分表.json"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            override = Path(directory) / "override.json"
            payload = json.loads(source.read_text(encoding="utf-8"))
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            updated = update_pinned_content(
                path, "新的置顶内容", pinned_override_path=override
            )
            persisted = json.loads(path.read_text(encoding="utf-8"))
            override_payload = json.loads(override.read_text(encoding="utf-8"))
        self.assertEqual(updated["scheduled"][0]["content"], "新的置顶内容")
        self.assertEqual(
            persisted["realtime_messages"]["scheduled"][0]["times"],
            ["09:00", "12:00", "15:00", "18:00", "21:00", "22:00", "23:00"],
        )
        self.assertEqual(override_payload["content"], "新的置顶内容")

    def test_all_managed_rooms_can_read_exact_announcement_but_pool_stays_admin(self) -> None:
        source = Path(__file__).resolve().parents[1] / "config/在线积分表.json"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            payload = json.loads(source.read_text(encoding="utf-8"))
            payload["realtime_messages"]["scheduled"][0]["content"] = (
                "① 第一项\n② 第二项\nＡ组"
            )
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            connection = sqlite3.connect(":memory:")
            announcement = realtime.build_bot_response(
                RealtimeEvent("bot_announcement", ROOM, "one", 1),
                _new_state(),
                connection,
                command_room_username=NOTICE_ROOM,
                online_config=path,
                pinned_override_path=None,
            )
            tree = realtime.build_bot_response(
                RealtimeEvent("bot_random_pool", NOTICE_ROOM, "two", 1),
                _new_state(),
                connection,
                command_room_username=NOTICE_ROOM,
                online_config=path,
                pinned_override_path=None,
            )
            detail = realtime.build_bot_response(
                RealtimeEvent("bot_random_pool", NOTICE_ROOM, "three", 1, content="16"),
                _new_state(),
                connection,
                command_room_username=NOTICE_ROOM,
                online_config=path,
                pinned_override_path=None,
            )
            connection.close()
        self.assertIn("① 第一项\n② 第二项\nＡ组", announcement)
        self.assertIn("├─开车\n│  ├─01-发车接龙提示", tree)
        self.assertIn("├─查询\n│  ├─04-查询开场", tree)
        self.assertIn("├─夸我\n│  ├─09-夸我·常规", tree)
        self.assertIn("└─公告\n   └─20-公告开场", tree)
        self.assertIn("随机池 16-骂我（20条）", detail)

    def test_cloud_name_appends_realtime_suffix_before_extension(self) -> None:
        self.assertEqual(
            _realtime_name("炉石萌友小酒馆【内战积分表】.xlsx"),
            "炉石萌友小酒馆【内战积分表】（内测实时）.xlsx",
        )

    def test_ack_status_uses_car_and_recall_has_priority(self) -> None:
        result = {
            "room_username": ROOM,
            "room_short_name": "2",
            "car_table": [{
                "car_column": "车01_09-09_20-30",
                "scoring_status": "已记分",
                "final_message": {"message_key": "score"},
                "score_messages": [],
            }],
            "deduplicated_messages": [],
            "rejected_messages": [],
        }
        ack = _room_acks(
            [result], [RealtimeEvent("message", ROOM, "score", 1788966600)], "https://test"
        )
        self.assertIn("2群-车01_09-09_20-30：已记分", ack[0][1])
        recall = _room_acks(
            [result], [RealtimeEvent("recall", ROOM, "score", 1788966600)], "https://test"
        )
        self.assertIn("撤回已重新计算", recall[0][1])

    async def test_ack_is_durable_before_actual_send(self) -> None:
        calls = []

        async def call(name, args):
            calls.append((name, args))
            if args["dry_run"]:
                return {"status": "dry_run", "resolved": {"username": ROOM, "is_chatroom": True}}
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = _new_state()
            result = await send_room_ack(ROOM, "已记分", state, path, call=call)
            repeated = await send_room_ack(ROOM, "已记分", state, path, call=call)

        self.assertEqual(result, "sent")
        self.assertEqual(repeated, "already-attempted:sent")
        self.assertEqual(sum(not args["dry_run"] for _, args in calls), 1)

    async def test_mutable_room_suffix_requires_unique_prefix_preflight(self) -> None:
        calls = []

        async def call(name, args):
            calls.append((name, args))
            if name == "send_text_msg" and args.get("dry_run"):
                return {
                    "status": "dry_run",
                    "resolved": {
                        "username": ROOM,
                        "is_chatroom": True,
                        "display_name": "测试2群|旧值班",
                    },
                }
            if name == "search_contacts":
                return {"status": "ok", "contacts": [
                    {"username": ROOM, "is_chatroom": True, "display_name": "测试2群|旧值班"},
                    {"username": NOTICE_ROOM, "is_chatroom": True, "display_name": "测试2群|另一个"},
                ]}
            raise AssertionError("actual send must not occur after ambiguous preflight")

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, "不唯一"):
                await _send_text_attempt(
                    ROOM, "测试", "ambiguous", _new_state(), Path(directory) / "state.json", call=call,
                )
        self.assertEqual([name for name, _args in calls], ["send_text_msg", "search_contacts"])

    async def test_original_tavern_room_uses_unique_current_suffix_preflight(self) -> None:
        calls = []

        async def call(name, args):
            calls.append((name, args))
            if name == "send_text_msg" and args.get("dry_run"):
                return {
                    "status": "dry_run",
                    "resolved": {
                        "username": ROOM,
                        "is_chatroom": True,
                        "display_name": "炉石萌友小酒馆|小鹿机器人牛逼！",
                    },
                }
            if name == "search_contacts":
                self.assertEqual(args["query"], "小鹿机器人牛逼！")
                return {"status": "ok", "contacts": [{
                    "username": ROOM,
                    "is_chatroom": True,
                    "display_name": "炉石萌友小酒馆|小鹿机器人牛逼！",
                }]}
            if name == "send_text_msg":
                return {"status": "executed", "completed": True, "result": {"ok": True}}
            raise AssertionError(name)

        with tempfile.TemporaryDirectory() as directory:
            result = await _send_text_attempt(
                ROOM, "测试", "original-tavern", _new_state(),
                Path(directory) / "state.json", call=call,
            )

        self.assertEqual(result, "sent")
        self.assertEqual([name for name, _args in calls], [
            "send_text_msg", "search_contacts", "send_text_msg",
        ])

    def test_delivery_verifier_confirms_only_self_sent_expected_room(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute(
            """
            create table messages (
                room_username text, local_type integer, content text,
                raw_content text, is_self_sent integer
            )
            """
        )
        text = "本车记录已经上传啦"
        connection.execute(
            "insert into messages values (?, 1, ?, ?, 1)", (ROOM, text, text)
        )
        state = _new_state()
        state["feedback_attempts"]["expected"] = {"status": "sent", "attempted_at": 100}
        state["feedback_delivery"]["expected"] = {
            "status": "pending", "recipient": ROOM, "attempted_at": 100,
            "message_rowid": 0, "text_digest": _feedback_text_digest(text),
        }
        with tempfile.TemporaryDirectory() as directory:
            anomalies = verify_feedback_deliveries(
                connection, state, Path(directory) / "state.json", now=130,
            )
        connection.close()
        self.assertEqual(anomalies, [])
        self.assertEqual(state["feedback_delivery"]["expected"]["status"], "confirmed")
        self.assertEqual(state["feedback_attempts"]["expected"]["status"], "sent")

    def test_delivery_verifier_confirms_native_mention_form(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute(
            """
            create table messages (
                room_username text, local_type integer, content text,
                raw_content text, is_self_sent integer
            )
            """
        )
        text = "发现撤回"
        connection.execute(
            "insert into messages values (?, 1, ?, ?, 1)",
            (ROOM, f"@报分者\u2005{text}", ""),
        )
        state = _new_state()
        state["feedback_attempts"]["mentioned"] = {"status": "sent", "attempted_at": 100}
        state["feedback_delivery"]["mentioned"] = {
            "status": "pending", "recipient": ROOM, "attempted_at": 100,
            "message_rowid": 0, "text_digest": _feedback_text_digest(text),
            "accepted_text_digests": sorted(_feedback_text_digests(text, "报分者")),
            "at_user_name": "报分者",
        }
        with tempfile.TemporaryDirectory() as directory:
            anomalies = verify_feedback_deliveries(
                connection, state, Path(directory) / "state.json", now=130,
            )
        connection.close()
        self.assertEqual(anomalies, [])
        self.assertEqual(state["feedback_delivery"]["mentioned"]["status"], "confirmed")

    def test_delivery_verifier_does_not_reuse_older_identical_reply(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("""create table messages (
            room_username text, local_type integer, content text, raw_content text,
            is_self_sent integer, created_at integer
        )""")
        text = "找到了！你想知道的应该就是这个喵。"
        connection.execute("insert into messages values (?, 1, ?, '', 1, 110)", (ROOM, text))
        # A backfilled old message has a new rowid, but predates this send.
        connection.execute("insert into messages values (?, 1, ?, '', 1, 90)", (ROOM, text))
        state = _new_state()
        state["feedback_delivery"] = {
            "older": {"status": "pending", "recipient": ROOM, "attempted_at": 100,
                      "message_rowid": 0, "text_digest": _feedback_text_digest(text)},
            "newer": {"status": "pending", "recipient": ROOM, "attempted_at": 120,
                      "message_rowid": 1, "text_digest": _feedback_text_digest(text)},
        }
        with tempfile.TemporaryDirectory() as directory:
            anomalies = verify_feedback_deliveries(
                connection, state, Path(directory) / "state.json", now=150,
            )
        self.assertEqual(anomalies, [])
        self.assertEqual(state["feedback_delivery"]["older"]["status"], "confirmed")
        self.assertEqual(state["feedback_delivery"]["newer"]["status"], "pending")
        connection.execute("insert into messages values (?, 1, ?, '', 1, 152)", (ROOM, text))
        with tempfile.TemporaryDirectory() as directory:
            verify_feedback_deliveries(connection, state, Path(directory) / "state.json", now=155)
        self.assertEqual(state["feedback_delivery"]["newer"]["status"], "confirmed")
        connection.close()

    def test_random_pool_never_repeats_the_previous_choice(self) -> None:
        state = _new_state()
        pool = ["第一句", "第二句", "第三句"]

        first = _nonrepeating_pool_choice(pool, "same-seed", state, "received_pool")
        second = _nonrepeating_pool_choice(pool, "same-seed", state, "received_pool")
        third = _nonrepeating_pool_choice(pool, "same-seed", state, "received_pool")

        self.assertNotEqual(first, second)
        self.assertNotEqual(second, third)
        self.assertEqual(state["feedback_pool_choices"]["received_pool"], third)

    def test_random_pool_can_grow_and_shrink_without_state_index_errors(self) -> None:
        state = _new_state()
        state["feedback_pool_choices"]["bot-help-intro"] = "旧第五条"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "random-pools.json"
            update_random_pool("03", ["新一", "新二", "新三", "新四", "新五"], path=path)
            grown = realtime._random_pool("03", ["默认"], overrides_path=path)
            first = _nonrepeating_pool_choice(
                grown, "same", state, "bot-help-intro",
            )
            update_random_pool("03", ["仅剩一条"], path=path)
            shrunk = realtime._random_pool("03", ["默认"], overrides_path=path)
            second = _nonrepeating_pool_choice(
                shrunk, "same", state, "bot-help-intro",
            )
        self.assertIn(first, {"新一", "新二", "新三", "新四", "新五"})
        self.assertEqual(second, "仅剩一条")

    def test_random_pool_rejects_empty_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "1..50"):
                update_random_pool("03", [], path=Path(directory) / "pools.json")

    def test_delivery_verifier_marks_wrong_room_without_resend(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute(
            """
            create table messages (
                room_username text, local_type integer, content text,
                raw_content text, is_self_sent integer
            )
            """
        )
        text = "本车记录已经上传啦"
        connection.execute(
            "insert into messages values (?, 1, ?, ?, 1)", (NOTICE_ROOM, text, text)
        )
        state = _new_state()
        state["feedback_attempts"]["wrong"] = {"status": "sent", "attempted_at": 100}
        state["feedback_delivery"]["wrong"] = {
            "status": "pending", "recipient": ROOM, "attempted_at": 100,
            "message_rowid": 0, "text_digest": _feedback_text_digest(text),
        }
        with tempfile.TemporaryDirectory() as directory:
            anomalies = verify_feedback_deliveries(
                connection, state, Path(directory) / "state.json", now=130,
            )
        connection.close()
        self.assertEqual(state["feedback_delivery"]["wrong"]["status"], "misrouted")
        self.assertEqual(state["feedback_attempts"]["wrong"]["status"], "misrouted")
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0]["type"], "实时回复落点错误")

    async def test_native_relay_keeps_ui_ack_only_without_collector_database(self) -> None:
        calls = []

        async def call(_name, args):
            calls.append(dict(args))
            if args.get("dry_run"):
                return {
                    "status": "dry_run",
                    "resolved": {
                        "username": ROOM,
                        "is_chatroom": True,
                        "display_name": "测试2群",
                    },
                }
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute(
            """
            create table messages (
                room_username text, local_type integer, content text,
                raw_content text, is_self_sent integer
            )
            """
        )
        state = _new_state()
        relay = "#接龙\n八排内战\n队长 玩家#1234\n\n1.玩家#1234"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            result = await _send_text_attempt(
                ROOM, relay, "native-relay", state, path, call=call,
            )
            anomalies = verify_feedback_deliveries(
                connection, state, path, now=int(state["feedback_delivery"]["native-relay"]["completed_at"]) + 100,
                rpa_queue_empty=True,
            )
        connection.close()
        self.assertEqual(result, "sent")
        self.assertEqual(anomalies, [])
        self.assertEqual(
            state["feedback_delivery"]["native-relay"]["status"],
            "confirmed_native",
        )
        self.assertEqual(state["feedback_delivery"]["native-relay"]["message_kind"], "原生接龙")

    def test_native_relay_digest_normalizes_card_whitespace_only(self) -> None:
        template = "#接龙\n八排内战\n队长 玩家#1234\n\n1.玩家#1234"
        card = "#接龙\r\n八排内战\r\n队长玩家#1234\r\n1. 玩家#1234"
        self.assertEqual(_feedback_text_digest(template), _feedback_text_digest(card))
        self.assertNotEqual(_feedback_text_digest("玩家 1234"), _feedback_text_digest("玩家1234"))

    async def test_native_relay_requires_collector_card_in_the_expected_room(self) -> None:
        relay = "#接龙\n八排内战\n队长 玩家#1234\n\n1.玩家#1234"
        card = "#接龙\n八排内战\n队长玩家#1234\n1. 玩家#1234"
        for actual_room in (ROOM, NOTICE_ROOM):
            with self.subTest(actual_room=actual_room), tempfile.TemporaryDirectory() as directory:
                database = Path(directory) / "collector.db"
                path = Path(directory) / "state.json"
                connection = sqlite3.connect(database)
                self.addCleanup(connection.close)
                connection.row_factory = sqlite3.Row
                connection.execute("""create table messages (
                    room_username text, local_type integer, content text,
                    raw_content text, is_self_sent integer, created_at integer
                )""")
                # A prior matching card must not confirm this new submission.
                connection.execute(
                    "insert into messages values (?, ?, ?, '', 1, 98)",
                    (ROOM, realtime.NATIVE_RELAY_LOCAL_TYPE, card),
                )
                connection.commit()

                async def call(_name, args):
                    if args.get("dry_run"):
                        return {
                            "status": "dry_run",
                            "resolved": {"username": ROOM, "is_chatroom": True},
                        }
                    return {"status": "executed", "completed": True, "result": {"ok": True}}

                state = _new_state()
                with mock.patch.object(realtime.time, "time", return_value=100):
                    result = await _send_text_attempt(
                        ROOM, relay, "native", state, path, database=database, call=call,
                    )
                self.assertEqual(result, "sent")
                self.assertEqual(state["feedback_delivery"]["native"]["status"], "pending")
                self.assertNotIn("verified_at", state["feedback_delivery"]["native"])
                # Plain text resembling a native card is not card evidence.
                connection.execute(
                    "insert into messages values (?, 1, ?, '', 1, 98)", (ROOM, card),
                )
                self.assertEqual(verify_feedback_deliveries(
                    connection, state, path, now=125,
                ), [])
                self.assertEqual(state["feedback_delivery"]["native"]["status"], "pending")
                # The native timestamp can trail the sending host by seconds.
                connection.execute(
                    "insert into messages values (?, ?, ?, '', 1, 98)",
                    (actual_room, realtime.NATIVE_RELAY_LOCAL_TYPE, card),
                )
                anomalies = verify_feedback_deliveries(connection, state, path, now=126)
                self.assertEqual(
                    state["feedback_delivery"]["native"]["status"],
                    "confirmed" if actual_room == ROOM else "misrouted",
                )
                self.assertEqual(state["feedback_delivery"]["native"]["observed_rooms"], [actual_room])
                self.assertEqual(len(anomalies), 0 if actual_room == ROOM else 1)
                connection.close()

    async def test_timed_out_native_relay_alerts_once_and_verifies_late_without_retry(self) -> None:
        relay = "#接龙\n八排内战\n队长 玩家#1234\n\n1.玩家#1234"
        for with_database in (True, False):
            for raises in (True, False):
                with self.subTest(with_database=with_database, raises=raises), \
                        tempfile.TemporaryDirectory() as directory:
                    database = Path(directory) / "collector.db"
                    path = Path(directory) / "state.json"
                    connection = sqlite3.connect(database)
                    self.addCleanup(connection.close)
                    connection.row_factory = sqlite3.Row
                    connection.execute("""create table messages (
                        room_username text, local_type integer, content text,
                        raw_content text, is_self_sent integer, created_at integer
                    )""")
                    connection.commit()
                    sends = 0

                    async def call(_name, args):
                        nonlocal sends
                        if args.get("dry_run"):
                            return {
                                "status": "dry_run",
                                "resolved": {"username": ROOM, "is_chatroom": True},
                            }
                        sends += 1
                        if raises:
                            raise TimeoutError("RPA wait timed out")
                        return {"status": "timeout", "queued": True, "completed": False}

                    state = _new_state()
                    with mock.patch.object(realtime.time, "time", return_value=100):
                        with self.assertRaises(TimeoutError if raises else RuntimeError):
                            await _send_text_attempt(
                                ROOM, relay, "native", state, path, call=call,
                                database=database if with_database else None,
                            )
                    state = json.loads(path.read_text(encoding="utf-8"))
                    anomalies = verify_feedback_deliveries(
                        connection, state, path, now=145, rpa_queue_empty=True,
                    )
                    self.assertEqual(len(anomalies), 1)
                    self.assertEqual(anomalies[0]["_retry"], "0")
                    self.assertIn("原生接龙可能已经提交", anomalies[0]["detail"])
                    self.assertEqual(
                        await realtime._retry_unverified_feedback(anomalies, state, path, call=call), [],
                    )
                    self.assertEqual(sends, 1)
                    self.assertEqual(verify_feedback_deliveries(
                        connection, state, path, now=150, rpa_queue_empty=True,
                    ), [])
                    self.assertEqual(state["feedback_delivery"]["native"]["status"], "unverified")
                    connection.execute(
                        "insert into messages values (?, ?, ?, '', 1, 98)",
                        (ROOM, realtime.NATIVE_RELAY_LOCAL_TYPE, relay),
                    )
                    self.assertEqual(verify_feedback_deliveries(
                        connection, state, path, now=185, rpa_queue_empty=True,
                    ), [])
                    self.assertEqual(state["feedback_delivery"]["native"]["status"], "confirmed")
                    self.assertEqual(sends, 1)
                    connection.close()

    def test_unverified_text_waits_for_queue_then_returns_readable_one_retry(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute(
            """
            create table messages (
                room_username text, local_type integer, content text,
                raw_content text, is_self_sent integer
            )
            """
        )
        state = _new_state()
        state["feedback_attempts"]["missing"] = {"status": "sent", "attempted_at": 100}
        state["feedback_delivery"]["missing"] = {
            "status": "pending",
            "recipient": ROOM,
            "recipient_display": "测试2群",
            "attempted_at": 100,
            "completed_at": 105,
            "message_rowid": 0,
            "text_digest": _feedback_text_digest("查询结果：10分"),
            "message": "查询结果：10分",
            "message_preview": "查询结果：10分",
            "retry_count": 0,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            waiting = verify_feedback_deliveries(
                connection, state, path, now=145, rpa_queue_empty=False,
            )
            anomalies = verify_feedback_deliveries(
                connection, state, path, now=150, rpa_queue_empty=True,
            )
        connection.close()
        self.assertEqual(waiting, [])
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0]["_retry"], "1")
        self.assertIn("测试2群", anomalies[0]["location"])
        self.assertIn("目标群：测试2群", anomalies[0]["detail"])
        self.assertIn("消息内容：查询结果：10分", anomalies[0]["detail"])
        self.assertIn("40 秒", anomalies[0]["detail"])
        self.assertEqual(state["feedback_delivery"]["missing"]["status"], "retry_ready")

    async def test_unverified_text_is_retried_only_once(self) -> None:
        calls = []

        async def call(_name, args):
            calls.append(dict(args))
            if args.get("dry_run"):
                return {
                    "status": "dry_run",
                    "resolved": {
                        "username": ROOM,
                        "is_chatroom": True,
                        "display_name": "测试2群",
                    },
                }
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        state = _new_state()
        state["feedback_attempts"]["missing"] = {"status": "retry_ready", "attempted_at": 100}
        state["feedback_delivery"]["missing"] = {
            "status": "retry_ready",
            "recipient": ROOM,
            "recipient_display": "测试2群",
            "attempted_at": 100,
            "completed_at": 105,
            "message": "查询结果：10分",
            "message_preview": "查询结果：10分",
            "at_user_name": "查询者",
            "retry_count": 0,
            "resume_after_restart": True,
            "delivery_kind": "score_result",
        }
        anomaly = {"_retry": "1", "_delivery_key": "missing"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            first = await realtime._retry_unverified_feedback(
                [anomaly], state, path, call=call,
            )
            second = await realtime._retry_unverified_feedback(
                [anomaly], state, path, call=call,
            )
        actual = [row for row in calls if not row.get("dry_run")]
        self.assertEqual(len(actual), 1)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(state["feedback_delivery"]["missing"]["status"], "retried")
        retry_key = state["feedback_delivery"]["missing"]["retry_attempt_key"]
        self.assertEqual(state["feedback_delivery"][retry_key]["retry_count"], 1)
        self.assertTrue(state["feedback_delivery"][retry_key]["resume_after_restart"])
        self.assertEqual(
            state["feedback_delivery"][retry_key]["delivery_kind"],
            "score_result",
        )

    async def test_failed_score_send_keeps_complete_resumable_delivery(self) -> None:
        calls = 0

        async def call(_name, args):
            nonlocal calls
            calls += 1
            if args.get("dry_run"):
                return {
                    "status": "dry_run",
                    "resolved": {
                        "username": ROOM,
                        "is_chatroom": True,
                        "display_name": "测试2群",
                    },
                }
            raise RuntimeError("RPA interrupted")

        state = _new_state()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            with self.assertRaisesRegex(RuntimeError, "RPA interrupted"):
                await _send_text_attempt(
                    ROOM,
                    "积分结果",
                    "score-send",
                    state,
                    path,
                    call=call,
                    resume_after_restart=True,
                    delivery_kind="score_result",
                )
            saved = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(calls, 2)  # dry run followed by the interrupted send
        self.assertEqual(saved["feedback_attempts"]["score-send"]["status"], "uncertain")
        delivery = saved["feedback_delivery"]["score-send"]
        self.assertEqual(delivery["status"], "pending")
        self.assertEqual(delivery["message"], "积分结果")
        self.assertEqual(delivery["recipient_display"], "测试2群")
        self.assertTrue(delivery["resume_after_restart"])
        self.assertEqual(delivery["delivery_kind"], "score_result")
        self.assertFalse(delivery["dispatch_completed"])
        self.assertEqual(delivery["dispatch_status"], "error")
        self.assertEqual(delivery["dispatch_error"], "RuntimeError")

    async def test_rpa_idle_requires_send_and_collector_work_to_finish(self) -> None:
        cases = (
            ({"empty": True, "size": 0, "unfinished": 1}, False),
            ({"empty": False, "size": 1, "unfinished": 1}, False),
            ({"empty": True, "size": 0, "unfinished": 0}, True),
            ({"size": 0, "unfinished": 0}, True),
            ({"empty": False, "size": 1, "unfinished": 0}, False),
            ({"empty": True, "size": 1, "unfinished": 0}, False),
            ({"empty": True, "size": 0}, None),
            ({"empty": True, "size": 0, "unfinished": False}, None),
            ({"empty": True, "size": 0, "unfinished": "0"}, None),
            ({"empty": True, "size": 0, "unfinished": -1}, None),
            ({"unfinished": 0}, None),
            ({}, None),
        )
        for name in ("rpa_task_queue", "message_queue"):
            for queue, expected in cases:
                with self.subTest(name=name, queue=queue):
                    queues = {
                        key: {"empty": True, "size": 0, "unfinished": 0}
                        for key in ("rpa_task_queue", "message_queue")
                    }
                    queues[name] = queue
                    call = mock.AsyncMock(return_value={
                        "queues": queues,
                        "services": {"processor": {"is_running": True, "pending_messages": 0}},
                    })
                    self.assertIs(await realtime._rpa_queue_empty(call=call), expected)
                    call.assert_awaited_once_with("get_runtime_status", {})
        for pending, expected in ((0, True), (1, False), (None, None), (False, None), (-1, None), ("0", None)):
            with self.subTest(processor_pending=pending):
                call = mock.AsyncMock(return_value={
                    "queues": {
                        name: {"empty": True, "size": 0, "unfinished": 0}
                        for name in ("rpa_task_queue", "message_queue")
                    },
                    "services": {"processor": {"is_running": True, "pending_messages": pending}},
                })
                self.assertIs(await realtime._rpa_queue_empty(call=call), expected)
        for running, expected in ((False, False), (None, None), ("true", None)):
            with self.subTest(processor_running=running):
                call = mock.AsyncMock(return_value={
                    "queues": {
                        name: {"empty": True, "size": 0, "unfinished": 0}
                        for name in ("rpa_task_queue", "message_queue")
                    },
                    "services": {"processor": {"is_running": running, "pending_messages": 0}},
                })
                self.assertIs(await realtime._rpa_queue_empty(call=call), expected)

    async def test_collector_processing_backlog_defers_missing_delivery_alert(self) -> None:
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.row_factory = sqlite3.Row
        connection.execute("""create table messages (
            room_username text, local_type integer, content text, raw_content text,
            is_self_sent integer, created_at integer
        )""")
        state = _new_state()
        state["feedback_delivery"]["slow-collector"] = {
            "status": "pending", "recipient": ROOM, "attempted_at": 100,
            "completed_at": 105, "message_rowid": 0,
            "text_digest": _feedback_text_digest("查询结果"), "message": "查询结果",
        }
        call = mock.AsyncMock(return_value={
            "queues": {
                name: {"empty": True, "size": 0, "unfinished": 0}
                for name in ("rpa_task_queue", "message_queue")
            },
            "services": {"processor": {"is_running": True, "pending_messages": 1}},
        })
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            idle = await realtime._rpa_queue_empty(call=call)
            self.assertIs(idle, False)
            self.assertEqual(verify_feedback_deliveries(
                connection, state, path, now=145, rpa_queue_empty=idle,
            ), [])
            self.assertEqual(state["feedback_delivery"]["slow-collector"]["status"], "pending")
            # The card was sent at 100; decoding and collector insertion can
            # lag hundreds of seconds even with both entrance queues empty.
            connection.execute(
                "insert into messages values (?, 1, ?, '', 1, 100)", (ROOM, "查询结果"),
            )
            self.assertEqual(verify_feedback_deliveries(
                connection, state, path, now=430, rpa_queue_empty=True,
            ), [])
        self.assertEqual(state["feedback_delivery"]["slow-collector"]["status"], "confirmed")

    def test_unverified_text_reconciles_late_receipt_without_another_alert(self) -> None:
        for actual_room in (ROOM, NOTICE_ROOM):
            with self.subTest(actual_room=actual_room), tempfile.TemporaryDirectory() as directory:
                connection = sqlite3.connect(":memory:")
                self.addCleanup(connection.close)
                connection.row_factory = sqlite3.Row
                connection.execute("""create table messages (
                    room_username text, local_type integer, content text,
                    raw_content text, is_self_sent integer, created_at integer
                )""")
                state = _new_state()
                state["feedback_attempts"]["late"] = {"status": "sent", "retry_count": 1}
                state["feedback_delivery"]["late"] = {
                    "status": "pending", "recipient": ROOM, "attempted_at": 100,
                    "message_rowid": 0, "text_digest": _feedback_text_digest("查询结果"),
                    "message": "查询结果", "retry_count": 1,
                }
                path = Path(directory) / "state.json"
                first_alert = verify_feedback_deliveries(
                    connection, state, path, now=145, rpa_queue_empty=True,
                )
                self.assertEqual(len(first_alert), 1)
                self.assertEqual(first_alert[0]["_retry"], "0")
                self.assertEqual(verify_feedback_deliveries(
                    connection, state, path, now=150, rpa_queue_empty=True,
                ), [])
                connection.execute(
                    "insert into messages values (?, 1, ?, '', 1, 100)", (actual_room, "查询结果"),
                )
                self.assertEqual(verify_feedback_deliveries(
                    connection, state, path, now=430, rpa_queue_empty=True,
                ), [])
                delivery = state["feedback_delivery"]["late"]
                self.assertEqual(delivery["status"], "confirmed" if actual_room == ROOM else "misrouted")
                self.assertEqual(delivery["retry_count"], 1)
                self.assertEqual(delivery["observed_rooms"], [actual_room])

    def test_unverified_late_reconciliation_stops_at_fifteen_minutes(self) -> None:
        cases = (
            ("unverified", 900, "confirmed"),
            ("unverified", 901, "unverified"),
            ("pending", 901, "confirmed"),
        )
        for status, elapsed, expected in cases:
            with self.subTest(status=status, elapsed=elapsed), tempfile.TemporaryDirectory() as directory:
                connection = sqlite3.connect(":memory:")
                self.addCleanup(connection.close)
                connection.row_factory = sqlite3.Row
                connection.execute("""create table messages (
                    room_username text, local_type integer, content text,
                    raw_content text, is_self_sent integer, created_at integer
                )""")
                connection.execute(
                    "insert into messages values (?, 1, ?, '', 1, 100)", (ROOM, "查询结果"),
                )
                queries = []
                connection.set_trace_callback(queries.append)
                state = _new_state()
                state["feedback_delivery"]["late"] = {
                    "status": status, "recipient": ROOM, "attempted_at": 100,
                    "completed_at": 105, "message_rowid": 0,
                    "text_digest": _feedback_text_digest("查询结果"), "message": "查询结果",
                }
                anomalies = verify_feedback_deliveries(
                    connection, state, Path(directory) / "state.json", now=105 + elapsed,
                )
                self.assertEqual(anomalies, [])
                self.assertEqual(state["feedback_delivery"]["late"]["status"], expected)
                if expected == "unverified":
                    self.assertEqual(queries, [])

    async def test_failed_interactive_send_can_verify_late_collector_delivery(self) -> None:
        for outcome in ("timeout", "queued-timeout", "failed"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "state.json"
                state = _new_state()

                async def call(_name, args):
                    if args.get("dry_run"):
                        return {
                            "status": "dry_run",
                            "resolved": {"username": ROOM, "is_chatroom": True},
                        }
                    before_dispatch = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        before_dispatch["feedback_delivery"]["interactive"]["dispatch_status"],
                        "dispatching",
                    )
                    if outcome == "timeout":
                        raise TimeoutError("RPA wait timed out")
                    if outcome == "queued-timeout":
                        return {"status": "timeout", "queued": True, "completed": False}
                    return {"status": "failed", "completed": True, "result": {"ok": False}}

                with mock.patch.object(realtime.time, "time", return_value=100):
                    with self.assertRaises(TimeoutError if outcome == "timeout" else RuntimeError):
                        await _send_text_attempt(
                            ROOM, "查询结果", "interactive", state, path, call=call,
                        )
                saved = json.loads(path.read_text(encoding="utf-8"))
                delivery = saved["feedback_delivery"]["interactive"]
                self.assertEqual(delivery["status"], "pending")
                self.assertFalse(delivery["resume_after_restart"])
                self.assertEqual(delivery["delivery_kind"], "interactive")
                self.assertEqual(delivery["dispatch_failed_at"], 100)
                self.assertEqual(delivery["dispatch_completed"], outcome == "failed")
                self.assertEqual(
                    delivery["dispatch_status"],
                    {"timeout": "error", "queued-timeout": "timeout", "failed": "failed"}[outcome],
                )
                self.assertEqual(
                    delivery["dispatch_error"], "TimeoutError" if outcome == "timeout" else "RuntimeError",
                )
                # This pending record is useful in the current run, while a
                # restart still expires interactive replies instead of replaying.
                resumed = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(realtime._expire_nonresumable_feedback(resumed, now=120), 1)
                self.assertEqual(
                    resumed["feedback_delivery"]["interactive"]["status"], "expired_on_resume",
                )
                connection = sqlite3.connect(":memory:")
                self.addCleanup(connection.close)
                connection.row_factory = sqlite3.Row
                connection.execute("""create table messages (
                    room_username text, local_type integer, content text,
                    raw_content text, is_self_sent integer, created_at integer
                )""")
                connection.execute(
                    "insert into messages values (?, 1, ?, '', 1, 110)", (ROOM, "查询结果"),
                )
                anomalies = verify_feedback_deliveries(connection, saved, path, now=130)
                self.assertEqual(anomalies, [])
                self.assertEqual(
                    saved["feedback_delivery"]["interactive"]["status"], "confirmed",
                )

    async def test_failed_interactive_send_retries_once_after_rpa_is_idle(self) -> None:
        for outcome in ("timeout", "queued-timeout", "failed"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "state.json"
                state = _new_state()
                sends = 0

                async def call(_name, args):
                    nonlocal sends
                    if args.get("dry_run"):
                        return {
                            "status": "dry_run",
                            "resolved": {"username": ROOM, "is_chatroom": True},
                        }
                    sends += 1
                    if sends == 1:
                        if outcome == "timeout":
                            raise TimeoutError("RPA wait timed out")
                        if outcome == "queued-timeout":
                            return {"status": "timeout", "queued": True, "completed": False}
                        return {"status": "failed", "completed": True, "result": {"ok": False}}
                    return {"status": "executed", "completed": True, "result": {"ok": True}}

                with mock.patch.object(realtime.time, "time", return_value=100):
                    with self.assertRaises(TimeoutError if outcome == "timeout" else RuntimeError):
                        await _send_text_attempt(
                            ROOM, "查询结果", "interactive", state, path, call=call,
                        )
                saved = json.loads(path.read_text(encoding="utf-8"))
                connection = sqlite3.connect(":memory:")
                self.addCleanup(connection.close)
                connection.row_factory = sqlite3.Row
                connection.execute("""create table messages (
                    room_username text, local_type integer, content text,
                    raw_content text, is_self_sent integer
                )""")
                self.assertEqual(verify_feedback_deliveries(
                    connection, saved, path, now=145, rpa_queue_empty=False,
                ), [])
                anomalies = verify_feedback_deliveries(
                    connection, saved, path, now=150, rpa_queue_empty=True,
                )
                self.assertEqual(len(anomalies), 1)
                self.assertEqual(anomalies[0]["_retry"], "1")
                with mock.patch.object(realtime.time, "time", return_value=150):
                    first = await realtime._retry_unverified_feedback(anomalies, saved, path, call=call)
                    second = await realtime._retry_unverified_feedback(anomalies, saved, path, call=call)
                self.assertEqual(len(first), 1)
                self.assertEqual(second, [])
                self.assertEqual(sends, 2)
                retry_key = saved["feedback_delivery"]["interactive"]["retry_attempt_key"]
                self.assertEqual(saved["feedback_delivery"][retry_key]["retry_count"], 1)
                self.assertFalse(saved["feedback_delivery"][retry_key]["resume_after_restart"])
                exhausted = verify_feedback_deliveries(
                    connection, saved, path, now=195, rpa_queue_empty=True,
                )
                self.assertEqual(len(exhausted), 1)
                self.assertEqual(exhausted[0]["_retry"], "0")
                self.assertEqual(
                    await realtime._retry_unverified_feedback(exhausted, saved, path, call=call), [],
                )
                self.assertEqual(sends, 2)

    async def test_immediate_and_completion_feedback_use_configured_text(self) -> None:
        sent = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        config = {
            "feedback_destination": "preview_and_notice",
            "received_pool": ["收到"],
            "completed_pool": ["完成"],
            "recall_pool": ["撤回"],
        }
        event = RealtimeEvent("message", ROOM, "score", 200)
        room_rows = [RoomRow("测试群", "2", ROOM)]
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = _new_state()
            await send_immediate_feedback([event], config, room_rows, notice, state, path, call=call)
            state["processed_messages"][_message_state_key(ROOM, "score")] = {
                "status": "scored",
                "updated_at": 300,
                "captain": "队长#1234",
                "participants": [{
                    "battle_id": "玩家#5678", "points": 8, "average_points": 8, "rank": 1,
                }],
            }
            await send_completion_feedback(
                [event], config, room_rows, notice, state, path,
                season="S3",
                previous_leaderboards={"S3": {"玩家#5678": {
                    "points": 2, "games": 1, "average_points": 2, "average_games": 1,
                }}},
                current_leaderboards={"S3": {"玩家#5678": {
                    "points": 10, "games": 2, "average_points": 10, "average_games": 2,
                }}},
                call=call,
            )
        self.assertEqual(
            (sent[0]["recipient_name"], sent[0]["message"]),
            (NOTICE_ROOM, "【正式群发送预览：2群】\n收到"),
        )
        self.assertEqual(sent[1]["recipient_name"], NOTICE_ROOM)
        self.assertTrue(sent[1]["message"].startswith("【正式群发送预览：2群】\n完成"))
        self.assertIn("\n本次统计：\n队长：队长#1234\n", sent[1]["message"])
        self.assertIn("积分(变化) 指挥官", sent[1]["message"])
        self.assertNotIn("场均分", sent[1]["message"])
        self.assertTrue(sent[1]["message"].endswith("10(+8)  玩家#5678"))
        self.assertEqual(len(sent), 2)
        completion_deliveries = [
            value for value in state["feedback_delivery"].values()
            if value.get("delivery_kind") == "score_result"
        ]
        self.assertEqual(len(completion_deliveries), 1)
        self.assertTrue(completion_deliveries[0]["resume_after_restart"])

    async def test_pending_car_scores_known_players_and_sends_partial_receipt(self) -> None:
        sent = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        result = {
            "room_username": ROOM,
            "trust_context": True,
            "car_table": [{
                "captain_id": "昵称队长",
                "captain_battle_id": "",
                "final_message": {"message_key": "partial"},
                "score_messages": [],
            }],
            "valid_messages": [],
            "pending_messages": [{
                "message_key": "partial",
                "template_type": "weekday_ranking",
                "participants": [{
                    "input_id": "玩家",
                    "room_nickname": "玩家#5678",
                    "rank": 1,
                    "points": 8,
                    "is_confirmed": True,
                    "match_confidence": 1.0,
                }, {
                    "input_id": "EZUCPR",
                    "room_nickname": "",
                    "rank": 2,
                    "points": 7,
                    "is_confirmed": False,
                    "match_confidence": 0.0,
                    "pending_reason": "第2名与第7名重复：EZUCPR；仅计第7名",
                }],
            }],
            "deduplicated_messages": [],
            "rejected_messages": [],
        }
        state = _new_state()
        realtime._record_processing_outcomes([result], state)
        processed = state["processed_messages"][_message_state_key(ROOM, "partial")]
        self.assertEqual(processed["status"], "partially_scored")
        self.assertEqual(processed["captain"], "")

        config = {"feedback_destination": "source_room", "completed_pool": ["完成"]}
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        with tempfile.TemporaryDirectory() as directory:
            await send_completion_feedback(
                [RealtimeEvent("message", ROOM, "partial", 200)],
                config,
                [RoomRow("测试群", "2", ROOM)],
                notice,
                state,
                Path(directory) / "state.json",
                season="S4",
                previous_leaderboards={"S4": {}},
                current_leaderboards={"S4": {"玩家#5678": {
                    "points": 8, "games": 1,
                    "average_points": 8, "average_games": 1,
                }}},
                call=call,
            )

        self.assertEqual(len(sent), 1)
        self.assertIn("本车有效积分已经登记", sent[0]["message"])
        self.assertIn("队长：待确认", sent[0]["message"])
        self.assertIn("8(+8)  玩家#5678", sent[0]["message"])
        self.assertIn("待确认(+7)", sent[0]["message"])
        self.assertIn("待确认（第2名与第7名重复：EZUCPR；仅计第7名）", sent[0]["message"])

    async def test_batched_score_feedback_advances_totals_one_game_at_a_time(self) -> None:
        sent = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        events = [
            RealtimeEvent("message", NOTICE_ROOM, "third", 300),
            RealtimeEvent("message", NOTICE_ROOM, "first", 100),
            RealtimeEvent("message", NOTICE_ROOM, "second", 200),
        ]
        state = _new_state()
        for key, points in (("first", 8), ("second", 5), ("third", 1)):
            state["processed_messages"][_message_state_key(NOTICE_ROOM, key)] = {
                "status": "scored",
                "captain": "队长#1234",
                "participants": [{
                    "battle_id": "玩家#5678",
                    "points": points,
                    "average_points": points,
                    "rank": 9 - points,
                }],
            }
        config = {"feedback_destination": "source_and_notice", "completed_pool": ["完成"]}
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        with tempfile.TemporaryDirectory() as directory:
            await send_completion_feedback(
                events,
                config,
                [RoomRow("内幕群", "0", NOTICE_ROOM)],
                notice,
                state,
                Path(directory) / "state.json",
                season="S3",
                previous_leaderboards={"S3": {"玩家#5678": {
                    "points": 100, "games": 20,
                    "average_points": 100, "average_games": 20,
                }}},
                current_leaderboards={"S3": {"玩家#5678": {
                    "points": 114, "games": 23,
                    "average_points": 114, "average_games": 23,
                }}},
                call=call,
            )

        self.assertEqual(len(sent), 3)
        self.assertIn("108(+8)  玩家#5678", sent[0]["message"])
        self.assertIn("113(+5)  玩家#5678", sent[1]["message"])
        self.assertIn("114(+1)  玩家#5678", sent[2]["message"])
        self.assertTrue(all("场均分" not in row["message"] for row in sent))

    async def test_completion_feedback_does_not_claim_cloud_upload_during_quota_cooldown(self) -> None:
        sent = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        event = RealtimeEvent("message", ROOM, "quota-score", 200)
        state = _new_state()
        state["processed_messages"][_message_state_key(ROOM, "quota-score")] = {
            "status": "scored",
            "captain": "队长#1234",
            "participants": [{
                "battle_id": "玩家#5678", "points": 8, "average_points": 8, "rank": 1,
            }],
        }
        config = {"feedback_destination": "source_room", "completed_pool": ["上传完成"]}
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        with tempfile.TemporaryDirectory() as directory:
            await send_completion_feedback(
                [event], config, [RoomRow("测试群", "2", ROOM)], notice, state,
                Path(directory) / "state.json",
                season="S4",
                previous_leaderboards={"S4": {}},
                current_leaderboards={"S4": {"玩家#5678": {
                    "points": 8, "games": 1, "average_points": 8, "average_games": 1,
                }}},
                cloud_deferred_until=int(datetime(
                    2026, 9, 22, 8, 0, 5, tzinfo=ZoneInfo("Asia/Shanghai"),
                ).timestamp()),
                call=call,
            )

        self.assertEqual(len(sent), 1)
        self.assertIn("本车已完成本地登记", sent[0]["message"])
        self.assertIn("在线文档尚未同步", sent[0]["message"])
        self.assertIn("预计上传云文档：09-22 08:00 后", sent[0]["message"])
        self.assertNotIn("上传完成", sent[0]["message"])

    async def test_insider_score_skips_received_and_keeps_only_compact_completion(self) -> None:
        sent = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        config = {
            "feedback_destination": "source_and_notice",
            "received_pool": ["收到"],
            "completed_pool": ["完成"],
        }
        event = RealtimeEvent("message", NOTICE_ROOM, "insider-score", 200)
        state = _new_state()
        state["processed_messages"][_message_state_key(NOTICE_ROOM, "insider-score")] = {
            "status": "scored",
            "captain": "队长#1234",
            "participants": [{
                "battle_id": "玩家#5678", "points": 8, "average_points": 8, "rank": 1,
            }],
        }
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        room_rows = [RoomRow("内幕群", "内", NOTICE_ROOM)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            await send_immediate_feedback(
                [event], config, room_rows, notice, state, path, call=call,
            )
            await send_completion_feedback(
                [event], config, room_rows, notice, state, path,
                season="S3",
                previous_leaderboards={"S3": {}},
                current_leaderboards={"S3": {"玩家#5678": {
                    "points": 8, "games": 1, "average_points": 8, "average_games": 1,
                }}},
                call=call,
            )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["recipient_name"], NOTICE_ROOM)
        self.assertNotIn("场均分", sent[0]["message"])
        self.assertIn("积分(变化) 指挥官", sent[0]["message"])
        self.assertNotIn("at_user_name", sent[0])

    async def test_formal_delivery_has_no_preview_or_source_label(self) -> None:
        sent = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        config = {
            "feedback_destination": "source_and_notice",
            "completed_pool": ["完成"],
        }
        event = RealtimeEvent(
            "message", ROOM, "formal-score", 200,
            sender_mention_name="报分者",
        )
        state = _new_state()
        state["processed_messages"][_message_state_key(ROOM, "formal-score")] = {
            "status": "scored",
            "captain": "队长#1234",
            "participants": [{
                "battle_id": "玩家#5678", "points": 8, "average_points": 8, "rank": 1,
            }],
        }
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        with tempfile.TemporaryDirectory() as directory:
            await send_completion_feedback(
                [event], config, [RoomRow("测试群", "2", ROOM)], notice, state,
                Path(directory) / "state.json",
                season="S3",
                previous_leaderboards={"S3": {}},
                current_leaderboards={"S3": {"玩家#5678": {
                    "points": 8, "games": 1, "average_points": 8, "average_games": 1,
                }}},
                call=call,
            )
        self.assertEqual(sent[0]["recipient_name"], ROOM)
        self.assertFalse(sent[0]["message"].startswith("【"))
        self.assertNotIn("场均分", sent[0]["message"])
        self.assertNotIn("at_user_name", sent[0])
        self.assertEqual(len(sent), 1)

    async def test_immediate_report_and_recall_mention_source_sender(self) -> None:
        sent = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        config = {
            "feedback_destination": "source_and_notice",
            "received_pool": ["收到"],
            "completed_pool": ["完成"],
            "recall_pool": ["发现撤回"],
        }
        report = RealtimeEvent(
            "message", ROOM, "report", 199, sender_mention_name="报分者",
        )
        event = RealtimeEvent(
            "recall", ROOM, "score", 200, sender_mention_name="撤回者",
        )
        state = _new_state()
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            await send_immediate_feedback(
                [report], config, [RoomRow("测试群", "2", ROOM)], notice,
                state, state_path, call=call,
            )
            await send_immediate_feedback(
                [event], config, [RoomRow("测试群", "2", ROOM)], notice,
                state, state_path, call=call,
            )
            await send_completion_feedback(
                [event], config, [RoomRow("测试群", "2", ROOM)], notice,
                state, state_path,
                season="S3",
                previous_leaderboards={"S3": {}},
                current_leaderboards={"S3": {}},
                call=call,
            )
        self.assertEqual(
            [(item["recipient_name"], item["message"]) for item in sent],
            [
                (ROOM, "收到"),
                (ROOM, "发现撤回"),
                (NOTICE_ROOM, "【2群有撤回】\n发现撤回"),
            ],
        )
        self.assertEqual(sent[0]["at_user_name"], "报分者")
        self.assertEqual(sent[1]["at_user_name"], "撤回者")
        self.assertNotIn("at_user_name", sent[2])

    async def test_scored_recall_returns_recalculated_correction(self) -> None:
        sent = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        config = {"feedback_destination": "source_and_notice", "completed_pool": ["完成"]}
        event = RealtimeEvent(
            "recall", ROOM, "score", 200, sender_mention_name="撤回者",
        )
        state = _new_state()
        prior = {_message_state_key(ROOM, "score"): {
            "status": "scored",
            "captain": "队长#1234",
            "participants": [{
                "battle_id": "玩家#5678", "points": 8, "average_points": 8, "rank": 1,
            }],
        }}
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        with tempfile.TemporaryDirectory() as directory:
            await send_completion_feedback(
                [event], config, [RoomRow("测试群", "2", ROOM)], notice, state,
                Path(directory) / "state.json",
                season="S3",
                previous_leaderboards={"S3": {"玩家#5678": {
                    "points": 18, "games": 3, "average_points": 18, "average_games": 3,
                }}},
                current_leaderboards={"S3": {"玩家#5678": {
                    "points": 10, "games": 2, "average_points": 10, "average_games": 2,
                }}},
                prior_outcomes=prior,
                call=call,
            )
        self.assertEqual(sent[0]["recipient_name"], ROOM)
        self.assertTrue(sent[0]["message"].startswith("撤回后的积分和队长统计已经重新计算完成。"))
        self.assertIn("10(-8)  玩家#5678", sent[0]["message"])
        self.assertNotIn("at_user_name", sent[0])
        self.assertEqual(len(sent), 1)

    def test_recalled_rejection_is_not_an_anomaly(self) -> None:
        results = [{
            "room_username": ROOM,
            "room_short_name": "4",
            "car_table": [],
            "valid_messages": [],
            "pending_messages": [],
            "rejected_messages": [{
                "message_key": "score",
                "reason": "message_invalid:recalled",
            }],
        }]
        events = [
            RealtimeEvent("message", ROOM, "score", 200),
            RealtimeEvent("recall", ROOM, "score", 201),
        ]
        self.assertEqual(
            _event_anomalies(results, events, datetime(2026, 9, 9).date()),
            [],
        )

    def test_manually_voided_rejection_is_not_an_anomaly(self) -> None:
        results = [{
            "room_username": ROOM,
            "room_short_name": "4",
            "car_table": [],
            "valid_messages": [],
            "pending_messages": [],
            "rejected_messages": [{
                "message_key": "older-score",
                "reason": "message_invalid:manual_void",
            }],
        }]
        day = datetime(2026, 9, 9).date()
        self.assertEqual(_event_anomalies(results, [], day), [])
        self.assertEqual(_event_anomalies(
            results, [RealtimeEvent("manual_void", ROOM, "older-score", 200)], day,
        ), [])

    def test_recalled_rejection_stays_out_of_mixed_event_anomalies(self) -> None:
        results = [{
            "room_username": ROOM,
            "room_short_name": "4",
            "car_table": [],
            "valid_messages": [],
            "pending_messages": [],
            "rejected_messages": [
                {"message_key": "recalled", "reason": "message_invalid:recalled"},
                {"message_key": "broken", "reason": "entry_count:7"},
            ],
        }]
        events = [
            RealtimeEvent("recall", ROOM, "recalled", 200),
            RealtimeEvent("message", ROOM, "broken", 201),
        ]
        anomalies = _event_anomalies(results, events, datetime(2026, 9, 9).date())
        self.assertEqual(len(anomalies), 1)
        self.assertIn("msg-broken", anomalies[0]["location"])
        self.assertNotIn("recalled", str(anomalies))

    def test_rejected_score_anomaly_uses_plain_reason_sender_and_source(self) -> None:
        source = "八排内战车队 队长小明\n第一名：甲\n@萌友小鹿机器人"
        results = [{
            "room_username": ROOM,
            "room_short_name": "4",
            "car_table": [],
            "valid_messages": [],
            "pending_messages": [],
            "rejected_messages": [{
                "message_key": "broken",
                "reason": "participant_count_not_8",
                "details": [{"count": 7}],
                "sender_room_nickname": "小明#1234",
                "source_text": source,
            }],
        }]
        anomalies = _event_anomalies(
            results,
            [RealtimeEvent("message", ROOM, "broken", 201)],
            datetime(2026, 9, 9).date(),
        )
        self.assertEqual(len(anomalies), 1)
        row = anomalies[0]
        self.assertEqual(row["type"], "报分未形成车次")
        self.assertIn("名单人数不是 8 人（当前识别到 7 人）", row["detail"])
        self.assertIn("发送人（群昵称）：小明#1234", row["detail"])
        self.assertIn(f"发送原文：{source}", row["detail"])
        self.assertNotIn("participant_count_not_8", row["detail"])

    def test_rejected_score_anomaly_truncates_untrusted_source(self) -> None:
        source = "甲\x00" + "乙" * 300
        results = [{
            "room_username": ROOM,
            "room_short_name": "4",
            "car_table": [],
            "valid_messages": [],
            "pending_messages": [],
            "rejected_messages": [{
                "message_key": "broken",
                "reason": "entry_count:7",
                "sender_room_nickname": "小明",
                "source_text": source,
            }],
        }]
        anomaly = _event_anomalies(
            results,
            [RealtimeEvent("message", ROOM, "broken", 201)],
            datetime(2026, 9, 9).date(),
        )[0]
        self.assertIn("名单人数不是 8 人（当前识别到 7 人）", anomaly["detail"])
        self.assertNotIn("\x00", anomaly["detail"])
        self.assertIn("…", anomaly["detail"])

    def test_realtime_notice_keeps_three_original_texts_without_global_truncation(self) -> None:
        anomalies = [
            {
                "type": "报分未形成车次",
                "location": f"2026-09-09 / {index}群 / msg-{index}",
                "detail": (
                    "名单人数不是 8 人（当前识别到 7 人）\n"
                    f"发送人（群昵称）：报分者{index}\n"
                    f"发送原文：{'甲' * 260}"
                ),
            }
            for index in range(1, 4)
        ]
        text = realtime._realtime_anomaly_text("2026-09-09", anomalies, 8)
        self.assertLessEqual(len(text), 1800)
        for row in anomalies:
            self.assertIn(row["detail"], text)
        self.assertNotIn("另有", text)
        self.assertIn("本次发现：报分未形成车次 3", text)
        self.assertIn("1. [报分未形成车次]", text)
        self.assertIn("处理：请按消息 ID 或原文在对应群核对。", text)

    def test_mixed_config_and_message_batch_does_not_replay_old_rejection(self) -> None:
        results = [{
            "room_username": ROOM,
            "room_short_name": "2",
            "car_table": [],
            "valid_messages": [],
            "pending_messages": [],
            "rejected_messages": [
                {"message_key": "old", "reason": "entry_count:7"},
                {"message_key": "new", "reason": "entry_count:7"},
            ],
        }]

        anomalies = _event_anomalies(
            results,
            [
                RealtimeEvent("config", "", "digest", 200),
                RealtimeEvent("message", ROOM, "new", 201),
            ],
            datetime(2026, 9, 9).date(),
        )

        self.assertEqual(len(anomalies), 1)
        self.assertIn("msg-new", anomalies[0]["location"])

    def test_realtime_failure_notice_uses_retry_guidance_not_message_search(self) -> None:
        text = realtime._realtime_anomaly_text(
            "2026-09-12",
            [{
                "type": "实时分析失败",
                "location": "2026-09-12 / room@chatroom/msg-1",
                "detail": "实时重算失败（KdocsError）",
            }],
            8,
        )

        self.assertIn("本次发现：实时分析失败 1", text)
        self.assertIn("发布任务会自动重试", text)
        self.assertNotIn("按消息 ID 或原文", text)

    def test_config_only_reanalysis_does_not_resend_old_anomalies(self) -> None:
        results = [{
            "room_username": ROOM,
            "room_short_name": "2",
            "car_table": [],
            "valid_messages": [],
            "pending_messages": [],
            "rejected_messages": [{"message_key": "old", "reason": "entry_count:7"}],
        }]
        self.assertEqual(
            _event_anomalies(
                results,
                [RealtimeEvent("config", "", "digest", 200)],
                datetime(2026, 9, 9).date(),
            ),
            [],
        )

    async def test_realtime_anomaly_sends_text_without_attachment(self) -> None:
        anomalies = [{
            "type": "待确认车",
            "location": "2026-09-09 / 4群 / 4群-车01 / msg-1",
            "detail": "本车有 1 人次未登记：选手8",
        }]
        state = _new_state()
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            with mock.patch(
                "wechat_group_stats.realtime.notify_anomalies",
                new=mock.AsyncMock(return_value="sent"),
            ) as notify:
                result = await _send_anomalies(
                    "2026-09-09", anomalies, {"max_items": 8}, state, state_path,
                )
        self.assertEqual(result, "sent")
        kwargs = notify.await_args.kwargs
        self.assertNotIn("attachment", kwargs)
        self.assertIn("本车有 1 人次未登记：选手8", kwargs["text_override"])
        self.assertNotIn("输出文件", kwargs["text_override"])

    def test_pending_car_anomaly_names_only_that_car_missing_players(self) -> None:
        results = [{
            "room_username": ROOM,
            "room_short_name": "2",
            "car_table": [{
                "car_column": "车01_09-09_20-30",
                "scoring_status": "待确认：选手8",
                "pending_ids": ["选手8"],
                "captain_id": "队长",
                "captain_battle_id": "队长#1234",
                "final_message": {"message_key": "score"},
                "score_messages": [],
            }],
            "valid_messages": [],
            "pending_messages": [],
            "rejected_messages": [],
        }]
        anomalies = _event_anomalies(
            results,
            [RealtimeEvent("message", ROOM, "score", 200)],
            datetime(2026, 9, 9).date(),
        )
        self.assertEqual(len(anomalies), 1)
        self.assertEqual("本车有 1 人次未登记：选手8", anomalies[0]["detail"])
        self.assertNotIn("队长", anomalies[0]["detail"])

    def test_pending_car_notice_preserves_hold_and_captain_issues_without_repeating_players(self) -> None:
        car = {
            "scoring_status": "待确认：柒月十五", "pending_ids": ["柒月十五"],
            "captain_id": "队长", "captain_battle_id": "",
            "final_message": {"message_key": "score"},
        }
        result = {"room_username": ROOM, "car_table": [car]}
        def audit():
            return _event_anomalies([result], [], datetime(2026, 10, 10).date())
        issues = audit()
        self.assertEqual(sum(row["detail"].count("柒月十五") for row in issues), 1)
        self.assertEqual(issues[1]["detail"], "识别到昵称 队长，但没有唯一战网ID")
        car["captain_id"] = ""
        self.assertEqual(audit()[1]["detail"], "没有可用的队长信号")
        car["scoring_hold_reason"] = "仍使用旧报分对象"
        self.assertEqual(audit()[0]["detail"], "暂停计分：仍使用旧报分对象")
        self.assertEqual(audit()[0]["type"], "报分对象异常")
        car["scoring_hold_reason"] = ""
        car["pending_ids"] = []
        car["scoring_status"] = "待确认：模板结构不完整"
        self.assertEqual(audit()[0]["detail"], "待确认：模板结构不完整")

    def test_recall_feedback_distinguishes_unprocessed_and_scored(self) -> None:
        event = RealtimeEvent("recall", ROOM, "score", 200)
        state = _new_state()
        self.assertEqual(_recall_template_key(event, state), "recall_before_scoring")
        state["processed_messages"][_message_state_key(ROOM, "score")] = {
            "status": "scored", "updated_at": 300,
        }
        self.assertEqual(_recall_template_key(event, state), "recall_after_scoring")

    def test_recall_completion_shows_negative_car_delta(self) -> None:
        event = RealtimeEvent("recall", ROOM, "score", 200)
        state = _new_state()
        state["processed_messages"][_message_state_key(ROOM, "score")] = {
            "status": "scored",
            "captain": "队长#1234",
            "participants": [{
                "battle_id": "玩家#5678", "points": 8, "average_points": 8, "rank": 1,
            }],
        }
        text = completion_message(
            event,
            "完成",
            state,
            season="S3",
            previous_leaderboards={"S3": {}},
            current_leaderboards={"S3": {"玩家#5678": {
                "points": 2, "games": 1, "average_points": 2, "average_games": 1,
            }}},
            include_average=False,
        )
        self.assertTrue(text.endswith("2(-8)  玩家#5678"))

    def test_scheduled_message_is_due_once_inside_five_minute_window(self) -> None:
        config = {"scheduled": [{
            "id": "pinned_links", "times": ["12:00"], "intro_pool": ["提示"], "content": "公告",
        }]}
        state = _new_state()
        now = datetime(2026, 9, 9, 12, 0, 3, tzinfo=ZoneInfo("Asia/Shanghai"))
        due = due_scheduled_messages(now, config, state)
        self.assertEqual(due, [("scheduled:2026-09-09:pinned_links:12:00", "提示\n公告")])
        marker = __import__("hashlib").sha256(
            b"marker\0scheduled:2026-09-09:pinned_links:12:00"
        ).hexdigest()
        state["feedback_classifications"][marker] = "sent"
        self.assertEqual(due_scheduled_messages(now, config, state), [])

    async def test_scheduled_announcement_waits_until_it_leaves_latest_thirty_messages(self) -> None:
        """Extra announcement rooms stay separate from scoring room aliases."""
        extra_room = "333333333@chatroom"
        config = {
            "scheduled_destination": "managed_rooms",
            "scheduled_extra_rooms": [{
                "room_username": extra_room, "display_name": "双打3群",
            }],
            "scheduled": [{
                "id": "pinned_links", "times": ["12:00"],
                "intro_pool": ["提示"], "content": "公告",
            }],
        }
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        sent: list[dict[str, object]] = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        first = datetime(2026, 9, 9, 12, 0, 3, tzinfo=ZoneInfo("Asia/Shanghai"))
        second = first + timedelta(days=1)
        third = second + timedelta(days=1)
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "group_stats.db"
            writer = sqlite3.connect(database)
            writer.execute(
                """
                create table messages (
                    room_username text, created_at integer, is_valid integer,
                    is_self_sent integer, sender_username text,
                    local_type integer, content text, local_id integer default 0,
                    server_id text default '', message_key text default ''
                )
                """
            )
            writer.commit()
            writer.close()
            state = _new_state()
            state_path = Path(directory) / "state.json"
            room_rows = [
                RoomRow("积分2群", "2", ROOM),
                RoomRow("内幕0群", "0", NOTICE_ROOM),
            ]

            # No successful-announcement checkpoint means the first due slot
            # may send.  The checkpoint then survives service restarts.
            with mock.patch(
                "wechat_group_stats.realtime.time.time", return_value=int(first.timestamp()),
            ):
                await send_due_scheduled_messages(
                    first, config, room_rows, notice, state, state_path,
                    database=database, call=call,
                )
            self.assertEqual(
                [item["recipient_name"] for item in sent], [ROOM, extra_room],
            )
            self.assertEqual(
                set(state["scheduled_announcements"]),
                {f"pinned_links\0{ROOM}", f"pinned_links\0{extra_room}"},
            )
            # A service restart retains the successful-send checkpoints.
            state = load_state(state_path)

            writer = sqlite3.connect(database)
            baseline = int(first.timestamp())
            # Twenty-eight ordinary messages plus one bot message leave the
            # first announcement inside ROOM's latest 30.  Every message kind
            # counts.  Historical backfill remains outside the window.  The
            # extra room reaches exactly 30 and may send again.
            writer.executemany(
                "insert into messages (room_username, created_at, is_valid, is_self_sent, "
                "sender_username, local_type, content, local_id, message_key) "
                "values (?, ?, 1, 0, 'wxid-player', 1, '聊天', ?, ?)",
                [(ROOM, baseline + index + 1, index + 1, f'room-{index}') for index in range(28)]
                + [(ROOM, baseline - 3600, 1000 + index, f'old-{index}') for index in range(30)]
                + [(extra_room, baseline + index + 1, 2000 + index, f'extra-{index}') for index in range(30)],
            )
            writer.execute(
                "insert into messages (room_username, created_at, is_valid, is_self_sent, "
                "sender_username, local_type, content, local_id, message_key) "
                "values (?, ?, 1, 1, 'wxid-bot', 1, '机器人其他消息', 29, 'room-bot')",
                (ROOM, baseline + 29),
            )
            # The collector can first mirror a self-send under ``local:<id>``
            # and later under its server ID.  Both rows are one visible message.
            writer.execute(
                "insert into messages (room_username, created_at, is_valid, is_self_sent, "
                "sender_username, local_type, content, local_id, server_id, message_key) "
                "values (?, ?, 1, 1, 'wxid-bot', 1, '机器人其他消息', "
                "29, '9988', '9988')",
                (ROOM, baseline + 29),
            )
            writer.commit()
            writer.close()
            with mock.patch("wechat_group_stats.realtime.time.time", return_value=int(second.timestamp())):
                await send_due_scheduled_messages(
                    second, config, room_rows, notice, state, state_path,
                    database=database, call=call,
                )
            self.assertEqual(
                [item["recipient_name"] for item in sent], [ROOM, extra_room, extra_room],
            )
            self.assertEqual(
                state["scheduled_announcements"][f"pinned_links\0{ROOM}"]["sent_at"],
                baseline,
            )
            self.assertEqual(
                state["scheduled_announcements"][f"pinned_links\0{extra_room}"]["sent_at"],
                int(second.timestamp()),
            )

            writer = sqlite3.connect(database)
            writer.execute(
                "insert into messages (room_username, created_at, is_valid, is_self_sent, "
                "sender_username, local_type, content, local_id, message_key) "
                "values (?, ?, 1, 0, '', 10000, '第三十条', 30, 'room-system')",
                (ROOM, baseline + 30),
            )
            writer.commit()
            writer.close()
            with mock.patch("wechat_group_stats.realtime.time.time", return_value=int(third.timestamp())):
                await send_due_scheduled_messages(
                    third, config, room_rows, notice, state, state_path,
                    database=database, call=call,
                )
        self.assertEqual(
            [item["recipient_name"] for item in sent],
            [ROOM, extra_room, extra_room, ROOM],
        )

    async def test_scheduled_announcement_resends_when_body_changes_inside_window(self) -> None:
        """An edited announcement must not wait for thirty unrelated messages."""
        config = {
            "scheduled_destination": "managed_rooms",
            "scheduled": [{
                "id": "pinned_links", "times": ["12:00"],
                "intro_pool": ["提示"], "content": "公告",
            }],
        }
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        sent: list[dict[str, object]] = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        first = datetime(2026, 9, 9, 12, 0, 3, tzinfo=ZoneInfo("Asia/Shanghai"))
        second = first + timedelta(days=1)
        third = second + timedelta(days=1)
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "group_stats.db"
            writer = sqlite3.connect(database)
            writer.execute(
                """
                create table messages (
                    room_username text, created_at integer, is_valid integer,
                    is_self_sent integer, sender_username text,
                    local_type integer, content text, local_id integer default 0,
                    server_id text default '', message_key text default ''
                )
                """
            )
            writer.commit()
            writer.close()
            state = _new_state()
            state_path = Path(directory) / "state.json"
            room_rows = [RoomRow("积分2群", "2", ROOM)]

            with mock.patch(
                "wechat_group_stats.realtime.time.time", return_value=int(first.timestamp()),
            ):
                await send_due_scheduled_messages(
                    first, config, room_rows, notice, state, state_path,
                    database=database, call=call,
                )
            self.assertEqual([item["recipient_name"] for item in sent], [ROOM])
            checkpoint_key = f"pinned_links\0{ROOM}"
            self.assertEqual(
                state["scheduled_announcements"][checkpoint_key]["content_sha256"],
                realtime._announcement_body_digest("公告"),
            )
            # The digest survives a service restart, so the comparison above is
            # never dependent on this process staying alive.
            self.assertEqual(
                load_state(state_path)["scheduled_announcements"][checkpoint_key]["content_sha256"],
                realtime._announcement_body_digest("公告"),
            )

            writer = sqlite3.connect(database)
            baseline = int(first.timestamp())
            writer.executemany(
                "insert into messages (room_username, created_at, is_valid, is_self_sent, "
                "sender_username, local_type, content, local_id, message_key) "
                "values (?, ?, 1, 0, 'wxid-player', 1, '聊天', ?, ?)",
                [(ROOM, baseline + index + 1, index + 1, f'room-{index}') for index in range(28)],
            )
            writer.commit()
            writer.close()

            # The same body while the last announcement is still inside the
            # latest thirty messages stays a no-op.
            with mock.patch(
                "wechat_group_stats.realtime.time.time", return_value=int(second.timestamp()),
            ):
                await send_due_scheduled_messages(
                    second, config, room_rows, notice, state, state_path,
                    database=database, call=call,
                )
            self.assertEqual([item["recipient_name"] for item in sent], [ROOM])

            # An edited body re-sends immediately and then settles again.
            config["scheduled"][0]["content"] = "公告2"
            with mock.patch(
                "wechat_group_stats.realtime.time.time", return_value=int(third.timestamp()),
            ):
                await send_due_scheduled_messages(
                    third, config, room_rows, notice, state, state_path,
                    database=database, call=call,
                )
        self.assertEqual([item["recipient_name"] for item in sent], [ROOM, ROOM])
        self.assertEqual(
            state["scheduled_announcements"][checkpoint_key]["content_sha256"],
            realtime._announcement_body_digest("公告2"),
        )

    async def test_scheduled_announcement_legacy_checkpoint_uses_landed_message(self) -> None:
        """A checkpoint without a digest falls back to the recorded landing row."""
        changed_room = "111111111@chatroom"
        same_room = "222222222@chatroom"
        unknown_room = "333333333@chatroom"
        foreign_room = "444444444@chatroom"
        config = {
            "scheduled_destination": "managed_rooms",
            "scheduled": [{
                "id": "pinned_links", "times": ["12:00"],
                "intro_pool": ["提示"], "content": "新公告",
            }],
        }
        notice = {
            "recipient_type": "chatroom",
            "recipient_name": "内幕群",
            "recipient_username": NOTICE_ROOM,
        }
        sent: list[dict[str, object]] = []

        async def call(_name, args):
            if args["dry_run"]:
                return {
                    "status": "dry_run",
                    "resolved": {"username": args["recipient_name"], "is_chatroom": True},
                }
            sent.append(dict(args))
            return {"status": "executed", "completed": True, "result": {"ok": True}}

        now = datetime(2026, 9, 9, 12, 0, 3, tzinfo=ZoneInfo("Asia/Shanghai"))
        baseline = int(now.timestamp())
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "group_stats.db"
            writer = sqlite3.connect(database)
            writer.execute(
                """
                create table messages (
                    room_username text, created_at integer, is_valid integer,
                    is_self_sent integer, sender_username text,
                    local_type integer, content text, local_id integer default 0,
                    server_id text default '', message_key text default ''
                )
                """
            )
            rowids: dict[str, int] = {}
            for room, landed in (
                (changed_room, "提示\n旧公告"),
                (same_room, "提示\n新公告"),
            ):
                cursor = writer.execute(
                    "insert into messages (room_username, created_at, is_valid, is_self_sent, "
                    "sender_username, local_type, content, local_id, message_key) "
                    "values (?, ?, 1, 1, 'wxid-bot', 1, ?, 1, ?)",
                    (room, baseline, landed, f"bot-{room}"),
                )
                rowids[room] = int(cursor.lastrowid)
                writer.executemany(
                    "insert into messages (room_username, created_at, is_valid, is_self_sent, "
                    "sender_username, local_type, content, local_id, message_key) "
                    "values (?, ?, 1, 0, 'wxid-player', 1, '聊天', ?, ?)",
                    [(room, baseline + index + 1, index + 2, f"chat-{room}-{index}") for index in range(3)],
                )
            # The recorded row belongs to somebody else, so it cannot certify
            # what this service last announced.
            cursor = writer.execute(
                "insert into messages (room_username, created_at, is_valid, is_self_sent, "
                "sender_username, local_type, content, local_id, message_key) "
                "values (?, ?, 1, 0, 'wxid-other', 1, '别人的聊天', 1, ?)",
                (foreign_room, baseline, f"other-{foreign_room}"),
            )
            rowids[foreign_room] = int(cursor.lastrowid)
            writer.commit()
            writer.close()

            state = _new_state()
            state_path = Path(directory) / "state.json"
            state["scheduled_announcements"] = {
                f"pinned_links\0{changed_room}": {
                    "sent_at": baseline, "message_rowid": rowids[changed_room],
                },
                f"pinned_links\0{same_room}": {
                    "sent_at": baseline, "message_rowid": rowids[same_room],
                },
                # The recorded row no longer exists, so nothing is provable and
                # the announcement must not be repeated.
                f"pinned_links\0{unknown_room}": {
                    "sent_at": baseline, "message_rowid": 999_999,
                },
                # Neither does a row that this account did not send.
                f"pinned_links\0{foreign_room}": {
                    "sent_at": baseline, "message_rowid": rowids[foreign_room],
                },
            }
            room_rows = [
                RoomRow("已改群", "1", changed_room),
                RoomRow("未改群", "2", same_room),
                RoomRow("未知群", "3", unknown_room),
                RoomRow("他人消息群", "4", foreign_room),
            ]
            with mock.patch(
                "wechat_group_stats.realtime.time.time", return_value=baseline,
            ):
                await send_due_scheduled_messages(
                    now, config, room_rows, notice, state, state_path,
                    database=database, call=call,
                )
        self.assertEqual([item["recipient_name"] for item in sent], [changed_room])
        self.assertEqual(
            state["scheduled_announcements"][f"pinned_links\0{changed_room}"]["content_sha256"],
            realtime._announcement_body_digest("新公告"),
        )
        self.assertNotIn(
            "content_sha256",
            state["scheduled_announcements"][f"pinned_links\0{unknown_room}"],
        )
        self.assertNotIn(
            "content_sha256",
            state["scheduled_announcements"][f"pinned_links\0{foreign_room}"],
        )
