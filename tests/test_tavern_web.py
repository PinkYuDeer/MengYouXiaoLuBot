from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

from wechat_group_stats.points import (
    Member,
    MemberIndex,
    _template_header,
    normalize_identifier,
    parse_score_message,
)
from wechat_group_stats.tavern_web import (
    DATABASE_APPLICATION_ID,
    MAX_BODY_BYTES,
    SESSION_COOKIE,
    SESSION_SECONDS,
    RoomStore,
    TavernError,
    create_app,
    generate_result_text,
    normalize_battletag,
    normalize_room_title,
)


class RoomStoreTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database = Path(self.directory.name) / "tavern.db"
        self.now = [1_800_000_000.0]
        self.store = RoomStore(self.database, clock=lambda: self.now[0])
        self.captain, self.captain_token = self.store.create_session("队长#1000")

    def tearDown(self):
        self.directory.cleanup()

    def create_room(self, mode="solo", group="1", title="欢乐局 第1车"):
        return self.store.create_room(self.captain_token, title=title, group=group, mode=mode)

    def filled_room(self, mode="solo", group="1", count=8):
        room = self.create_room(mode=mode, group=group)
        tokens = [self.captain_token]
        for index in range(1, count):
            _, token = self.store.create_session(f"选手{index}#{1000 + index}")
            room = self.store.action(token, room["id"], action="join", revision=room["revision"])
            tokens.append(token)
        return room, tokens

    def started_room(self, mode="solo", group="1"):
        room, tokens = self.filled_room(mode, group)
        return self.store.action(self.captain_token, room["id"], action="start", revision=room["revision"]), tokens

    def finished_room(self, mode="solo", group="1"):
        room, tokens = self.started_room(mode, group)
        targets = [str(index) for index in range(3)] if mode == "doubles" else [player["id"] for player in room["players"][:7]]
        for target in targets:
            room = self.store.action(self.captain_token, room["id"], action="eliminate", revision=room["revision"], target=target)
        return self.store.action(self.captain_token, room["id"], action="finish", revision=room["revision"]), tokens

    def assert_error(self, code, operation, *args, **kwargs):
        with self.assertRaises(TavernError) as caught:
            operation(*args, **kwargs)
        self.assertEqual(caught.exception.status_code, code)
        return str(caught.exception)

    def test_profile_normalization_hash_only_storage_and_expiry(self):
        profile, token = self.store.create_session("萌友＃１２３４")
        self.assertEqual(profile["battletag"], "萌友#1234")
        self.assertEqual(self.store.session(token), profile)
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute("SELECT token_hash, expires_at FROM sessions WHERE id = ?", (profile["id"],)).fetchone()
            self.assertEqual(len(row[0]), 64)
            self.assertNotEqual(row[0], token)
            self.assertEqual(row[1], int(self.now[0]) + SESSION_SECONDS)
            self.assertEqual(connection.execute("PRAGMA application_id").fetchone()[0], DATABASE_APPLICATION_ID)
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.now[0] += SESSION_SECONDS
        self.assertIsNone(self.store.session(token))
        self.assertIsNone(self.store.session(profile["id"]))
        self.assert_error(401, self.store.create_room, token, title="过期", group="1", mode="solo")

    def test_battletag_rejects_pollution_and_invalid_shapes(self):
        for bad in [None, 2, "无编号", "甲#", "甲#abc", "甲#12#34", "甲 乙#12", "甲@乙#12", "甲＠乙＃12", "甲\n#12", "甲\t#12", "甲\u202e#12", "甲\u2028#12", "甲\ud800#12", "甲" * 64 + "#1"]:
            with self.subTest(bad=repr(bad)):
                self.assert_error(400, normalize_battletag, bad)
        self.assertEqual(normalize_battletag("  玩家#1  "), "玩家#1")

    def test_existing_unrelated_database_is_never_modified(self):
        other = Path(self.directory.name) / "unrelated.db"
        with closing(sqlite3.connect(other)) as connection:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
        original = other.read_bytes()
        with self.assertRaisesRegex(ValueError, "不会修改已有文件"):
            RoomStore(other)
        self.assertEqual(other.read_bytes(), original)
        with self.assertRaisesRegex(ValueError, "微信采集"):
            RoomStore(Path(self.directory.name) / "wechat-ai" / "group_stats.db")

    def test_identity_change_and_logout_are_blocked_while_in_room(self):
        room = self.create_room()
        self.assertEqual(self.store.create_session("队长#1000", self.captain_token)[0], self.captain)
        self.assert_error(409, self.store.create_session, "别人#2000", self.captain_token)
        self.assert_error(409, self.store.delete_session, self.captain_token)
        self.store.action(self.captain_token, room["id"], action="cancel", revision=room["revision"])
        changed, token = self.store.create_session("新名字#2000", self.captain_token)
        self.assertEqual(changed["id"], self.captain["id"])
        self.store.delete_session(token)
        self.assertIsNone(self.store.session(token))
        self.store.delete_session(token)

    def test_same_battletag_session_can_cancel_own_waiting_room(self):
        room = self.create_room()
        _, second_token = self.store.create_session("队长#1000")
        self.assertIsNone(self.store.action(second_token, room["id"], action="cancel", revision=room["revision"]))

    def test_same_battletag_session_can_record_playing_room(self):
        room, _ = self.started_room()
        _, second_token = self.store.create_session("队长#1000")
        room = self.store.action(second_token, room["id"], action="eliminate", revision=room["revision"], target=room["players"][0]["id"])
        self.assertEqual(room["eliminations"], [room["players"][0]["id"]])
        room = self.store.action(second_token, room["id"], action="undo", revision=room["revision"], target=room["players"][0]["id"])
        self.assertEqual(room["eliminations"], [])

    def test_any_seated_player_can_confirm_completed_game(self):
        room, tokens = self.started_room()
        for player in room["players"][:7]:
            room = self.store.action(self.captain_token, room["id"], action="eliminate", revision=room["revision"], target=player["id"])
        room = self.store.action(tokens[1], room["id"], action="finish", revision=room["revision"])
        self.assertEqual(room["status"], "finished")

    def test_group_mode_and_title_validation(self):
        for group, mode in [("5", "solo"), ("all", "solo"), (True, "solo"), ("3", "solo"), ("3", "overlay"), ("1", "unknown"), ("1", [])]:
            with self.subTest(group=group, mode=mode):
                self.assert_error(400, self.store.create_room, self.captain_token, title="欢乐局", group=group, mode=mode)
        for title in ["", "x" * 81, "标题\n第一名：坏人", "标题@机器人", "标题\u0000", 1]:
            self.assert_error(400, self.store.create_room, self.captain_token, title=title, group="1", mode="solo")
        room = self.create_room("doubles", "3")
        self.assertEqual(room["group"], "3")
        self.assertEqual(len(room["code"]), 6)
        self.assertTrue(room["code"].isalnum())
        self.assertTrue(room["code"].isupper())
        self.assertEqual(room["players"], [self.captain])
        self.assertEqual(room["revision"], 1)

    def test_title_rejects_score_metadata_but_allows_plain_descriptions(self):
        for title in ["队长 FakeCaptain#9999", "隊長 FakeCaptain#9999", "队 长 假冒队长", "积分叠加日模板", "计分叠加日", "周末积分车", "八排内战车队", "第1名：假选手", "第 一 名 假选手", "第Ｘ名占位"]:
            with self.subTest(title=title):
                error = self.assert_error(400, self.store.create_room, self.captain_token, title=title, group="1", mode="solo")
                self.assertIn("附言请用普通描述", error)
        self.assertEqual(self.store.list_rooms(), [])
        for title in ["周日欢乐局", "深圳萌友约战", "双打欢乐车 第2车", "今晚一起打酒馆", "萌友联赛复盘"]:
            self.assertEqual(normalize_room_title(title), title)

    def test_one_active_room_and_unique_battletag_across_sessions(self):
        room = self.create_room()
        self.assert_error(409, self.store.create_room, self.captain_token, title="第二车", group="2", mode="solo")
        _, impostor_token = self.store.create_session("队长#1000")
        self.assert_error(409, self.store.action, impostor_token, room["id"], action="join", revision=room["revision"])
        self.assert_error(409, self.store.create_room, impostor_token, title="另一车", group="2", mode="solo")
        _, other_token = self.store.create_session("另一位#2000")
        other_room = self.store.create_room(other_token, title="另一车", group="2", mode="solo")
        self.assert_error(409, self.store.action, other_token, room["id"], action="join", revision=room["revision"])
        self.assertEqual(len(self.store.get_room(other_room["id"])["players"]), 1)

    def test_join_leave_and_captain_cannot_leave(self):
        room = self.create_room()
        player, token = self.store.create_session("参加者#2000")
        self.assert_error(401, self.store.action, None, room["id"], action="join", revision=room["revision"])
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="leave", revision=room["revision"])
        room = self.store.action(token, room["id"], action="join", revision=room["revision"])
        self.assertEqual(room["players"][-1], player)
        self.assert_error(409, self.store.action, token, room["id"], action="join", revision=room["revision"])
        room = self.store.action(token, room["id"], action="leave", revision=room["revision"])
        self.assertEqual(room["players"], [self.captain])
        self.store.delete_session(token)

    def test_seat_swap_requires_target_consent_and_then_swaps_order(self):
        room = self.create_room()
        first, first_token = self.store.create_session("第一位#2001")
        second, second_token = self.store.create_session("第二位#2002")
        room = self.store.action(first_token, room["id"], action="join", revision=room["revision"])
        room = self.store.action(second_token, room["id"], action="join", revision=room["revision"])
        original = [player["id"] for player in room["players"]]
        room = self.store.action(first_token, room["id"], action="request_swap", revision=room["revision"], target=second["id"])
        request = self.store.get_room(room["id"], first_token)["swap_requests"][0]
        self.assertEqual([player["id"] for player in room["players"]], original)
        self.assertEqual(self.store.get_room(room["id"], second_token)["swap_requests"][0]["requester_tag"], first["battletag"])
        room = self.store.action(second_token, room["id"], action="respond_swap", revision=room["revision"], target="accept", request_id=request["id"])
        self.assertEqual([player["id"] for player in room["players"]], [original[0], original[2], original[1]])
        self.assertEqual(room["swap_requests"], [])

    def test_same_battletag_session_inherits_room_membership(self):
        room = self.create_room()
        original, original_token = self.store.create_session("同名玩家#2001")
        room = self.store.action(original_token, room["id"], action="join", revision=room["revision"])
        _, refreshed_token = self.store.create_session("同名玩家#2001")
        refreshed_room = self.store.get_room(room["id"], refreshed_token)
        self.assertEqual(refreshed_room["swap_requests"], [])
        self.assert_error(409, self.store.action, refreshed_token, room["id"], action="join", revision=room["revision"])
        room = self.store.action(refreshed_token, room["id"], action="leave", revision=room["revision"])
        self.assertNotIn(original["id"], [player["id"] for player in room["players"]])

    def test_stale_revision_and_invalid_mutation_do_not_write(self):
        room = self.create_room()
        _, token = self.store.create_session("参加者#2000")
        updated = self.store.action(token, room["id"], action="join", revision=room["revision"])
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="cancel", revision=room["revision"])
        for revision in [True, None, "2", 0, -1, 2.0]:
            self.assert_error(400, self.store.action, self.captain_token, room["id"], action="cancel", revision=revision)
        self.assert_error(400, self.store.action, self.captain_token, room["id"], action="unknown", revision=updated["revision"])
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="start", revision=updated["revision"])
        self.assertEqual(self.store.get_room(room["id"]), updated)

    def test_two_concurrent_players_cannot_both_take_last_seat(self):
        room, _ = self.filled_room(count=7)
        tokens = [self.store.create_session(f"抢位{i}#{2000 + i}")[1] for i in range(2)]
        barrier = threading.Barrier(2)

        def join(token):
            barrier.wait(timeout=5)
            try:
                return self.store.action(token, room["id"], action="join", revision=room["revision"])
            except TavernError as error:
                return error

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(join, tokens))
        self.assertEqual(sum(isinstance(item, dict) for item in outcomes), 1)
        failures = [item for item in outcomes if isinstance(item, TavernError)]
        self.assertEqual(failures[0].status_code, 409)
        updated = self.store.get_room(room["id"])
        self.assertEqual(len(updated["players"]), 8)
        self.assertEqual(updated["revision"], room["revision"] + 1)
        self.assertEqual(len({player["id"] for player in updated["players"]}), 8)

    def test_captain_permissions_cannot_be_forged_by_name_or_id(self):
        room, tokens = self.filled_room()
        for token in [tokens[1]]:
            for action in ["start", "shuffle"]:
                self.assert_error(403, self.store.action, token, room["id"], action=action, revision=room["revision"])
        self.assert_error(401, self.store.action, self.captain["id"], room["id"], action="start", revision=room["revision"])
        self.assertEqual(self.store.get_room(room["id"]), room)
        room = self.store.action(self.captain_token, room["id"], action="start", revision=room["revision"])
        room = self.store.action(tokens[1], room["id"], action="eliminate", revision=room["revision"], target=room["players"][1]["id"])
        self.assertEqual(room["eliminations"], [room["players"][1]["id"]])
        _, outsider_token = self.store.create_session("旁观者#9999")
        self.assert_error(403, self.store.action, outsider_token, room["id"], action="eliminate", revision=room["revision"], target=room["players"][2]["id"])

    def test_same_battletag_session_can_start_waiting_room(self):
        room, _ = self.filled_room()
        _, refreshed_token = self.store.create_session(self.captain["battletag"])
        room = self.store.action(refreshed_token, room["id"], action="start", revision=room["revision"])
        self.assertEqual(room["status"], "playing")

    def test_captain_can_kick_waiting_player_but_not_after_start(self):
        room, tokens = self.filled_room(count=3)
        kicked_id = room["players"][1]["id"]
        room = self.store.action(self.captain_token, room["id"], action="kick", revision=room["revision"], target=kicked_id)
        self.assertNotIn(kicked_id, [player["id"] for player in room["players"]])
        self.assertEqual(room["teams"], [])
        room = self.store.action(tokens[1], room["id"], action="join", revision=room["revision"])
        self.assertIn(kicked_id, [player["id"] for player in room["players"]])
        self.store.action(self.captain_token, room["id"], action="cancel", revision=room["revision"])
        room, _ = self.filled_room()
        room = self.store.action(self.captain_token, room["id"], action="start", revision=room["revision"])
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="kick", revision=room["revision"], target=room["players"][1]["id"])

    def test_same_battletag_session_can_kick_waiting_player(self):
        room, _ = self.filled_room(count=2)
        _, refreshed_token = self.store.create_session(self.captain["battletag"])
        kicked_id = room["players"][1]["id"]
        room = self.store.action(refreshed_token, room["id"], action="kick", revision=room["revision"], target=kicked_id)
        self.assertEqual([player["id"] for player in room["players"]], [self.captain["id"]])

    def test_start_freezes_roster_and_validates_all_eight_seats(self):
        room, tokens = self.started_room()
        self.assertEqual(room["status"], "playing")
        self.assertIsNotNone(room["started_at"])
        self.assertEqual(room["teams"], [])
        _, token = self.store.create_session("迟来者#2222")
        for action, actor in [("join", token), ("leave", tokens[1]), ("start", self.captain_token), ("cancel", self.captain_token)]:
            self.assert_error(409, self.store.action, actor, room["id"], action=action, revision=room["revision"])

    def test_default_pairs_and_secure_shuffle_are_retained_at_start(self):
        room, _ = self.filled_room("overlay")
        ids = [player["id"] for player in room["players"]]
        with patch("wechat_group_stats.tavern_web.secrets.SystemRandom") as random:
            random.return_value.shuffle.side_effect = lambda values: values.reverse()
            room = self.store.action(self.captain_token, room["id"], action="shuffle", revision=room["revision"])
            random.return_value.shuffle.assert_called_once()
        self.assertEqual(room["teams"], [ids[6:8][::-1], ids[4:6][::-1], ids[2:4][::-1], ids[0:2][::-1]])
        teams = room["teams"]
        room = self.store.action(self.captain_token, room["id"], action="start", revision=room["revision"])
        self.assertEqual(room["teams"], teams)

    def test_first_start_assigns_adjacent_pairs(self):
        room, _ = self.started_room("doubles", "3")
        ids = [player["id"] for player in room["players"]]
        self.assertEqual(room["teams"], [ids[0:2], ids[2:4], ids[4:6], ids[6:8]])

    def test_eliminations_undo_completion_and_automatic_winner(self):
        room, _ = self.started_room()
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="undo", revision=room["revision"])
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="finish", revision=room["revision"])
        self.assert_error(400, self.store.action, self.captain_token, room["id"], action="eliminate", revision=room["revision"], target="foreign")
        first = room["players"][0]["id"]
        room = self.store.action(self.captain_token, room["id"], action="eliminate", revision=room["revision"], target=first)
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="eliminate", revision=room["revision"], target=first)
        room = self.store.action(self.captain_token, room["id"], action="undo", revision=room["revision"])
        self.assertEqual(room["eliminations"], [])
        for player in room["players"][:7]:
            room = self.store.action(self.captain_token, room["id"], action="eliminate", revision=room["revision"], target=player["id"])
        winner = room["players"][-1]
        self.assertIn(f"第一名：{winner['battletag']}", generate_result_text(room))
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="eliminate", revision=room["revision"], target=winner["id"])
        room = self.store.action(self.captain_token, room["id"], action="finish", revision=room["revision"])
        self.assertEqual(room["status"], "finished")
        self.assertIsNotNone(room["finished_at"])
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="finish", revision=room["revision"])
        self.assert_error(409, self.store.action, self.captain_token, room["id"], action="undo", revision=room["revision"])

    def test_solo_report_has_all_eight_ranks_and_full_battletags(self):
        room, _ = self.finished_room()
        lines = room["result_text"].splitlines()
        self.assertEqual(lines[:2], [f"八排内战 欢乐局 第1车 车{room['code']}", "队长 队长#1000"])
        self.assertEqual(lines[2:10], [
            "第一名：选手7#1007", "第二名：选手6#1006", "第三名：选手5#1005", "第四名：选手4#1004",
            "第五名：选手3#1003", "第六名：选手2#1002", "第七名：选手1#1001", "第八名：队长#1000",
        ])
        self.assertEqual(lines[-1], "@萌友小鹿机器人")

    def test_overlay_report_preserves_pairs_and_individual_eight_to_one_scores(self):
        room, _ = self.finished_room("overlay")
        self.assertEqual(room["result_text"].splitlines(), [
            f"积分叠加日模板 欢乐局 第1车 车{room['code']} 队长 队长#1000",
            "队长#1000 1  选手1#1001 2", "选手2#1002 3  选手3#1003 4",
            "选手4#1004 5  选手5#1005 6", "选手6#1006 7  选手7#1007 8", "@萌友小鹿机器人",
        ])

    def test_doubles_report_has_four_shared_ranks_in_eight_player_lines(self):
        room, _ = self.finished_room("doubles", "3")
        self.assertEqual(room["result_text"].splitlines(), [
            f"八排双打 欢乐局 第1车 车{room['code']}", "队长 队长#1000",
            "第一名：选手6#1006", "第一名：选手7#1007", "第二名：选手4#1004", "第二名：选手5#1005",
            "第三名：选手2#1002", "第三名：选手3#1003", "第四名：队长#1000", "第四名：选手1#1001",
            "@萌友小鹿机器人",
        ])

    def test_generated_reports_roundtrip_through_actual_scoring_parser(self):
        self.captain, _ = self.store.create_session("RealCaptain#1000", self.captain_token)
        expected_types = {"solo": "weekday_ranking", "overlay": "weekend_overlay", "doubles": "doubles_ranking"}
        for mode in ["solo", "overlay", "doubles"]:
            with self.subTest(mode=mode):
                room, _ = self.finished_room(mode, "3" if mode == "doubles" else "1")
                members = [Member(player["id"], player["battletag"], "", "", "", True) for player in room["players"]]
                text = room["result_text"]
                row = {"message_key": room["id"], "sender_username": self.captain["id"],
                       "sender_room_nickname": self.captain["battletag"], "content": text,
                       "raw_content": f"synthetic-sender:\n{text}", "created_at": int(self.now[0])}
                record = parse_score_message(row, MemberIndex(members))
                self.assertEqual(record.template_type, expected_types[mode])
                self.assertEqual(len(record.entries), 8)
                self.assertEqual({entry.member.username for entry in record.entries}, {player["id"] for player in room["players"]})
                self.assertTrue(all(entry.is_confirmed for entry in record.entries))
                self.assertEqual(_template_header(text)[1], normalize_identifier("RealCaptain"))
                self.assertIn(room["code"].casefold(), record.title_signature)
                if mode == "doubles":
                    expected = {player["id"]: (4 - index // 2, 2 + 2 * (index // 2)) for index, player in enumerate(room["players"])}
                else:
                    expected = {player["id"]: (8 - index, index + 1) for index, player in enumerate(room["players"])}
                    if mode == "overlay":
                        for team in room["teams"]:
                            pair_points = sum(expected[player_id][1] for player_id in team)
                            for player_id in team:
                                expected[player_id] = (expected[player_id][0], pair_points)
                self.assertEqual({entry.member.username: (entry.rank, entry.points) for entry in record.entries}, expected)

    def test_doubles_elimination_accepts_only_team_index_strings(self):
        room, _ = self.started_room("doubles", "3")
        for target in [0, "4", "-1", room["players"][0]["id"], None]:
            self.assert_error(400, self.store.action, self.captain_token, room["id"], action="eliminate", revision=room["revision"], target=target)
        self.assertEqual(self.store.get_room(room["id"]), room)

    def test_history_filters_finished_rooms_and_keeps_snapshots_after_logout(self):
        finished, _ = self.finished_room("overlay")
        self.store.delete_session(self.captain_token)
        _, replacement = self.store.create_session("新队长#9876")
        active = self.store.create_room(replacement, title="下一车", group="2", mode="solo")
        self.assertEqual(self.store.list_rooms(), [active])
        self.assertEqual(self.store.list_rooms(history=True), [finished])
        self.assertEqual(self.store.list_rooms(history=True, group="2"), [])
        self.assertEqual(self.store.list_rooms(group="1"), [])
        self.assertEqual(self.store.get_room(finished["id"])["captain_tag"], "队长#1000")
        reopened = RoomStore(self.database, clock=lambda: self.now[0])
        self.assertEqual(reopened.get_room(finished["id"]), finished)

    def test_cancel_removes_only_waiting_room(self):
        room = self.create_room()
        self.assertIsNone(self.store.action(self.captain_token, room["id"], action="cancel", revision=room["revision"]))
        self.assertEqual(self.store.list_rooms(), [])
        self.assert_error(404, self.store.get_room, room["id"])


class TavernApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.static = self.root / "public"
        self.static.mkdir()
        (self.static / "index.html").write_text("<!doctype html><title>Tavern</title>", encoding="utf-8")
        (self.static / "app.js").write_text("console.log('tavern');", encoding="utf-8")
        (self.root / "private.txt").write_text("outside-static-secret", encoding="utf-8")
        self.app = create_app(self.root / "tavern.db", static_directory=self.static)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://testserver",
                                       headers={"Origin": "http://testserver"})

    async def asyncTearDown(self):
        await self.client.aclose()
        self.directory.cleanup()

    async def login(self, battletag="测试队长#1234"):
        response = await self.client.post("/api/session", json={"battletag": battletag})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["profile"]

    async def room(self):
        await self.login()
        response = await self.client.post("/api/rooms", json={"title": "今晚欢乐局", "group": "1", "mode": "solo"})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["room"]

    async def test_health_session_cookies_and_static_assets(self):
        self.assertEqual((await self.client.get("/api/health")).json(), {"status": "ok"})
        self.assertEqual((await self.client.get("/api/session")).json(), {"profile": None})
        profile = await self.login("测试＃１２３４")
        self.assertEqual(profile["battletag"], "测试#1234")
        self.assertEqual((await self.client.get("/api/session")).json(), {"profile": profile})
        response = await self.client.post("/api/session", json={"battletag": "测试#1234"})
        cookie = response.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)
        self.assertIn(f"Max-Age={SESSION_SECONDS}", cookie)
        self.assertNotIn(profile["id"], self.client.cookies[SESSION_COOKIE])
        self.assertEqual((await self.client.get("/")).status_code, 200)
        self.assertEqual((await self.client.get("/app.js")).status_code, 200)
        response = await self.client.get("/api/health")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")

    async def test_meng_namespace_serves_relative_assets_and_api_aliases(self):
        redirect = await self.client.get("/meng?r=ABC234")
        self.assertEqual(redirect.status_code, 307)
        self.assertEqual(redirect.headers["location"], "http://testserver/meng/?r=ABC234")
        self.assertEqual((await self.client.get("/meng/")).status_code, 200)
        self.assertEqual((await self.client.get("/meng/app.js")).status_code, 200)
        self.assertEqual((await self.client.get("/meng/api/health")).json(), {"status": "ok"})
        response = await self.client.post("/meng/api/session", json={"battletag": "萌友#1234"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)
        response = await self.client.post("/meng/api/session", json={"battletag": "萌友#1234"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await self.client.get("/meng/api/session")).json(), {"profile": response.json()["profile"]})

    async def test_secure_cookie_on_https(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://testserver",
                                     headers={"Origin": "https://testserver"}) as client:
            response = await client.post("/api/session", json={"battletag": "安全#1234"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("Secure", response.headers["set-cookie"])

    async def test_csrf_requires_same_origin_for_all_mutating_routes(self):
        room = await self.room()
        for origin in ["https://evil.example", "null", "http://testserver.evil", "http://testserver:4444", ""]:
            with self.subTest(origin=origin):
                response = await self.client.post("/api/session", json={"battletag": "被修改#4444"}, headers={"Origin": origin})
                self.assertEqual(response.status_code, 403)
                self.assertIn("error", response.json())
                response = await self.client.delete("/api/session", headers={"Origin": origin})
                self.assertEqual(response.status_code, 403)
                response = await self.client.post(f"/api/rooms/{room['id']}/actions", json={"type": "cancel", "revision": room["revision"]}, headers={"Origin": origin})
                self.assertEqual(response.status_code, 403)
        response = await self.client.post("/api/session", json={"battletag": "攻击#7777"}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(len((await self.client.get("/api/rooms")).json()["rooms"]), 1)

    async def test_json_validation_body_limits_and_unicode_errors(self):
        for body in [b"not-json", b"[]", b"null", b"{}", b'{"battletag":"a#1","battletag":"b#2"}', b'{"battletag":"a#1","id":"forged"}', b'{"battletag":"a\\ud800#1"}', b"[" * 1500 + b"]" * 1500]:
            response = await self.client.post("/api/session", content=body, headers={"Content-Type": "application/json"})
            self.assertEqual(response.status_code, 400, repr(body[:100]))
            self.assertIn("error", response.json())
        response = await self.client.post("/api/session", content="battletag=a%231", headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(response.status_code, 415)
        response = await self.client.post("/api/session", content=b" " * (MAX_BODY_BYTES + 1), headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 413)
        response = await self.client.post("/api/session", content=b'{"battletag":"a#1"}', headers={"Content-Type": "application/json", "Content-Length": "-1"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual((await self.client.get("/api/session")).json(), {"profile": None})

    async def test_api_contract_revision_conflict_and_cancel_response(self):
        room = await self.room()
        expected_fields = {"id", "code", "title", "group", "mode", "status", "captain_id", "captain_tag", "players", "teams",
                           "eliminations", "revision", "created_at", "started_at", "finished_at", "result_text", "swap_requests"}
        self.assertEqual(set(room), expected_fields)
        self.assertEqual((await self.client.get(f"/api/rooms/{room['id']}")).json(), {"room": room})
        self.assertEqual((await self.client.get(f"/api/rooms/{room['code'].lower()}")).json(), {"room": room})
        response = await self.client.post(f"/api/rooms/{room['id']}/actions", json={"type": "cancel", "revision": room["revision"] + 1})
        self.assertEqual(response.status_code, 409)
        self.assertIn("error", response.json())
        response = await self.client.post(f"/api/rooms/{room['id']}/actions", json={"type": "cancel", "revision": room["revision"]})
        self.assertEqual(response.json(), {"room": None})
        response = await self.client.delete("/api/session")
        self.assertEqual(response.json(), {"profile": None})
        self.assertEqual((await self.client.get("/api/session")).json(), {"profile": None})
        self.assertEqual((await self.client.get("/api/rooms?history=1")).json(), {"rooms": []})

    async def test_unauthorized_and_unknown_or_forged_fields(self):
        response = await self.client.post("/api/rooms", json={"title": "欢乐局", "group": "1", "mode": "solo"})
        self.assertEqual(response.status_code, 401)
        room = await self.room()
        response = await self.client.post(f"/api/rooms/{room['id']}/actions", json={"type": "cancel", "revision": room["revision"], "captain_id": room["captain_id"]})
        self.assertEqual(response.status_code, 400)
        self.client.cookies.set(SESSION_COOKIE, room["captain_id"])
        response = await self.client.post(f"/api/rooms/{room['id']}/actions", json={"type": "cancel", "revision": room["revision"]})
        self.assertEqual(response.status_code, 401)

    async def test_reserved_title_cannot_forge_captain_or_hide_car_number(self):
        await self.login("RealCaptain#1234")
        response = await self.client.post("/api/rooms", json={"title": "队长 FakeCaptain#9999", "group": "1", "mode": "solo"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("车次附言", response.json()["error"])
        self.assertEqual((await self.client.get("/api/rooms")).json(), {"rooms": []})

    async def test_invalid_filters_and_methods_have_json_errors(self):
        for path in ["/api/rooms?history=yes", "/api/rooms?group=5", "/api/rooms/not-a-room", "/api/missing"]:
            response = await self.client.get(path)
            self.assertIn(response.status_code, {400, 404})
            self.assertIn("error", response.json())
        response = await self.client.put("/api/rooms", json={})
        self.assertEqual(response.status_code, 405)
        self.assertIn("error", response.json())

    async def test_static_cannot_expose_database_or_repository_parent(self):
        for path in ["/tavern.db", "/../private.txt", "/%2e%2e/private.txt", "/..%2fprivate.txt", "/src/wechat_group_stats/tavern_web.py", "/data/web/tavern.db"]:
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 404, path)
            self.assertNotIn("outside-static-secret", response.text)
