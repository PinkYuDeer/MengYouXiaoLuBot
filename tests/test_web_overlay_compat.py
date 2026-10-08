from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from wechat_group_stats.points import (
    Member,
    MemberIndex,
    ParseError,
    _captain_battle_id,
    _car_captain_id,
    _template_header,
    is_scoring_candidate_text,
    parse_score_message,
    recognized_score_participant_count,
)
from wechat_group_stats.tavern_web import generate_result_text


class WebOverlayCompatibilityTest(unittest.TestCase):
    def setUp(self) -> None:
        names = (
            "队长",
            "周末积分车",
            "积分叠加日",
            "积分叠加日模板",
            "1RealCaptain",
            "2RealPlayer",
            "计分叠加日",
            "记分叠加日",
        )
        self.members = [
            Member(f"wxid_{index}", f"{name}#{1000 + index}", "", "", "", True)
            for index, name in enumerate(names)
        ]
        self.index = MemberIndex(self.members)
        self.timestamp = int(
            datetime(2026, 10, 11, 20, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        )

    def room(self, captain_index: int = 0, *, mode: str = "overlay") -> dict[str, object]:
        players = [
            {"id": f"player-{index}", "battletag": member.battle_id}
            for index, member in enumerate(self.members)
        ]
        personal_points = [4, 1, 3, 6, 7, 8, 5, 2]
        order = sorted(range(8), key=lambda index: personal_points[index], reverse=True)
        return {
            "mode": mode,
            "title": "欢乐车 第一局",
            "code": "ABC123",
            "captain_tag": self.members[captain_index].battle_id,
            "players": players,
            "teams": [[players[index]["id"], players[index + 1]["id"]] for index in range(0, 8, 2)],
            "eliminations": (
                ["3", "2", "1"]
                if mode == "doubles"
                else [players[index]["id"] for index in reversed(order[1:])]
            ),
        }

    def row(self, text: str) -> dict[str, object]:
        return {
            "message_key": "synthetic-web-overlay",
            "sender_username": "synthetic-sender",
            "sender_room_nickname": "合成报分",
            "created_at": self.timestamp,
            "content": text,
            "raw_content": f"synthetic-sender:\n{text}",
        }

    def test_generated_overlay_keeps_header_like_and_numeric_battletags(self) -> None:
        for captain_index in (0, 1, 2, 4):
            with self.subTest(captain=self.members[captain_index].battle_id):
                text = generate_result_text(self.room(captain_index))
                record = parse_score_message(self.row(text), self.index)

                self.assertEqual(record.template_type, "weekend_overlay")
                self.assertEqual(len(record.entries), 8)
                self.assertEqual(
                    [entry.input_id for entry in record.entries],
                    [member.battle_id for member in self.members],
                )
                self.assertTrue(all(entry.is_confirmed for entry in record.entries))
                self.assertEqual([entry.rank for entry in record.entries], [5, 8, 6, 3, 2, 1, 4, 7])
                self.assertEqual([entry.points for entry in record.entries], [5, 5, 9, 9, 15, 15, 7, 7])
                self.assertEqual([entry.pair_index for entry in record.entries], [1, 1, 2, 2, 3, 3, 4, 4])
                self.assertEqual(record.scoring_hold_reason, "")
                self.assertEqual(recognized_score_participant_count(text, text), 8)
                self.assertTrue(is_scoring_candidate_text(text, text))
                captain_id = _car_captain_id(text, [])
                self.assertEqual(
                    _captain_battle_id(captain_id, [], self.index, record.entries),
                    self.members[captain_index].battle_id,
                )

    def test_generated_report_matrix_keeps_names_in_captain_and_both_pair_positions(self) -> None:
        risky_names = (
            "队长",
            "周末积分车",
            "积分叠加日",
            "积分叠加日模板",
            "八排内战车队",
            "1RealCaptain",
            "第一名Real",
            "第八名Real",
            "第1名Real",
        )
        for mode in ("solo", "overlay", "doubles"):
            for role, position in (("captain", 0), ("pair_first", 2), ("pair_second", 3)):
                for name in risky_names:
                    with self.subTest(mode=mode, role=role, name=name):
                        names = ["Captain", *[f"Player{index}" for index in range(1, 8)]]
                        names[position] = name
                        self.members = [
                            Member(f"wxid_{index}", f"{label}#{1000 + index}", "", "", "", True)
                            for index, label in enumerate(names)
                        ]
                        self.index = MemberIndex(self.members)
                        text = generate_result_text(self.room(mode=mode))
                        record = parse_score_message(self.row(text), self.index)

                        self.assertEqual(
                            record.template_type,
                            {"solo": "weekday_ranking", "overlay": "weekend_overlay", "doubles": "doubles_ranking"}[mode],
                        )
                        self.assertEqual(len(record.entries), 8)
                        self.assertEqual(
                            {entry.input_id for entry in record.entries},
                            {member.battle_id for member in self.members},
                        )
                        self.assertTrue(all(entry.is_confirmed for entry in record.entries))
                        self.assertEqual(
                            [entry.points for entry in record.entries],
                            {
                                "solo": [8, 7, 6, 5, 4, 3, 2, 1],
                                "overlay": [5, 5, 9, 9, 15, 15, 7, 7],
                                "doubles": [8, 8, 6, 6, 4, 4, 2, 2],
                            }[mode],
                        )
                        self.assertEqual(recognized_score_participant_count(text, text), 8)
                        self.assertTrue(is_scoring_candidate_text(text, text))
                        captain_id = _car_captain_id(text, [])
                        self.assertEqual(
                            _captain_battle_id(captain_id, [], self.index, record.entries),
                            self.members[0].battle_id,
                        )

    def test_result_bodies_do_not_invent_a_captain_header(self) -> None:
        for mode in ("solo", "overlay", "doubles"):
            with self.subTest(mode=mode):
                lines = generate_result_text(self.room(mode=mode)).splitlines()
                body = "\n".join(lines[1:] if mode == "overlay" else lines[2:])

                record = parse_score_message(self.row(body), self.index)

                self.assertEqual(len(record.entries), 8)
                self.assertTrue(all(entry.is_confirmed for entry in record.entries))
                self.assertIsNone(_template_header(body))
                self.assertEqual(_car_captain_id(body, []), "")

    def test_real_headers_and_incomplete_reserved_tag_rows_are_not_scores(self) -> None:
        for body in (
            "积分叠加日模板 欢乐车 队长 队长#1000",
            "积分叠加日模板 车123456 队长 1RealCaptain#1004",
            "队长 队长#1000",
            "队长#1000 8",
            "队长#1000 8 周末积分车#1001",
            "队长#1000 8 周末积分车#1001 0",
            "队长#1000 9 周末积分车#1001 7",
            "队长#1000 8 周末积分车#1001 7 trailing",
            "队长#1000 8 周末积分车#1001 7 其他#1002 6",
            "1RealCaptain#1004 8 2RealPlayer#1005",
            "队长8 周末积分车7",
        ):
            with self.subTest(body=body):
                text = f"{body}\n@萌友小鹿机器人"
                self.assertEqual(recognized_score_participant_count(text, text), 0)
                self.assertFalse(is_scoring_candidate_text(text, text))
                with self.assertRaises(ParseError):
                    parse_score_message(self.row(text), self.index)

    def test_partial_explicit_report_and_repeated_personal_points_still_fail(self) -> None:
        complete = generate_result_text(self.room())
        incomplete = "\n".join([*complete.splitlines()[:4], "@萌友小鹿机器人"])
        repeated_points = complete.replace("周末积分车#1001 1", "周末积分车#1001 2")
        for text in (incomplete, repeated_points):
            with self.subTest(text=text):
                self.assertTrue(is_scoring_candidate_text(text, text))
                with self.assertRaises(ParseError):
                    parse_score_message(self.row(text), self.index)

    def test_explicit_report_still_requires_bot_mention(self) -> None:
        text = generate_result_text(self.room()).rsplit("\n", 1)[0]

        self.assertEqual(recognized_score_participant_count(text, text), 0)
        self.assertFalse(is_scoring_candidate_text(text, text))
        with self.assertRaisesRegex(ParseError, "missing_required_mention"):
            parse_score_message(self.row(text), self.index)

    def test_traditional_concatenated_pair_rows_remain_compatible(self) -> None:
        members = [
            Member(f"legacy_{index}", f"{name}#{2000 + index}", "", "", "", True)
            for index, name in enumerate("甲乙丙丁戊己庚辛")
        ]
        index = MemberIndex(members)
        text = (
            "积分叠加日模板 队长 甲#2000\n"
            "甲4乙1\n丙3丁6\n戊7己8\n庚5辛2\n"
            "@萌友小鹿机器人"
        )

        record = parse_score_message(self.row(text), index)

        self.assertEqual(record.template_type, "weekend_overlay")
        self.assertEqual([entry.member for entry in record.entries], members)
        self.assertTrue(all(entry.is_confirmed for entry in record.entries))
        self.assertEqual([entry.points for entry in record.entries], [5, 5, 9, 9, 15, 15, 7, 7])
        self.assertEqual(recognized_score_participant_count(text, text), 8)


if __name__ == "__main__":
    unittest.main()
