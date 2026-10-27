from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from wechat_group_stats.points import (
    AliasRow,
    AliasTable,
    Member,
    MemberIndex,
    ParseError,
    ScoreEntry,
    ScoreRecord,
    _build_matrix,
    _captain_battle_id,
    _context_revision_chains,
    _deduplicate_same_input_ids,
    _parse_template_revisions,
    _template_header,
    analyze_points,
    deduplicate_records,
    is_scoring_candidate_text,
    load_captain_confirmations,
    load_aliases,
    parse_score_message,
    recognized_score_participant_count,
    resolve_period,
    save_alias,
    write_aliases,
)


ROOM = "room@chatroom"


def member(index: int, name: str) -> Member:
    return Member(f"wxid_{index}", f"{name}#{5000 + index}", f"global_{index}", "", "", True)


MEMBERS = [
    member(1, "新无印"),
    member(2, "炉石战旗小白白"),
    member(3, "wpx52"),
    member(4, "战痕辉哥"),
    member(5, "无名少年"),
    member(6, "炉石成就控"),
    member(7, "我的信仰"),
    member(8, "睡之魔神"),
]


def weekend_score_lines(names: list[str] | None = None) -> str:
    names = names or [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
    scores = [4, 1, 3, 6, 7, 8, 5, 2]
    return "\n".join(
        f"{names[index]}{scores[index]} {names[index + 1]}{scores[index + 1]}"
        for index in range(0, 8, 2)
    )


def row(message_key: str, content: str, created_at: int = 1000) -> dict[str, object]:
    return {
        "message_key": message_key,
        "sender_username": "sender",
        "sender_room_nickname": "统计员#5000",
        "content": content,
        "raw_content": f"sender:\n{content}",
        "created_at": created_at,
    }


class PointTemplateTest(unittest.TestCase):
    def setUp(self):
        self.index = MemberIndex(
            MEMBERS,
            {
                "wps52": "wpx52#5003",
                "酒馆战棋小白白": "炉石战旗小白白#5002",
            },
        )

    def test_weekend_overlay_builds_rank_and_pair_points(self):
        record = parse_score_message(
            row(
                "weekend-1",
                "积分叠加日模板队长新无印328\n"
                "新无印4 酒馆战棋小白白 1\n"
                "wps52 3  战痕辉哥6\n"
                "无名少年7炉石成就控8\n"
                "我的信仰5 睡之魔神2\n"
                "@隐蔽之裤#566925",
            ),
            self.index,
        )
        self.assertEqual(record.template_type, "weekend_overlay")
        self.assertEqual(len(record.entries), 8)
        self.assertEqual(
            [entry.rank for entry in record.entries],
            [5, 8, 6, 3, 2, 1, 4, 7],
        )
        self.assertEqual(
            [entry.points for entry in record.entries],
            [5, 5, 9, 9, 15, 15, 7, 7],
        )
        first = record.entries[0]
        second = record.entries[1]
        self.assertEqual((first.rank, second.rank), (5, 8))
        self.assertEqual((first.points, second.points), (5, 5))
        self.assertEqual(record.entries[2].member.room_nickname, "wpx52#5003")

    def test_weekend_colon_and_legacy_space_scores_preserve_ids_ranks_and_pair_sums(self):
        scores = [4, 1, 3, 6, 7, 8, 5, 2]
        for separator in (":", ": ", "：", " "):
            for full_ids in (True, False):
                with self.subTest(separator=separator, full_ids=full_ids):
                    names = [
                        item.room_nickname if full_ids else item.room_nickname.split("#", 1)[0]
                        for item in MEMBERS
                    ]
                    pairs = "\n".join(
                        f"{names[index]}{separator}{scores[index]}  "
                        f"{names[index + 1]}{separator}{scores[index + 1]}"
                        for index in range(0, 8, 2)
                    )
                    content = (
                        "八排内战 10-11_20:30_车01\n积分叠加日模板 队长 新无印#5001\n"
                        f"在ID后冒号后填写积分而不是名次！\n{pairs}\n@萌友小鹿机器人"
                    )
                    record = parse_score_message(row("colon-weekend", content), self.index)
                    self.assertEqual(record.template_type, "weekend_overlay")
                    self.assertEqual(
                        [entry.member.username for entry in record.entries],
                        [item.username for item in MEMBERS],
                    )
                    self.assertEqual([entry.rank for entry in record.entries], [9 - score for score in scores])
                    self.assertEqual([entry.pair_index for entry in record.entries], [1, 1, 2, 2, 3, 3, 4, 4])
                    self.assertEqual([entry.points for entry in record.entries], [5, 5, 9, 9, 15, 15, 7, 7])

    def test_vertical_weekend_ranks_preserve_pairs_and_convert_to_individual_points(self):
        ranks = [5, 8, 6, 3, 2, 1, 4, 7]
        for separator in (":", ": ", "："):
            with self.subTest(separator=separator):
                groups = [
                    "\n".join(
                        f"{MEMBERS[position].room_nickname}{separator}{ranks[position]}"
                        for position in (index, index + 1)
                    )
                    for index in range(0, 8, 2)
                ]
                text = (
                    "八排内战 10-11_00:57_车03\n"
                    "积分叠加日模板 队长 新无印#5001\n"
                    "在冒号后填写*名次*！随机分组结果：\n\n"
                    + "\n\n".join(groups)
                    + "\n\n填好后在此处@我→@萌友小鹿机器人 "
                )
                self.assertEqual(recognized_score_participant_count(text, text), 8)
                self.assertTrue(is_scoring_candidate_text(text, text))
                record = parse_score_message(row("rank-weekend", text), self.index)
                self.assertEqual(record.template_type, "weekend_overlay")
                self.assertEqual([entry.input_id for entry in record.entries], [
                    item.room_nickname for item in MEMBERS
                ])
                self.assertEqual([entry.rank for entry in record.entries], ranks)
                self.assertEqual([entry.pair_index for entry in record.entries], [1, 1, 2, 2, 3, 3, 4, 4])
                self.assertEqual([entry.points for entry in record.entries], [5, 5, 9, 9, 15, 15, 7, 7])
                hint_only = text.replace("@萌友小鹿机器人 ", "")
                self.assertFalse(is_scoring_candidate_text(hint_only, hint_only))
                with self.assertRaises(ParseError):
                    parse_score_message(row("rank-weekend-without-mention", hint_only), self.index)

    def test_vertical_weekend_footer_edits_preserve_real_mention(self):
        groups = "\n\n".join(
            f"{MEMBERS[index].room_nickname}:{index + 1}\n"
            f"{MEMBERS[index + 1].room_nickname}:{index + 2}"
            for index in range(0, 8, 2)
        )
        body = (
            "八排内战 10-11_10:02_车08\n积分叠加日模板 队长 新无印#5001\n"
            f"在冒号后填写*名次*！随机分组结果：\n\n{groups}\n\n"
        )
        for hint in (
            "填好后在此处", "填好后在此处@我", "填好后在此处@我→", "填好后在此处→",
            "所有人填好后在此处", "所有人填好后在此处@我",
            "所有人填好后在此处@我→", "所有人填好后在此处→",
        ):
            with self.subTest(hint=hint):
                text = body + hint + "@萌友小鹿机器人 备注"
                self.assertTrue(is_scoring_candidate_text(text, text))
                parsed = parse_score_message(row("footer-edit", text), self.index)
                self.assertEqual([entry.rank for entry in parsed.entries], list(range(1, 9)))
                self.assertEqual([entry.points for entry in parsed.entries], [15, 15, 11, 11, 7, 7, 3, 3])
                self.assertEqual([entry.pair_index for entry in parsed.entries], [1, 1, 2, 2, 3, 3, 4, 4])
                self.assertEqual(parsed.source_text, text)
                with self.assertRaises(ParseError) as error:
                    parse_score_message(row("hint-without-bot", body + hint), self.index)
                self.assertEqual(error.exception.reason, "missing_required_mention")

    def test_vertical_weekend_invalid_or_duplicate_ranks_never_silently_score(self):
        for bad_value in ("0", "9", "10", "一", "", "1"):
            with self.subTest(bad_value=bad_value):
                values = ["1", bad_value, "3", "4", "5", "6", "7", "8"]
                text = (
                    "八排内战 10-11_00:57_车03\n"
                    "积分叠加日模板 队长 新无印#5001\n"
                    "在冒号后填写*名次*！随机分组结果：\n\n"
                    + "\n\n".join(
                        "\n".join(
                            f"{MEMBERS[position].room_nickname}:{values[position]}"
                            for position in (index, index + 1)
                        )
                        for index in range(0, 8, 2)
                    )
                    + "\n\n填好后在此处@我→@萌友小鹿机器人"
                )
                self.assertTrue(is_scoring_candidate_text(text, text))
                with self.assertRaises(ParseError):
                    parse_score_message(row("bad-rank-weekend", text), self.index)

    def test_empty_vertical_weekend_board_is_not_a_score_candidate(self):
        text = (
            "八排内战 10-11_00:57_车03\n"
            "积分叠加日模板 队长 新无印#5001\n"
            "在冒号后填写*名次*！随机分组结果：\n\n"
            + "\n\n".join(
                f"{MEMBERS[index].room_nickname}:\n{MEMBERS[index + 1].room_nickname}:"
                for index in range(0, 8, 2)
            )
            + "\n\n填好后在此处@我→@萌友小鹿机器人"
        )
        self.assertEqual(recognized_score_participant_count(text, text), 0)
        self.assertFalse(is_scoring_candidate_text(text, text))

    def test_doubles_ranking_gives_teammates_shared_points(self):
        names = [item.room_nickname for item in MEMBERS]
        content = "\n".join((
            "队长：新无印#5001",
            f"第一名：{names[0]}",
            f"第一名：{names[1]}",
            f"第二名：{names[2]}",
            f"第二名：{names[3]}",
            f"第三名：{names[4]}",
            f"第三名：{names[5]}",
            f"第四名：{names[6]}",
            f"第四名：{names[7]}",
            "@萌友小鹿机器人",
        ))

        record = parse_score_message(row("doubles-1", content), self.index)

        self.assertEqual(record.template_type, "doubles_ranking")
        self.assertEqual([entry.rank for entry in record.entries], [1, 1, 2, 2, 3, 3, 4, 4])
        self.assertEqual([entry.points for entry in record.entries], [8, 8, 6, 6, 4, 4, 2, 2])

    def test_doubles_allows_one_blank_for_relay_difference_inference(self):
        names = [item.room_nickname for item in MEMBERS]
        content = "\n".join((
            "队长：新无印#5001",
            f"第一名：{names[0]}",
            f"第一名：{names[1]}",
            f"第二名：{names[2]}",
            f"第二名：{names[3]}",
            f"第三名：{names[4]}",
            "第三名：",
            f"第四名：{names[6]}",
            f"第四名：{names[7]}",
            "@萌友小鹿机器人",
        ))

        record = parse_score_message(row("doubles-x", content), self.index)

        self.assertEqual(record.template_type, "doubles_ranking")
        self.assertEqual(sum(entry.is_unknown_placeholder for entry in record.entries), 1)
        self.assertEqual(record.entries[5].points, 4)

    def test_short_weekend_header_keeps_captain(self):
        content = (
            "积分叠加日队长新无印\n"
            f"{weekend_score_lines()}\n"
            "@隐蔽之裤#566925"
        )

        record = parse_score_message(row("short-weekend", content), self.index)

        self.assertEqual(record.template_type, "weekend_overlay")
        self.assertEqual(_template_header(content)[1], "新无印")

    def test_real_sunday_header_variants_are_weekend_templates(self):
        for header in (
            "记分叠加日 队长 新无印",
            "计分叠加日模板 队长 新无印",
            "周末积分车 队长 新无印",
        ):
            with self.subTest(header=header):
                content = f"{header}\n{weekend_score_lines()}\n@萌友小鹿机器人"
                record = parse_score_message(row("sunday", content), self.index)
                self.assertEqual(record.template_type, "weekend_overlay")
                self.assertEqual(len(record.entries), 8)
                self.assertEqual(_template_header(content)[1], "新无印")

    def test_weekday_header_suffix_is_captain_when_keyword_is_omitted(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        content = "八排内战车队 新无印\n" + "\n".join(
            f"第{rank}名:{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@隐蔽之裤#566925"

        record = parse_score_message(row("omitted-captain-word", content), self.index)

        self.assertEqual(record.template_type, "weekday_ranking")
        self.assertEqual(_template_header(content)[1], "新无印")

    def test_text_after_bot_mention_is_not_part_of_last_player_id(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        content = "八排内战\n队长 新无印\n" + "\n".join(
            f"第{rank}名:{name}"
            for rank, name in zip("一二三四五六七", names[:7])
        ) + f"\n第八名:{names[7]} @萌友小鹿机器人 xxx"

        record = parse_score_message(row("mention-suffix", content), self.index)

        self.assertEqual(record.entries[7].input_id, names[7])
        self.assertEqual(record.entries[7].member, MEMBERS[7])

    def test_member_resolution_cache_uses_normalized_id_and_preserves_input(self):
        with patch.object(
            MemberIndex,
            "_score_member",
            wraps=MemberIndex._score_member,
        ) as score_member:
            first = self.index.resolve("战痕辉哥")
            calls_after_first = score_member.call_count
            second = self.index.resolve(" 战痕辉哥 ")

        self.assertGreater(calls_after_first, 0)
        self.assertEqual(score_member.call_count, calls_after_first)
        self.assertEqual(first.member, second.member)
        self.assertEqual(second.input_id, " 战痕辉哥 ")

    def test_viable_local_typo_wins_over_cross_room_exact_name(self):
        local = Member(
            "wxid_local", "迅捷的潜行者#540593", "", "", "", True,
        )
        cross_room = Member(
            "wxid_cross", "迅捷之潜行者#5375967", "", "", "", True,
        )
        index = MemberIndex([local], fallback_members=[cross_room])

        match = index.resolve("迅捷之潜行者")

        self.assertEqual(match.member, local)
        self.assertEqual(match.method, "fuzzy")
        self.assertEqual(match.confidence, 0.75)

    def test_standalone_self_declared_battletag_enriches_suffixless_room_name(self):
        index = MemberIndex([
            Member("wxid_ninja", "大嘟丨忍者", "忍者", "", "", True),
        ])
        rows = [{
            "sender_username": "wxid_ninja",
            "content": "大嘟丨忍者#5905",
            "is_valid": 1,
        }]

        self.assertEqual(index.enrich_battle_ids_from_self_declarations(rows), 1)
        match = index.resolve("大嘟丨忍者")
        self.assertEqual(match.member.battle_id, "大嘟丨忍者#5905")
        entry = ScoreEntry("大嘟丨忍者", match.member, 1, 8, None, match.method, match.confidence)
        self.assertTrue(entry.is_confirmed)

    def test_self_declaration_does_not_bind_someone_elses_or_conflicting_id(self):
        index = MemberIndex([
            Member("wxid_ninja", "大嘟丨忍者", "忍者", "", "", True),
        ])
        rows = [
            {"sender_username": "wxid_ninja", "content": "别人#5905", "is_valid": 1},
            {"sender_username": "wxid_ninja", "content": "大嘟丨忍者#5905", "is_valid": 1},
            {"sender_username": "wxid_ninja", "content": "大嘟丨忍者#5999", "is_valid": 1},
        ]

        self.assertEqual(index.enrich_battle_ids_from_self_declarations(rows), 0)
        self.assertEqual(index.resolve("大嘟丨忍者").member.battle_id, "")

    def test_exact_room_name_without_battletag_is_not_score_confirmed(self):
        member_without_id = Member("wxid_ninja", "大嘟丨忍者", "", "", "", True)
        entry = ScoreEntry(
            "大嘟丨忍者", member_without_id, 1, 8, None, "room_id_exact", 1.0
        )

        self.assertFalse(entry.is_confirmed)

    def test_duplicate_wechat_accounts_with_same_battletag_are_one_identity(self):
        members = [
            Member("wxid_main", "怜墨酱#5756", "子依", "", "", True),
            Member("wxid_alt", "怜墨酱#5756", "怜墨酱", "", "", True),
        ]
        aliases = AliasTable((AliasRow("怜墨酱", "", "怜墨酱#5756"),))

        match = MemberIndex(members, aliases).resolve("怜墨酱")

        self.assertIsNotNone(match.member)
        self.assertEqual(match.method, "confirmed_alias")
        self.assertEqual(match.member.score_identity_key, "battle:怜墨酱#5756")

    def test_duplicate_battletag_accounts_share_deduplication_identity(self):
        first = Member("wxid_main", "怜墨酱#5756", "", "", "", True)
        second = Member("wxid_alt", "怜墨酱#5756", "", "", "", True)
        entries = [
            ScoreEntry("怜墨酱", first, 1, 8, None, "room_id_exact", 1.0),
            ScoreEntry("怜墨酱", second, 1, 8, None, "room_id_exact", 1.0),
        ]

        self.assertEqual(entries[0].identity_key, entries[1].identity_key)

    def test_game_annotation_after_player_id_does_not_block_exact_match(self):
        annotated = self.index.resolve("新无印（击杀）")

        self.assertIsNotNone(annotated.member)
        self.assertEqual(annotated.input_id, "新无印（击杀）")
        self.assertEqual(annotated.method, "room_id_exact")
        self.assertEqual(annotated.confidence, 1.0)

    def test_weekday_ranking_is_direct_points(self):
        names = [
            "新无印",
            "炉石战旗小白白",
            "wpx52",
            "战痕辉哥",
            "无名少年",
            "炉石成就控",
            "我的信仰",
            "睡之魔神",
        ]
        rank_names = "一二三四五六七八"
        content = "八排内战车队 队长新无印\n" + "\n".join(
            f"第{rank_names[index]}名:{name}" for index, name in enumerate(names)
        ) + "\n@隐蔽之裤#566925"
        record = parse_score_message(row("weekday-1", content), self.index)
        self.assertEqual(record.template_type, "weekday_ranking")
        self.assertEqual([entry.rank for entry in record.entries], list(range(1, 9)))
        self.assertEqual([entry.points for entry in record.entries], list(range(8, 0, -1)))

    def test_group_car_header_is_weekday_ranking(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        rank_names = "一二三四五六七八"
        content = "四群第一车！ 队长 新无印\n" + "\n".join(
            f"第{rank_names[index]}名：{name}" for index, name in enumerate(names)
        ) + "\n@隐蔽之裤#566925"

        record = parse_score_message(row("group-four-car-one", content), self.index)

        self.assertEqual(record.template_type, "weekday_ranking")
        self.assertEqual([entry.points for entry in record.entries], list(range(8, 0, -1)))
        header = _template_header(content)
        self.assertIsNotNone(header)
        self.assertEqual(header[1], "新无印")
        self.assertEqual(header[2], "")

    def test_rank_rows_allow_missing_and_repeated_colons(self):
        names = ["第五人格启动"] + [item.room_nickname.split("#", 1)[0] for item in MEMBERS[1:]]
        index = MemberIndex([member(1, names[0]), *MEMBERS[1:]])
        separators = ["", "::", "：", " ", ":", "：：", ": ", ""]
        content = "队长 余小逝 第二车\n" + "\n".join(
            f"第{rank}名{separator}{name}"
            for rank, separator, name in zip("一二三四五六七八", separators, names)
        ) + "\n@隐蔽之裤#566925"
        record = parse_score_message(row("4559582582469071761", content), index)
        self.assertEqual([entry.input_id for entry in record.entries], names)
        self.assertEqual([entry.points for entry in record.entries], list(range(8, 0, -1)))
        self.assertTrue(all(entry.member for entry in record.entries))

    def test_captain_ordinal_is_separate_from_identity(self):
        for header, captain, car in [
            ("队长    余小逝 第二车", "余小逝", "二"),
            ("队长 余小逝 第一车🚗", "余小逝", "一"),
            ("八排内战车队 队长：余小逝 第2车", "余小逝", "2"),
            ("队长 余小逝#5843 第二车", "余小逝", "二"),
            ("队长 余小逝第二车", "余小逝第二车", ""),
            ("队长 玩家123", "玩家123", ""),
        ]:
            with self.subTest(header=header):
                self.assertEqual(_template_header(header)[1:], (captain, car))

    def test_arbitrary_header_with_rank_rows_is_weekday_ranking(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        rank_names = "一二三四五六七八"
        content = "萌友杯今日对局 队长 新无印\n" + "\n".join(
            f"第{rank_names[index]}名：{name}" for index, name in enumerate(names)
        ) + "\n@隐蔽之裤#566925"

        record = parse_score_message(row("arbitrary-ranked-header", content), self.index)

        self.assertEqual(record.template_type, "weekday_ranking")
        self.assertEqual([entry.points for entry in record.entries], list(range(8, 0, -1)))
        header = _template_header(content)
        self.assertIsNotNone(header)
        self.assertEqual(header[1], "新无印")

    def test_free_form_header_allows_captain_without_preceding_space(self):
        content = "下午档队长还是想玩海盗战\n第一名:甲"

        header = _template_header(content)

        self.assertIsNotNone(header)
        self.assertEqual(header[1], "还是想玩海盗战")

    def test_arbitrary_header_with_pair_rows_is_weekend_overlay(self):
        content = (
            "4群第1车 萌友杯积分\n"
            f"{weekend_score_lines()}\n"
            "@隐蔽之裤#566925"
        )

        record = parse_score_message(row("arbitrary-pair-header", content), self.index)

        self.assertEqual(record.template_type, "weekend_overlay")
        self.assertEqual(len(record.entries), 8)

    def test_weekday_header_extracts_car_number(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        rank_names = "一二三四五六七八"
        content = "八排内战车队 队长新无印331\n" + "\n".join(
            f"第{rank_names[index]}名:{name}" for index, name in enumerate(names)
        ) + "\n@隐蔽之裤#566925"
        record = parse_score_message(row("weekday-car", content), self.index)
        self.assertEqual(record.car_number, "331")

    def test_captain_mention_is_stripped_and_not_treated_as_car_number(self):
        content = (
            f"积分叠加日模板队长请多多奶我@隐蔽之裤#566925\n"
            f"{weekend_score_lines()}\n"
        )
        header = _template_header(content)
        self.assertIsNotNone(header)
        self.assertEqual(header[1], "请多多奶我")
        self.assertEqual(header[2], "")
        record = parse_score_message(row("captain-mention", content), self.index)
        self.assertEqual(record.template_type, "weekend_overlay")
        self.assertEqual(record.car_number, "")

    def test_duplicate_roster_within_ten_minutes_keeps_latest(self):
        content = (
            "积分叠加日模板\n"
            "新无印4 酒馆战棋小白白1\n"
            "wps52 3 战痕辉哥6\n"
            "无名少年7 炉石成就控8\n"
            "我的信仰5 睡之魔神2\n"
            "@隐蔽之裤#566925"
        )
        first = parse_score_message(row("first", content, 1000), self.index)
        later = parse_score_message(row("later", content, 1599), self.index)
        kept, removed = deduplicate_records([first, later], 600)
        self.assertEqual([item.message_key for item in kept], ["later"])
        self.assertEqual([item.message_key for item in removed], ["first"])
        self.assertEqual(kept[0].superseded_message_keys, ["first"])
        self.assertEqual(removed[0].deduplication_reason, "ten_minute_same_participants")

    def test_distinct_round_titles_keep_same_roster_as_separate_games(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        records = []
        for index, title in enumerate(("5分俱乐部 第一局", "5分俱乐部 第二局", "5分俱乐部 第三局")):
            ranked_names = names[index:] + names[:index]
            content = title + "\n" + "\n".join(
                f"第{rank}名:{name}"
                for rank, name in zip("一二三四五六七八", ranked_names)
            ) + "\n@萌友小鹿机器人"
            records.append(parse_score_message(row(f"round-{index + 1}", content, 1000 + index * 30), self.index))

        raw_kept, raw_removed = _deduplicate_same_input_ids(records, 600)
        kept, removed = deduplicate_records(raw_kept, 600)

        self.assertEqual([item.message_key for item in kept], ["round-1", "round-2", "round-3"])
        self.assertEqual(raw_removed, [])
        self.assertEqual(removed, [])
        self.assertEqual(
            [item.title_signature for item in records],
            ["5分俱乐部第一局", "5分俱乐部第二局", "5分俱乐部第三局"],
        )

    def test_bo5_round_after_captain_keeps_games_separate(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        records = []
        for index, round_name in enumerate(("第一局", "第二局", "第三局")):
            ranked_names = names[index:] + names[:index]
            content = f"队长 新无印 bo5 {round_name}\n" + "\n".join(
                f"第{rank}名:{name}"
                for rank, name in zip("一二三四五六七八", ranked_names)
            ) + "\n@萌友小鹿机器人"
            record = parse_score_message(
                row(f"bo5-{index + 1}", content, 1000 + index * 30),
                self.index,
            )
            records.append(record)
            self.assertEqual(_template_header(content)[1], "新无印")

        raw_kept, raw_removed = _deduplicate_same_input_ids(records, 600)
        kept, removed = deduplicate_records(raw_kept, 600)

        self.assertEqual([item.message_key for item in kept], ["bo5-1", "bo5-2", "bo5-3"])
        self.assertEqual(raw_removed, [])
        self.assertEqual(removed, [])
        self.assertEqual(len({item.title_signature for item in records}), 3)

    def test_duplicate_player_only_scores_worst_rank_and_leaves_anomaly_slot(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        ranked_names = [
            names[1], names[0], names[2], names[3],
            names[4], names[5], names[0], names[6],
        ]
        content = "八排内战\n队长 新无印\n" + "\n".join(
            f"第{rank}名:{name}"
            for rank, name in zip("一二三四五六七八", ranked_names)
        ) + "\n@萌友小鹿机器人"

        record = parse_score_message(row("duplicate-player", content), self.index)

        counted = [entry for entry in record.entries if entry.member == MEMBERS[0]]
        self.assertEqual([(entry.rank, entry.points) for entry in counted], [(7, 2)])
        discarded = record.entries[1]
        self.assertTrue(discarded.is_unknown_placeholder)
        self.assertIn("第2名与第7名重复", discarded.pending_reason)
        self.assertIn("仅计第7名", discarded.pending_reason)

    def test_distinct_round_titles_also_prevent_exact_result_deduplication(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]

        def score(title: str, key: str, stamp: int) -> ScoreRecord:
            content = title + "\n" + "\n".join(
                f"第{rank}名:{name}"
                for rank, name in zip("一二三四五六七八", names)
            ) + "\n@萌友小鹿机器人"
            return parse_score_message(row(key, content, stamp), self.index)

        kept, removed = deduplicate_records(
            [score("5分俱乐部 第一局", "first", 1000),
             score("5分俱乐部 第二局", "second", 1100)],
            600,
            standalone_message_keys={"first", "second"},
        )

        self.assertEqual([item.message_key for item in kept], ["first", "second"])
        self.assertEqual(removed, [])

    def test_identical_standalone_result_after_ten_minutes_keeps_latest(self):
        content = (
            "积分叠加日模板\n"
            "新无印4 酒馆战棋小白白1\n"
            "wps52 3 战痕辉哥6\n"
            "无名少年7 炉石成就控8\n"
            "我的信仰5 睡之魔神2\n"
            "@隐蔽之裤#566925"
        )
        contextual = parse_score_message(row("contextual", content, 1000), self.index)
        standalone = parse_score_message(row("standalone", content, 2200), self.index)

        kept, removed = deduplicate_records(
            [contextual, standalone],
            600,
            standalone_message_keys={"standalone"},
        )

        self.assertEqual([item.message_key for item in kept], ["standalone"])
        self.assertEqual([item.message_key for item in removed], ["contextual"])
        self.assertEqual(removed[0].deduplication_reason, "exact_result_standalone")
        self.assertEqual(kept[0].superseded_message_keys, ["contextual"])

    def test_identical_contextual_results_within_half_hour_keep_latest(self):
        content = (
            "积分叠加日模板\n"
            "新无印4 酒馆战棋小白白1\n"
            "wps52 3 战痕辉哥6\n"
            "无名少年7 炉石成就控8\n"
            "我的信仰5 睡之魔神2\n"
            "@隐蔽之裤#566925"
        )
        first = parse_score_message(row("first", content, 1000), self.index)
        second = parse_score_message(row("second", content, 2200), self.index)

        kept, removed = deduplicate_records(
            [first, second],
            600,
            standalone_message_keys=set(),
        )

        self.assertEqual([item.message_key for item in kept], ["second"])
        self.assertEqual([item.message_key for item in removed], ["first"])
        self.assertEqual(removed[0].deduplication_reason, "exact_result_nearby")

    def test_identical_contextual_results_after_half_hour_remain_separate(self):
        content = (
            "积分叠加日模板\n"
            "新无印4 酒馆战棋小白白1\n"
            "wps52 3 战痕辉哥6\n"
            "无名少年7 炉石成就控8\n"
            "我的信仰5 睡之魔神2\n"
            "@隐蔽之裤#566925"
        )
        first = parse_score_message(row("first", content, 1000), self.index)
        second = parse_score_message(row("second", content, 2801), self.index)

        kept, removed = deduplicate_records(
            [first, second],
            600,
            standalone_message_keys=set(),
        )

        self.assertEqual([item.message_key for item in kept], ["first", "second"])
        self.assertEqual(removed, [])

    def test_default_period_covers_all_history(self):
        start, end, _ = resolve_period(timezone_name="Asia/Shanghai")
        self.assertEqual(start, 0)
        self.assertGreater(end, start)

    def test_csv_alias_table_uses_nickname_and_battle_id_columns(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "积分别名表.csv"
            path.write_text("昵称,战网ID\n", encoding="utf-8-sig")
            save_alias(path, "wps52", "wpx52#5003")
            aliases = load_aliases(path)
            self.assertEqual(aliases.template_aliases, {"wps52": "wpx52#5003"})
            self.assertEqual(aliases.room_aliases, {"wpx52#5003": "wpx52#5003"})
            match = MemberIndex(MEMBERS, aliases).resolve("wps52")
            self.assertEqual(match.method, "confirmed_alias")
            self.assertEqual(match.confidence, 1.0)

    def test_csv_alias_table_accepts_excel_gbk_and_template_id_header(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "积分别名表.csv"
            path.write_bytes(
                "模板中ID,战网ID\r\n吹雪,八重樱吹雪#51273\r\n".encode("gb18030")
            )

            aliases = load_aliases(path)

            self.assertEqual(aliases.template_aliases, {"吹雪": "八重樱吹雪#51273"})

    def test_alias_battletag_matches_unique_room_nickname_with_trailing_note(self):
        index = MemberIndex(
            [Member("wxid_meng", "萌萌酱#51887（群主小号）", "萌萌酱", "", "", True)],
            {"萌萌": "萌萌酱#51887"},
        )

        match = index.resolve("萌萌")

        self.assertEqual(match.member.username, "wxid_meng")
        self.assertEqual(match.member.display_name, "萌萌酱#51887")
        self.assertEqual(match.method, "confirmed_alias")
        self.assertEqual(match.confidence, 1.0)
        self.assertEqual(
            index.alias_table.rows[0].room_nickname_id,
            "萌萌酱#51887（群主小号）",
        )

    def test_confirmed_battletag_does_not_require_group_membership(self):
        for nickname in ["", "旧群昵称#1234"]:
            with self.subTest(nickname=nickname):
                aliases = AliasTable((AliasRow("凌波微步", nickname, "凌波微步＃5893"),))
                index = MemberIndex(MEMBERS, aliases)
                match = index.resolve("凌波微步")
                self.assertEqual(match.method, "confirmed_alias")
                self.assertEqual(match.confidence, 1.0)
                self.assertEqual(match.member.battle_id, "凌波微步#5893")
                self.assertEqual(match.member.room_nickname, "")
                self.assertEqual(index.member_for_username(match.member.username), match.member)
                self.assertEqual(index.alias_table, aliases)
                self.assertEqual(index.members, MEMBERS)
                self.assertIsNone(index.resolve("凌波微").member)

    def test_invalid_battletag_without_member_is_not_confirmed(self):
        index = MemberIndex([], {"凌波微步": "凌波微步#不是数字"})
        match = index.resolve("凌波微步")
        self.assertIsNone(match.member)
        self.assertEqual(match.method, "invalid_configured_alias")
        self.assertEqual(match.confidence, 0.0)

    def test_old_alias_cannot_rebind_new_namesake_or_rewrite_alias_csv(self):
        old = Member("old", "一叶知秋#514773", "", "", "", True)
        new = Member("new", "一叶知秋#521608", "", "", "", True)
        aliases = AliasTable((AliasRow("一叶知秋", old.room_nickname, old.battle_id),))
        for local, fallback in (([new], []), ([new], [old]), ([old, new], [])):
            with self.subTest(local=local, fallback=fallback):
                index = MemberIndex(local, aliases, fallback_members=fallback)
                self.assertEqual(index.alias_table, aliases)
                self.assertEqual(index.resolve(new.battle_id).member.battle_id, new.battle_id)
                self.assertEqual(index.resolve("一叶知秋").member.battle_id, old.battle_id)
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory)/"aliases.csv"
                    write_aliases(path, index.alias_table)
                    self.assertEqual(load_aliases(path), aliases)

    def test_explicit_battletag_never_fuzzy_matches_another_suffix(self):
        old = Member("old", "一叶知秋#514773", "", "", "", True)
        for input_id in ("一叶知秋#521608", "一叶知秋＃521608", "一叶知秋#5147739"):
            with self.subTest(input_id=input_id):
                index = MemberIndex([old])
                self.assertIsNone(index.resolve(input_id).member)
                self.assertIsNone(index.resolve_override_target(input_id))

    def test_explicit_cross_room_battletag_beats_local_namesake(self):
        old = Member("old", "一叶知秋#514773", "", "", "", True)
        new = Member("new", "一叶知秋＃521608（新人）", "", "", "", True)
        index = MemberIndex([old], fallback_members=[new])
        self.assertEqual(index.resolve("一叶知秋 # 521608").member.battle_id, "一叶知秋#521608")

    def test_explicit_alt_account_tag_keeps_deliberate_alias_mapping(self):
        alt = Member("alt", "小号#5222", "", "", "", True)
        aliases = AliasTable((AliasRow("小号模板", alt.room_nickname, "主号#5111"),))
        index = MemberIndex([alt], aliases)
        self.assertEqual(index.resolve(alt.room_nickname).member.battle_id, "主号#5111")

    def test_battletag_separator_distinguishes_numeric_names_and_cache_entries(self):
        first = Member("first", "Player1#234", "", "", "", True)
        second = Member("second", "Player#1234", "", "", "", True)
        index = MemberIndex([first, second])
        for item in (first, second, first, second):
            self.assertEqual(index.resolve(item.battle_id).member.username, item.username)
        self.assertNotEqual(first.score_identity_key, second.score_identity_key)
        self.assertIsNone(MemberIndex([first]).resolve(second.battle_id).member)
        aliases = AliasTable((AliasRow(first.battle_id, first.battle_id, first.battle_id),))
        self.assertEqual(MemberIndex([second], aliases).resolve(second.battle_id).member.username, "second")

    def test_contact_names_and_bare_score_entry_cannot_override_captain_tag(self):
        old = Member("old", "一叶知秋#514773", "一叶知秋#521608", "", "", True)
        index = MemberIndex([old], {"一叶知秋": old.battle_id})
        self.assertIsNone(index.resolve("一叶知秋#521608").member)
        entry = ScoreEntry("一叶知秋", old, 1, 8, None, "confirmed_alias", 1.0)
        self.assertEqual(_captain_battle_id("一叶知秋#521608", [], index, [entry]), "")
        new = Member("new", "一叶知秋#521608", old.battle_id, "", "", True)
        aliases = AliasTable((AliasRow("一叶知秋", old.battle_id, old.battle_id),))
        index = MemberIndex([new], aliases)
        self.assertEqual(index.alias_table, aliases)
        self.assertEqual(index.resolve(new.battle_id).member.battle_id, new.battle_id)

    def test_absent_alias_survives_enrichment_and_csv_writeback(self):
        absent = AliasRow("凌波微步", "", "凌波微步#5893")
        aliases = AliasTable((absent, AliasRow("别名", "", MEMBERS[0].battle_id)))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "aliases.csv"
            write_aliases(path, aliases)
            # Mirror consecutive room exports: one has a current member to
            # enrich (triggering writeback), the other has no members at all.
            for members in [MEMBERS, [], MEMBERS]:
                index = MemberIndex(members, load_aliases(path))
                write_aliases(path, index.alias_table)
                self.assertIn(absent, load_aliases(path).rows)
                self.assertEqual(index.resolve("凌波微步").method, "confirmed_alias")

    def test_absent_aliases_share_battletag_identity_without_fuzzy_matching(self):
        index = MemberIndex([], {"凌波微步": "凌波微步#5893", "凌波": "凌波微步#5893"})
        first, second = index.resolve("凌波微步"), index.resolve("凌波")
        self.assertEqual(first.member, second.member)
        self.assertIsNone(index.resolve("凌波微").member)

    def test_alias_room_nickname_refreshes_after_member_rename(self):
        index = MemberIndex(
            [Member("wxid_meng", "萌萌酱#51887（新群昵称）", "萌萌酱", "", "", True)],
            AliasTable(
                (
                    AliasRow(
                        "萌萌",
                        "萌萌酱#51887（旧群昵称）",
                        "萌萌酱#51887",
                    ),
                )
            ),
        )

        self.assertEqual(
            index.alias_table.rows[0].room_nickname_id,
            "萌萌酱#51887（新群昵称）",
        )
        match = index.resolve("萌萌")
        self.assertEqual(match.member.username, "wxid_meng")
        self.assertEqual(match.method, "confirmed_alias")
        self.assertEqual(match.confidence, 1.0)

    def test_alias_refresh_deduplicates_rows_that_converge_to_same_nickname(self):
        member_row = Member(
            "wxid_meng", "萌萌酱#51887（当前群昵称）", "萌萌酱", "", "", True,
        )
        aliases = AliasTable((
            AliasRow("萌萌", "萌萌酱#51887（旧昵称一）", "萌萌酱#51887"),
            AliasRow("萌萌", "萌萌酱#51887（旧昵称二）", "萌萌酱#51887"),
        ))

        index = MemberIndex([member_row], aliases)

        self.assertEqual(index.alias_table.rows, (
            AliasRow("萌萌", "萌萌酱#51887（当前群昵称）", "萌萌酱#51887"),
        ))

    def test_alias_csv_write_removes_normalized_exact_duplicates(self):
        aliases = AliasTable((
            AliasRow("吹雪", "八重樱吹雪#51273", "八重樱吹雪#51273"),
            AliasRow(" 吹雪 ", "八重樱吹雪＃51273", "八重樱吹雪＃51273"),
        ))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "aliases.csv"

            written = write_aliases(path, aliases)
            loaded = load_aliases(path)

        self.assertEqual(len(written.rows), 1)
        self.assertEqual(loaded, written)

    def test_room_only_alias_does_not_jump_to_main_account_when_stale(self):
        alias = AliasRow("", "小号旧群昵称", "主号#5111")
        index = MemberIndex(
            [Member("wxid_main", "主号#5111", "", "", "", True)],
            AliasTable((alias,)),
        )

        self.assertEqual(index.alias_table.rows[0], alias)

    def test_room_nickname_id_merges_small_account_points_into_battle_id(self):
        members = [
            Member("wxid_main", "主号#5111", "", "", "", True),
            Member("wxid_small", "小号#5222", "", "", "", True),
        ]
        aliases = AliasTable((AliasRow("小号模板", "小号", "主号#5111"),))
        index = MemberIndex(members, aliases)
        main = index.member_for_username("wxid_main")
        small = index.member_for_username("wxid_small")
        alias_match = index.resolve("小号模板")
        self.assertEqual(alias_match.member.username, "wxid_small")
        self.assertEqual(alias_match.member.display_name, "主号#5111")
        records = []
        for number, resolved_member, points in [(1, main, 3), (2, small, 5)]:
            entry = ScoreEntry(
                input_id=resolved_member.display_name,
                member=resolved_member,
                rank=number,
                points=points,
                pair_index=None,
                match_method="room_id_exact",
                match_confidence=1.0,
            )
            record = ScoreRecord(
                message_key=f"message-{number}",
                sender_username="sender",
                sender_room_nickname="sender",
                created_at=number,
                template_type="weekday_ranking",
                source_text="",
                entries=[entry],
                column=f"车{number:02d}",
            )
            records.append(record)

        matrix = _build_matrix(records, "points")

        self.assertEqual(len(matrix["rows"]), 1)
        self.assertEqual(matrix["rows"][0]["群昵称"], "主号#5111")
        self.assertEqual(matrix["rows"][0]["局数"], 2)
        self.assertEqual(matrix["rows"][0]["合计"], 8)
        self.assertEqual(
            matrix["rows"][0]["member_username"],
            "wxid_main | wxid_small",
        )

    def test_ambiguous_match_has_zero_confidence_without_unique_member(self):
        index = MemberIndex([member(20, "春秋一"), member(21, "春秋二")])
        match = index.resolve("春秋")
        self.assertIsNone(match.member)
        self.assertEqual(match.method, "ambiguous")
        self.assertEqual(match.confidence, 0.0)

    def test_fullwidth_hash_and_chinese_punctuation_match_room_id(self):
        index = MemberIndex(
            [
                Member("wxid_tao", "涛啊＃51999", "", "", "", True),
                Member("wxid_yiling", "为所欲为、异灵术#52317", "", "", "", True),
                Member("wxid_cat", "养猫的赵浩浩#5618", "", "", "", True),
            ]
        )
        for input_id, username in [
            ("涛啊", "wxid_tao"),
            ("为所欲为、异灵术", "wxid_yiling"),
            ("养猫的赵浩浩", "wxid_cat"),
        ]:
            with self.subTest(input_id=input_id):
                match = index.resolve(input_id)
                self.assertEqual(match.member.username, username)
                self.assertEqual(match.method, "room_id_exact")


class ContextRevisionChainTest(unittest.TestCase):
    def setUp(self):
        self.index = MemberIndex(MEMBERS)

    def _row(self, key: str, names: list[str], created_at: int, *, final: bool) -> dict:
        text = "八排内战车队 队长 新无印\n" + "\n".join(
            f"第{rank}名：{name}" for rank, name in zip("一二三四五六七八", names)
        ) + ("\n@萌友小鹿机器人" if final else "")
        return {**row(key, text, created_at), "is_valid": 1, "local_type": 1}

    def test_previous_car_revisions_do_not_feed_the_next_car(self):
        first_names = [item.room_nickname.split("#")[0] for item in MEMBERS]
        second_names = first_names[:7] + ["陌生人"]
        rows = [
            self._row("car1-fill", first_names, 900, final=False),
            self._row("car1-final", first_names, 1000, final=True),
            self._row("car1-typo-resend", first_names[:7] + ["睡之魔"], 1200, final=True),
            self._row("car2-fill", second_names, 2900, final=False),
            self._row("car2-final", second_names, 3000, final=True),
        ]
        records = [
            parse_score_message(item, self.index)
            for item in rows if item["message_key"].endswith(("final", "resend"))
        ]

        chains = _context_revision_chains(records, _parse_template_revisions(rows))

        keys = {name: [item.message_key for item in chain] for name, chain in chains.items()}
        # A quick correction of the same car still sees that car's history.
        self.assertIn("car1-fill", keys["car1-typo-resend"])
        # The next car, with other participants, starts after the earlier one.
        self.assertEqual(keys["car2-final"], ["car2-fill", "car2-final"])


class PointAnalysisTest(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            create table group_members (
                room_username text, member_username text, room_nickname text,
                global_nickname text, remark text, alias text, active integer
            );
            create table messages (
                room_username text, message_key text, sender_username text,
                sender_room_nickname text, created_at integer, sort_seq integer,
                content text, raw_content text, local_type integer,
                is_valid integer, invalid_reason text
            );
            """
        )
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, item.username, item.room_nickname, item.global_nickname, "", "", 1)
                for item in MEMBERS
            ],
        )

    def tearDown(self):
        self.connection.close()

    def test_compact_season_columns_keep_year_after_calendar_rollover(self):
        from datetime import datetime

        timezone = ZoneInfo("Asia/Shanghai")
        start = int(datetime(2026, 9, 21, tzinfo=timezone).timestamp())
        stamp = int(datetime(2028, 2, 29, 20, 30, tzinfo=timezone).timestamp())
        text = "队长 新无印\n" + "\n".join(
            f"第{rank}名:{item.room_nickname}" for rank, item in zip("一二三四五六七八", MEMBERS)
        ) + "\n@萌友小鹿机器人"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "cross-year-score", "wxid_1", "新无印", stamp, 1, text, text, 1, 1, ""),
        )
        result = analyze_points(self.connection, ROOM, start, stamp + 1, timezone=timezone, compact=True)
        self.assertEqual(result["points_table"]["columns"][1], "车01_2028-02-29_20-30")
        self.assertEqual(len(result["points_table"]["rows"]), 8)

    def test_namesake_score_and_captain_keep_explicit_new_battletag(self):
        old_id, new_id = "一叶知秋#514773", "一叶知秋#521608"
        self.connection.execute(
            "insert into group_members values (?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "new", new_id, "", "", "", 1),
        )
        names = [new_id, *[m.room_nickname for m in MEMBERS[1:]]]
        text = f"队长 {new_id}\n" + "\n".join(
            f"第{rank}名:{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@隐蔽之裤#566925"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "new-score", "new", new_id, 1000, 1, text, text, 1, 1, ""),
        )
        for trust in (False, True):
            with self.subTest(trust=trust):
                result = analyze_points(self.connection, ROOM, 0, 2000,
                    timezone=ZoneInfo("Asia/Shanghai"), trust_context=trust,
                    aliases=AliasTable((AliasRow("一叶知秋", old_id, old_id),)))
                scored = {r["群昵称"]:r for r in result["points_table"]["rows"]}
                self.assertIn(new_id, scored)
                self.assertNotIn(old_id, scored)
                self.assertEqual(result["car_table"][0]["captain_battle_id"], new_id)

    def test_explicit_missing_suffix_is_not_replaced_by_namesake_relay(self):
        old_id, new_id = "一叶知秋#514773", "一叶知秋#521608"
        self.connection.execute(
            "insert into group_members values (?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "old", old_id, "", "", "", 1),
        )
        names = [new_id, *[m.room_nickname for m in MEMBERS[1:]]]
        final = "队长 新无印\n" + "\n".join(
            f"第{rank}名:{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@隐蔽之裤#566925"
        for relay_name in (old_id, "一叶知秋"):
            with self.subTest(relay_name=relay_name):
                roster = [relay_name, *names[1:]]
                relay = "#接龙\n八排内战\n队长 新无印\n" + "\n".join(
                    f"{i}. {name}" for i, name in enumerate(roster, 1)
                )
                self.connection.execute("delete from messages")
                self.connection.executemany(
                    "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(ROOM, key, "old", old_id, stamp, 1, text, text, 1, 1, "")
                     for key, stamp, text in (("relay", 800, relay), ("final", 1000, final))],
                )
                result = analyze_points(self.connection, ROOM, 0, 2000,
                    timezone=ZoneInfo("Asia/Shanghai"), trust_context=True)
                self.assertEqual(result["car_table"][0]["pending_ids"], [new_id])
                self.assertNotIn(old_id, {r["群昵称"] for r in result["points_table"]["rows"]})

    def _cross_room_message(self, room, key, stamp, *, names=None, valid=1,
                            mention="@隐蔽之裤#566925"):
        names = names or [m.room_nickname for m in MEMBERS]
        text = "队长 新无印\n" + "\n".join(
            f"第{rank}名:{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n" + mention
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (room, key, "wxid_1", "新无印", stamp, 1, text, text, 1, valid,
             "recalled" if not valid else ""),
        )

    def _cross_room_results(self, rooms=(ROOM, "other@chatroom"), start=0, end=3000):
        from wechat_group_stats.workbook_cli import assert_analysis_contract
        results = []
        for room in rooms:
            result = analyze_points(self.connection, room, start, end,
                                    timezone=ZoneInfo("Asia/Shanghai"), trust_context=True)
            result.update(room_short_name=room, room_display_name=room)
            assert_analysis_contract(result)
            results.append(result)
        return results

    def test_native_relay_type_drives_single_unknown_difference_inference(self):
        relay = "#接龙\n" + "\n".join(
            f"{index}. {item.room_nickname}" for index, item in enumerate(MEMBERS, start=1)
        )
        score_names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS[:7]] + ["x"]
        score = "周一内战\n" + "\n".join(
            f"第{rank}名：{name}" for rank, name in zip("一二三四五六七八", score_names)
        ) + "\n@萌友小鹿机器人"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "native-relay", "wxid_1", "新无印#5001", 900, 1,
                 relay, relay, 227633266737, 1, ""),
                (ROOM, "native-final", "wxid_1", "新无印#5001", 1000, 2,
                 score, score, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection, ROOM, 0, 2000, timezone=ZoneInfo("Asia/Shanghai")
        )

        inferred = result["valid_messages"][0]["participants"][-1]
        self.assertEqual(inferred["member_username"], MEMBERS[7].username)
        self.assertEqual(inferred["match_method"], "context_relay_difference")
        self.assertEqual(result["car_table"][0]["relay_messages"][0]["message_key"], "native-relay")

    def test_sunday_process_header_is_not_reported_as_ordinary_chat(self):
        process = "记分叠加日 队长 新无印\n新无印4 炉石战旗小白白1"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "sunday-process", "wxid_1", "新无印#5001", 1000, 1,
             process, process, 1, 1, ""),
        )

        result = analyze_points(
            self.connection, ROOM, 0, 2000, timezone=ZoneInfo("Asia/Shanghai")
        )

        self.assertEqual(result["all_messages"][0]["analysis_status"], "积分过程模板")

    def test_cross_room_identical_result_counts_once_and_retains_audit(self):
        from wechat_group_stats.captain_points import _captain_counts
        self._cross_room_message(ROOM, "old", 1000)
        self._cross_room_message("other@chatroom", "new", 1100)
        older, newer = self._cross_room_results()
        self.assertEqual([older["car_count"], newer["car_count"]], [0, 1])
        self.assertEqual(older["total_points"] + newer["total_points"], 36)
        self.assertEqual(older["all_message_count"], 1)
        self.assertIn("跨群重复", older["all_messages"][0]["analysis_status"])
        self.assertIn("msg-new", older["all_messages"][0]["analysis_status"])
        self.assertEqual(older["deduplicated_messages"][0]["duplicate_of_room"], "other@chatroom")
        self.assertEqual(older["pending_matches"], [])
        self.assertEqual(len(newer["points_table"]["rows"]), 8)
        self.assertEqual(sum(_captain_counts([older, newer]).values()), 1)

    def test_self_sent_bot_query_reply_is_never_a_scoring_candidate(self):
        self.connection.execute(
            "alter table messages add column is_self_sent integer not null default 0"
        )
        bot_reply = (
            "@隐蔽之裤#566925 找到了！\n"
            "S3｜隐蔽之裤#566925\n"
            "积分：475 分\n积分排名：第 24 名\n场次：49 场\n"
            "场次排名：第 56 名\n场均分：5.26\n开车次数：1 次"
        )
        self.connection.execute(
            """
            insert into messages (
                room_username, message_key, sender_username, sender_room_nickname,
                created_at, sort_seq, content, raw_content, local_type, is_valid,
                invalid_reason, is_self_sent
            ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ROOM, "local:bot-reply", "wxid-bot", "萌友小鹿机器人", 1000, 1,
             bot_reply, bot_reply, 1, 1, "", 1),
        )

        result = analyze_points(
            self.connection, ROOM, 0, 2000,
            timezone=ZoneInfo("Asia/Shanghai"), trust_context=True,
        )

        self.assertEqual(result["car_count"], 0)
        self.assertEqual(result["rejected_messages"], [])
        self.assertEqual(result["all_message_count"], 1)
        self.assertEqual(result["all_messages"][0]["analysis_status"], "普通消息")

    def test_cross_room_same_roster_different_result_is_not_duplicate(self):
        names = [m.room_nickname for m in MEMBERS]
        self._cross_room_message(ROOM, "a", 1000, names=names)
        names[0], names[1] = names[1], names[0]
        self._cross_room_message("other@chatroom", "b", 1100, names=names)
        results = self._cross_room_results()
        self.assertEqual([r["car_count"] for r in results], [1, 1])

    def test_cross_room_outside_window_and_recalled_peer_do_not_suppress(self):
        self._cross_room_message(ROOM, "a", 1000)
        self._cross_room_message("other@chatroom", "recalled", 1100, valid=0)
        self._cross_room_message("other@chatroom", "later", 1601)
        results = self._cross_room_results()
        self.assertEqual([r["car_count"] for r in results], [1, 1])

    def test_trust_audit_sheets_match_battletag_scoring_rule(self):
        self.connection.execute(
            "insert into group_members values (?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "wxid_untagged", "无标签玩家", "global_untagged", "", "", 1),
        )
        names = [item.room_nickname for item in MEMBERS[:7]] + ["无标签玩家"]
        self._cross_room_message(ROOM, "untagged", 1000, names=names)

        result = analyze_points(
            self.connection, ROOM, 0, 3000,
            timezone=ZoneInfo("Asia/Shanghai"), trust_context=True,
        )

        self.assertEqual(result["pending_message_count"], 1)
        self.assertEqual(
            [row["input_id"] for row in result["pending_matches"]], ["无标签玩家"],
        )
        self.assertNotIn(
            "无标签玩家",
            {row["input_id"] for row in result["auto_confirmed_matches"]},
        )
        self.assertNotIn(
            "无标签玩家", {row["群昵称"] for row in result["points_table"]["rows"]},
        )

    def test_cross_room_manually_voided_peer_does_not_suppress(self):
        self._cross_room_message(ROOM, "a", 1000)
        self._cross_room_message("other@chatroom", "voided", 1100)
        with tempfile.TemporaryDirectory() as directory:
            invalidations = Path(directory) / "invalidations.csv"
            invalidations.write_text(
                "群ID,消息ID,作废\nother@chatroom,msg-voided,是\n", encoding="utf-8",
            )
            result = analyze_points(
                self.connection, ROOM, 0, 3000,
                timezone=ZoneInfo("Asia/Shanghai"), trust_context=True,
                score_invalidations_path=invalidations,
            )
        self.assertEqual(result["car_count"], 1)
        self.assertEqual(result["cross_room_deduplicated_message_count"], 0)
        self.assertEqual(result["total_points"], 36)

    def test_cross_room_short_name_and_battletag_match(self):
        self._cross_room_message(ROOM, "a", 1000,
                                 names=[m.room_nickname.split("#")[0] for m in MEMBERS])
        self._cross_room_message("other@chatroom", "b", 1100)
        self.assertEqual([r["car_count"] for r in self._cross_room_results()], [0, 1])

    def test_cross_room_homonyms_with_conflicting_battletags_stay_separate(self):
        self.connection.executemany("insert into group_members values (?, ?, ?, ?, ?, ?, ?)", [
            ("other@chatroom", "other-" + m.username,
             m.room_nickname.split("#")[0] + "#9999", "", "", "", 1) for m in MEMBERS
        ])
        names = [m.room_nickname.split("#")[0] for m in MEMBERS]
        self._cross_room_message(ROOM, "a", 1000, names=names)
        self._cross_room_message("other@chatroom", "b", 1100, names=names)
        self.assertEqual([r["car_count"] for r in self._cross_room_results()], [1, 1])

    def test_cross_room_same_time_and_message_key_have_stable_room_tiebreak(self):
        self._cross_room_message(ROOM, "same", 1000)
        self._cross_room_message("other@chatroom", "same", 1000)
        results = self._cross_room_results()
        self.assertEqual([r["car_count"] for r in results], [1, 0])
        reversed_results = self._cross_room_results(rooms=("other@chatroom", ROOM))
        self.assertEqual([r["car_count"] for r in reversed_results], [0, 1])

    def test_cross_room_midnight_boundary_decision_matches_combined_period(self):
        self._cross_room_message(ROOM, "before", 1999)
        self._cross_room_message("other@chatroom", "after", 2001)
        first = self._cross_room_results(start=1000, end=2000)
        second = self._cross_room_results(start=2000, end=3000)
        combined = self._cross_room_results(start=1000, end=3000)
        self.assertEqual(sum(r["total_points"] for r in first + second), 36)
        self.assertEqual(sum(r["total_points"] for r in combined), 36)

    def test_cross_room_forward_does_not_bypass_mention_hold(self):
        from datetime import datetime
        stamp = int(datetime(2026, 9, 4, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
        self._cross_room_message(ROOM, "held", stamp)
        self._cross_room_message("other@chatroom", "copy", stamp+10, mention="@萌友小鹿机器人")
        results = self._cross_room_results(start=stamp, end=stamp+100)
        self.assertEqual(sum(r["car_count"] for r in results), 1)
        self.assertEqual(sum(r["total_points"] for r in results), 0)
        self.assertEqual(results[1]["pending_message_count"], 1)
        self.assertTrue(results[1]["car_table"][0]["scoring_hold_reason"])

    def test_cross_room_unknown_placeholders_are_not_identity_evidence(self):
        names = [m.room_nickname for m in MEMBERS]
        names[-1] = "x"
        self._cross_room_message(ROOM, "a", 1000, names=names)
        self._cross_room_message("other@chatroom", "b", 1100, names=names)
        self.assertEqual([r["car_count"] for r in self._cross_room_results()], [1, 1])

    def test_cross_room_forward_back_to_original_room_keeps_one_latest(self):
        self._cross_room_message(ROOM, "first", 1000)
        self._cross_room_message("other@chatroom", "second", 1100)
        self._cross_room_message(ROOM, "third", 1200)
        first, second = self._cross_room_results()
        self.assertEqual([r["car_count"] for r in [first, second]], [1, 0])
        self.assertEqual(first["valid_messages"][0]["message_key"], "third")

    def test_cross_room_ambiguous_name_cannot_bridge_conflicting_exact_ids(self):
        from dataclasses import replace
        from wechat_group_stats.points import _cross_room_result_matches
        index = MemberIndex(MEMBERS)
        text = "\n".join(f"第{rank}名:{m.room_nickname}"
                         for rank, m in zip("一二三四五六七八", MEMBERS)) + "\n@隐蔽之裤#566925"
        first = parse_score_message(row("a", text), index)
        ambiguous = replace(first, entries=[replace(first.entries[0], member=None,
                            match_method="ambiguous", match_confidence=0), *first.entries[1:]])
        self.assertFalse(_cross_room_result_matches(first, ambiguous))

    def test_cross_room_repeated_unresolved_template_stays_one_pending_car(self):
        names = [m.room_nickname for m in MEMBERS]
        names[-1] = "完全未知玩家"
        self._cross_room_message(ROOM, "a", 1000, names=names)
        self._cross_room_message("other@chatroom", "b", 1100, names=names)
        first, second = self._cross_room_results()
        self.assertEqual(first["car_count"], 0)
        self.assertEqual(second["car_count"], 1)
        self.assertEqual(second["pending_message_count"], 1)

    def test_new_bot_mention_candidates_recall_and_name_boundary(self):
        body = "队长 新无印\n" + "\n".join(
            f"第{rank}名:{item.room_nickname}" for rank, item in zip("一二三四五六七八", MEMBERS)
        )
        for key, mention, valid in [("new", "＠萌友小鹿机器人\u2005", 1),
                                    ("recalled", "@萌友小鹿机器人", 0),
                                    ("wrong", "@萌友小鹿机器人小号", 1)]:
            text = body + "\n" + mention
            self.connection.execute("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ROOM, key, "sender", "统计员", 1000, 1, text, text, 1, valid, "recalled" if not valid else ""))
        result = analyze_points(self.connection, ROOM, 0, 2000, timezone=ZoneInfo("Asia/Shanghai"))
        self.assertEqual([r["message_key"] for r in result["valid_messages"]], ["new"])
        self.assertEqual(result["rejected_messages"][0]["reason"], "message_invalid:recalled")
        self.assertEqual(len(result["rejected_messages"]), 1)

    def test_manual_void_excludes_exact_message_on_every_reanalysis(self):
        body = "队长 新无印\n" + "\n".join(
            f"第{rank}名:{item.room_nickname}"
            for rank, item in zip("一二三四五六七八", MEMBERS)
        ) + "\n@萌友小鹿机器人"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "123456789", "wxid_1", "新无印", 1000, 1,
             body, body, 1, 1, ""),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalidations.csv"
            baseline = analyze_points(
                self.connection, ROOM, 0, 2000,
                timezone=ZoneInfo("Asia/Shanghai"),
                score_invalidations_path=path,
            )
            self.assertEqual(baseline["total_points"], 36)
            path.write_text(
                f"群ID,消息ID,作废\n{ROOM},msg-123456789,是\n",
                encoding="utf-8-sig",
            )
            for _ in range(2):
                result = analyze_points(
                    self.connection, ROOM, 0, 2000,
                    timezone=ZoneInfo("Asia/Shanghai"),
                    score_invalidations_path=path,
                )
                self.assertEqual(result["total_points"], 0)
                self.assertEqual(
                    result["rejected_messages"][0]["reason"],
                    "message_invalid:manual_void",
                )
                source_row = next(
                    row for row in result["all_messages"]
                    if row["message_key"] == "123456789"
                )
                self.assertFalse(source_row["is_valid"])
                self.assertEqual(source_row["invalid_reason"], "manual_void")

    def test_mention_cutover_holds_entire_car_even_in_trust_mode(self):
        from datetime import datetime
        from wechat_group_stats.workbook_cli import assert_analysis_contract
        from wechat_group_stats.captain_points import _collect_anomalies
        body = "队长 新无印\n" + "\n".join(
            f"第{rank}名:{item.room_nickname}" for rank, item in zip("一二三四五六七八", MEMBERS)
        )
        for day, mention, held in [
            ("2026-09-03T23:59:59", "@隐蔽之裤#566925", False),
            ("2026-09-03T23:59:59", "@萌友小鹿机器人", True),
            ("2026-09-04T00:00:00", "@隐蔽之裤#566925", True),
            ("2026-09-04T00:00:00", "@萌友小鹿机器人", False),
            ("2026-09-04T00:00:00", "@萌友小鹿机器人 @隐蔽之裤#566925", True),
        ]:
            with self.subTest(day=day, mention=mention):
                moment = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
                stamp = int(moment.timestamp())
                text = body + "\n" + mention
                self.connection.execute("delete from messages")
                self.connection.execute("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (ROOM, "cutover", "sender", "统计员", stamp, 1, text, text, 1, 1, ""))
                result = analyze_points(self.connection, ROOM, stamp-1, stamp+1,
                                        timezone=ZoneInfo("Asia/Shanghai"), trust_context=True)
                result.update(room_short_name="4", room_display_name="测试群")
                assert_analysis_contract(result)
                self.assertEqual(result["car_count"], 1)
                self.assertEqual(result["total_points"], 0 if held else 36)
                self.assertEqual(result["pending_message_count"], int(held))
                self.assertEqual(len(result["pending_matches"]), 8 if held else 0)
                self.assertEqual(len(result["points_table"]["rows"]), 0 if held else 8)
                anomalies = _collect_anomalies([result], moment.date())
                self.assertEqual([a["type"] for a in anomalies], ["报分对象异常"] if held else [])

    def test_cutover_release_requires_room_and_explicit_message_confirmation(self):
        from datetime import datetime
        stamp = int(datetime(2026, 9, 4, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
        text = "\n".join(f"第{rank}名:{item.room_nickname}" for rank, item in zip("一二三四五六七八", MEMBERS)) + "\n@隐蔽之裤#566925"
        self.connection.execute("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "1001", "wxid_1", "新无印", stamp, 1, text, text, 1, 1, ""))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "confirm.csv"
            for room, decision, expected in [("wrong@chatroom", "是", 0), (ROOM, "", 0), (ROOM, "是", 36)]:
                path.write_text(f"群ID,消息ID,确认\n{room},msg-1001,{decision}\n", encoding="utf-8-sig")
                result = analyze_points(self.connection, ROOM, stamp-1, stamp+1,
                                        timezone=ZoneInfo("Asia/Shanghai"), trust_context=True,
                                        score_confirmations_path=path)
                self.assertEqual(result["total_points"], expected)

    def test_absent_confirmed_player_scores_in_strict_mode_and_used_aliases(self):
        alias = AliasRow("凌波微步", "", "凌波微步#5893")
        names = [alias.template_id, *[item.room_nickname for item in MEMBERS[1:]]]
        final = f"队长 {alias.template_id}\n" + "\n".join(
            f"第{rank}名:{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@隐蔽之裤#566925"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "absent-final", "sender", "统计员", 1000, 1, final, final, 1, 1, ""),
        )
        for trust in [False, True]:
            with self.subTest(trust=trust):
                result = analyze_points(self.connection, ROOM, 0, 2000,
                                        timezone=ZoneInfo("Asia/Shanghai"),
                                        aliases=AliasTable((alias,)), trust_context=trust)
                self.assertEqual(result["valid_message_count"], 1)
                self.assertEqual(result["pending_matches"], [])
                scored = next(row for row in result["points_table"]["rows"]
                              if row["群昵称"] == alias.battle_id)
                self.assertEqual(scored["合计"], 8)
                self.assertEqual(scored["局数"], 1)
                self.assertEqual(result["car_table"][0]["captain_battle_id"], alias.battle_id)
                self.assertEqual(result["used_aliases"], [{
                    "template_id": alias.template_id, "room_nickname_id": "", "battle_id": alias.battle_id,
                }])
        self.assertEqual(self.connection.execute("select count(*) from group_members").fetchone()[0], 8)

    def test_exact_message_captain_confirmation_overrides_missing_context(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        final = "大白鼠击杀局\n" + "\n".join(
            f"第{rank}名:{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@萌友小鹿机器人"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "7006500299924518070", "sender", "统计员", 1000, 1,
             final, final, 1, 1, ""),
        )
        with tempfile.TemporaryDirectory() as directory:
            confirmation = Path(directory) / "captains.csv"
            confirmation.write_text(
                "消息ID,队长战网ID\nmsg-7006500299924518070,大白鼠233#5349\n",
                encoding="utf-8-sig",
            )
            self.assertEqual(
                load_captain_confirmations(confirmation),
                {"7006500299924518070": "大白鼠233#5349"},
            )
            result = analyze_points(
                self.connection,
                ROOM,
                0,
                2000,
                timezone=ZoneInfo("Asia/Shanghai"),
                captain_confirmations_path=confirmation,
            )

        car = result["car_table"][0]
        self.assertEqual(car["captain_id"], "大白鼠233")
        self.assertEqual(car["captain_battle_id"], "大白鼠233#5349")

    def test_recalled_and_incomplete_messages_are_not_counted(self):
        valid = (
            "积分叠加日模板\n"
            "新无印4 炉石战旗小白白1\n"
            "wpx52 3 战痕辉哥6\n"
            "无名少年7 炉石成就控8\n"
            "我的信仰5 睡之魔神2\n"
            "@隐蔽之裤#566925"
        )
        rows = [
            (ROOM, "valid", "sender", "统计员", 1000, 1, valid, valid, 1, 1, ""),
            (ROOM, "recalled", "sender", "统计员", 1100, 2, valid, valid, 1, 0, "recalled"),
            (
                ROOM,
                "incomplete",
                "sender",
                "统计员",
                1200,
                3,
                "积分叠加日模板\n新无印4\n@隐蔽之裤#566925",
                "积分叠加日模板\n新无印4\n@隐蔽之裤#566925",
                1,
                1,
                "",
            ),
        ]
        self.connection.executemany("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        progress_updates: list[tuple[int, str]] = []
        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
            progress=lambda percent, message: progress_updates.append((percent, message)),
        )
        self.assertEqual(result["valid_message_count"], 1)
        # A bot mention with fewer than four recognizable players is chat or
        # a fragment, not a score candidate and therefore not an anomaly.
        self.assertEqual(result["rejected_message_count"], 1)
        self.assertEqual(
            {item["reason"] for item in result["rejected_messages"]},
            {"message_invalid:recalled"},
        )
        self.assertEqual(progress_updates[-1], (100, "Analysis complete"))
        self.assertEqual(
            [percent for percent, _ in progress_updates],
            sorted(percent for percent, _ in progress_updates),
        )

    def test_single_x_is_inferred_from_complete_relay_roster(self):
        relay = "#接龙\n" + "\n".join(
            f"{index}. {item.room_nickname}"
            for index, item in enumerate(MEMBERS, start=1)
        )
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS[:7]] + ["x"]
        rank_names = "一二三四五六七八"
        score = "萌友杯今日对局\n" + "\n".join(
            f"第{rank_names[index]}名：{name}" for index, name in enumerate(names)
        ) + "\n@隐蔽之裤#566925"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "relay", "captain", "队长", 900, 1, relay, relay, 1, 1, ""),
                (ROOM, "single-x", "sender", "统计员", 1000, 2, score, score, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["valid_message_count"], 1)
        self.assertEqual(result["pending_message_count"], 0)
        inferred = result["valid_messages"][0]["participants"][-1]
        self.assertEqual(inferred["input_id"], "x")
        self.assertEqual(inferred["member_username"], MEMBERS[7].username)
        self.assertEqual(inferred["match_method"], "context_relay_difference")
        self.assertTrue(inferred["is_confirmed"])
        self.assertFalse(inferred["is_unknown_placeholder"])
        self.assertEqual(result["car_table"][0]["scoring_status"], "已记分")
        self.assertEqual(len(result["points_table"]["rows"]), 8)

    def test_single_x_is_inferred_when_complete_relay_has_duplicate_line(self):
        relay_members = [*MEMBERS, MEMBERS[-1]]
        relay = "#接龙\n" + "\n".join(
            f"{index}. {item.room_nickname}"
            for index, item in enumerate(relay_members, start=1)
        )
        # The real 4-group message used the multiplication sign rather than
        # ASCII x; it must still trigger unique relay-difference inference.
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS[:7]] + ["×"]
        rank_names = "一二三四五六七八"
        score = "萌友杯今日对局\n" + "\n".join(
            f"第{rank_names[index]}名：{name}" for index, name in enumerate(names)
        ) + "\n@隐蔽之裤#566925"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "relay-duplicate", "captain", "队长", 900, 1, relay, relay, 1, 1, ""),
                (ROOM, "single-x-duplicate", "sender", "统计员", 1000, 2, score, score, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        inferred = result["valid_messages"][0]["participants"][-1]
        self.assertEqual(inferred["member_username"], MEMBERS[7].username)
        self.assertEqual(inferred["match_method"], "context_relay_difference")
        self.assertEqual(result["car_table"][0]["scoring_status"], "已记分")

    def test_single_non_x_pending_id_is_inferred_from_complete_relay(self):
        relay = "#接龙\n" + "\n".join(
            f"{index}. {item.room_nickname}"
            for index, item in enumerate(MEMBERS, start=1)
        )
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS[:7]] + ["魔神"]
        score = "萌友杯今日对局\n" + "\n".join(
            f"第{rank}名：{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@隐蔽之裤#566925"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "relay-non-x", "captain", "队长", 900, 1, relay, relay, 1, 1, ""),
                (ROOM, "single-pending", "sender", "统计员", 1000, 2, score, score, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        inferred = result["valid_messages"][0]["participants"][-1]
        self.assertEqual(inferred["input_id"], "魔神")
        self.assertEqual(inferred["member_username"], MEMBERS[7].username)
        self.assertEqual(inferred["match_method"], "context_relay_difference")
        self.assertTrue(inferred["is_confirmed"])
        self.assertEqual(result["pending_message_count"], 0)

    def test_relay_difference_is_reapplied_after_duplicate_final(self):
        correct = Member("wxid_silent_correct", "沉默之剑#6001", "", "", "", True)
        other = Member("wxid_silent_other", "沉默之剑#6002", "", "", "", True)
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, correct.username, correct.room_nickname, "", "", "", 1),
                (ROOM, other.username, other.room_nickname, "", "", "", 1),
            ],
        )
        relay_members = [*MEMBERS[:7], correct]
        relay = "#接龙\n" + "\n".join(
            f"{index}. {item.room_nickname}"
            for index, item in enumerate(relay_members, start=1)
        )
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS[:7]] + ["沉默之剑"]
        score = "萌友杯今日对局\n" + "\n".join(
            f"第{rank}名：{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@隐蔽之裤#566925"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "relay-duplicate-final", "captain", "队长", 900, 1, relay, relay, 1, 1, ""),
                (ROOM, "a-old-final", "sender", "统计员", 1000, 2, score, score, 1, 1, ""),
                (ROOM, "z-new-final", "sender", "统计员", 1010, 3, score, score, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["valid_message_count"], 1)
        self.assertEqual(result["valid_messages"][0]["message_key"], "z-new-final")
        inferred = result["valid_messages"][0]["participants"][-1]
        self.assertEqual(inferred["member_username"], correct.username)
        self.assertEqual(inferred["match_method"], "context_relay_difference")
        self.assertEqual(result["pending_message_count"], 0)

    def test_relay_difference_does_not_infer_when_two_ids_are_pending(self):
        relay = "#接龙\n" + "\n".join(
            f"{index}. {item.room_nickname}"
            for index, item in enumerate(MEMBERS, start=1)
        )
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS[:6]] + ["信仰", "魔神"]
        score = "萌友杯今日对局\n" + "\n".join(
            f"第{rank}名：{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@隐蔽之裤#566925"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "relay-two-pending", "captain", "队长", 900, 1, relay, relay, 1, 1, ""),
                (ROOM, "two-pending", "sender", "统计员", 1000, 2, score, score, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        participants = result["pending_messages"][0]["participants"]
        self.assertEqual(
            sum(item["match_method"] == "context_relay_difference" for item in participants),
            0,
        )

    def test_cross_room_exact_member_is_available_without_weakening_local_exact(self):
        other_room = "room6@chatroom"
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, ?, ?, ?, ?)",
            [
                (other_room, "wxid_ghost", "理智的幽灵#511879（北京海淀）", "张磊", "", "", 1),
                (other_room, "wxid_other", "新无印#5999", "", "", "", 1),
            ],
        )
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS[:7]] + ["理智的幽灵"]
        score = "萌友杯今日对局\n" + "\n".join(
            f"第{rank}名：{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@隐蔽之裤#566925"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "cross-room", "sender", "统计员", 1000, 1, score, score, 1, 1, ""),
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        participants = result["valid_messages"][0]["participants"]
        self.assertEqual(participants[0]["member_username"], MEMBERS[0].username)
        self.assertEqual(participants[0]["match_method"], "room_id_exact")
        self.assertEqual(participants[-1]["member_username"], "wxid_ghost")
        self.assertEqual(participants[-1]["match_method"], "cross_room_id_exact")
        self.assertTrue(participants[-1]["is_confirmed"])

    def test_multiple_x_entries_keep_known_scores_but_car_stays_pending(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS[:6]] + ["X", "x"]
        rank_names = "一二三四五六七八"
        score = "任意标题\n" + "\n".join(
            f"第{rank_names[index]}名：{name}" for index, name in enumerate(names)
        ) + "\n@隐蔽之裤#566925"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "multiple-x", "sender", "统计员", 1000, 1, score, score, 1, 1, ""),
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["valid_message_count"], 0)
        self.assertEqual(result["pending_message_count"], 1)
        self.assertEqual(len(result["points_table"]["rows"]), 6)
        self.assertEqual(result["total_points"], 33)
        placeholders = [
            item
            for item in result["pending_messages"][0]["participants"]
            if item["is_unknown_placeholder"]
        ]
        self.assertEqual(len(placeholders), 2)
        self.assertTrue(all(not item["member_username"] for item in placeholders))
        self.assertEqual(result["pending_matches"], [])
        self.assertEqual(result["car_table"][0]["pending_ids"], ["第7名（X）", "第8名（X）"])
        self.assertTrue(result["car_table"][0]["scoring_status"].startswith("待确认："))

    def test_one_resolved_player_scores_while_other_ids_wait_for_confirmation(self):
        names = [MEMBERS[0].room_nickname, *[f"未知玩家{index}" for index in range(2, 9)]]
        score = "冲分活动\n" + "\n".join(
            f"第{rank}名：{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@萌友小鹿机器人"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "one-known", "sender", "统计员", 1000, 1, score, score, 1, 1, ""),
        )

        result = analyze_points(
            self.connection, ROOM, 0, 2000, timezone=ZoneInfo("Asia/Shanghai")
        )

        self.assertEqual(result["rejected_message_count"], 0)
        self.assertEqual(result["pending_message_count"], 1)
        self.assertEqual(result["total_points"], 8)
        self.assertEqual(len(result["points_table"]["rows"]), 1)
        self.assertEqual(result["points_table"]["rows"][0]["群昵称"], MEMBERS[0].battle_id)
        self.assertEqual(len(result["car_table"][0]["pending_ids"]), 7)

    def test_exact_four_player_relay_makes_four_x_rank_push_car_complete(self):
        selected = [MEMBERS[index] for index in (0, 1, 4, 6)]
        relay = "#接龙\n冲分活动\n" + "\n".join(
            f"{index}. {item.room_nickname}"
            for index, item in enumerate(selected, start=1)
        )
        placements = [
            selected[0].room_nickname,
            selected[1].room_nickname,
            "×",
            "×",
            selected[2].room_nickname,
            "×",
            selected[3].room_nickname,
            "×",
        ]
        score = "新无印203\n" + "\n".join(
            f"第{rank}名：{name}" for rank, name in zip("一二三四五六七八", placements)
        ) + "\n@萌友小鹿机器人"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "relay-four", selected[0].username, selected[0].room_nickname,
                 900, 1, relay, relay, 1, 1, ""),
                (ROOM, "score-four", selected[0].username, selected[0].room_nickname,
                 1000, 2, score, score, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection, ROOM, 0, 2000, timezone=ZoneInfo("Asia/Shanghai")
        )

        self.assertEqual(result["valid_message_count"], 1)
        self.assertEqual(result["pending_message_count"], 0)
        self.assertEqual(result["total_points"], 21)
        self.assertEqual(len(result["points_table"]["rows"]), 4)
        self.assertEqual(result["car_table"][0]["pending_ids"], [])
        self.assertEqual(result["car_table"][0]["scoring_status"], "已记分（4人冲分车）")
        self.assertEqual(result["car_table"][0]["relay_messages"][0]["message_key"], "relay-four")
        self.assertEqual(result["car_table"][0]["time"], "08:15:00")

    def test_fill_sender_context_improves_non_exact_match_and_all_messages_are_kept(self):
        partial = (
            "积分叠加日模板队长新无印328\n"
            "新无印4 炉石战旗小白白1\n"
            "wps52 3 战痕辉哥6\n"
            "无名少年7 炉石成就控8\n"
            "我的信仰5 睡之魔神2"
        )
        final = partial + "\n@隐蔽之裤#566925"
        rows = [
            (ROOM, "partial", "wxid_3", "wpx52#5003", 900, 1, partial, partial, 1, 1, ""),
            (ROOM, "final", "sender", "统计员", 1000, 2, final, final, 1, 1, ""),
            (ROOM, "ordinary", "sender", "统计员", 1100, 3, "普通消息", "普通消息", 1, 1, ""),
        ]
        self.connection.executemany("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )
        pending = next(item for item in result["pending_matches"] if item["input_id"] == "wps52")
        self.assertEqual(pending["suggested_room_nickname"], "wpx52#5003")
        self.assertIn("fuzzy", pending["match_methods"])
        self.assertIn("context_score_fill_sender", pending["match_methods"])
        self.assertGreaterEqual(len(pending["matching_rules"]), 2)
        self.assertEqual(pending["car_number"], "车01_01-01_08-15")
        self.assertIn("首次发送了该 ID 的 3 分版本", pending["context_evidence"])
        self.assertEqual(result["car_count"], 1)
        self.assertEqual(len(result["car_table"]), 1)
        car = result["car_table"][0]
        self.assertEqual(car["car_number"], "车01_01-01_08-15")
        self.assertEqual(car["time"], "08:15:00")
        self.assertEqual(car["relay_messages"], [])
        self.assertEqual(
            [message["message_key"] for message in car["score_messages"]],
            ["partial"],
        )
        self.assertEqual(car["score_first_message"]["message_key"], "partial")
        self.assertEqual(car["score_last_message"]["message_key"], "final")
        self.assertEqual(car["final_message"]["message_key"], "final")
        self.assertEqual(car["pending_ids"], ["wps52"])
        self.assertEqual(car["scoring_status"], "待确认：wps52")
        self.assertEqual(result["rank_table"]["columns"][1], car["car_number"])
        self.assertEqual(result["points_table"]["columns"][1], car["car_number"])
        self.assertEqual(len(result["points_table"]["rows"]), 7)
        self.assertEqual(result["total_points"], 63)
        self.assertEqual(result["all_message_count"], 3)
        self.assertEqual(
            {item["analysis_status"] for item in result["all_messages"]},
            {"积分过程模板", "积分待确认", "普通消息"},
        )
        trusted_result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
            trust_context=True,
        )
        self.assertTrue(trusted_result["trust_context"])
        self.assertEqual(trusted_result["car_table"][0]["pending_ids"], [])
        self.assertEqual(trusted_result["car_table"][0]["scoring_status"], "已记分")
        self.assertEqual(trusted_result["valid_message_count"], 1)
        self.assertEqual(trusted_result["pending_message_count"], 0)
        auto_confirmed = next(
            item
            for item in trusted_result["auto_confirmed_matches"]
            if item["input_id"] == "wps52"
        )
        self.assertIn("fuzzy", auto_confirmed["match_methods"])
        self.assertIn("context_score_fill_sender", auto_confirmed["match_methods"])
        self.assertGreaterEqual(len(auto_confirmed["matching_rules"]), 2)

    def test_car_id_uses_first_eight_player_relay_timestamp_and_keeps_all_relay_messages(self):
        relay_names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        relay_seven = "328\n#接龙\n" + "\n".join(
            f"{index}. {name}" for index, name in enumerate(relay_names[:7], start=1)
        )
        relay_eight = "328\n#接龙\n" + "\n".join(
            f"{index}. {name}" for index, name in enumerate(relay_names, start=1)
        )
        final = (
            "积分叠加日模板队长新无印328\n"
            "新无印4 炉石战旗小白白1\n"
            "wpx52 3 战痕辉哥6\n"
            "无名少年7 炉石成就控8\n"
            "我的信仰5 睡之魔神2\n"
            "@隐蔽之裤#566925"
        )
        rows = [
            (ROOM, "relay-7", "wxid_1", "新无印#5001", 700, 1, relay_seven, relay_seven, 1, 1, ""),
            (ROOM, "relay-8", "wxid_8", "睡之魔神#5008", 800, 2, relay_eight, relay_eight, 1, 1, ""),
            (ROOM, "final", "wxid_1", "新无印#5001", 1000, 3, final, final, 1, 1, ""),
        ]
        self.connection.executemany("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )
        car = result["car_table"][0]
        self.assertEqual(car["car_number"], "车01_01-01_08-13")
        self.assertEqual(car["time"], "08:13:20")
        self.assertEqual(
            [message["message_key"] for message in car["relay_messages"]],
            ["relay-7", "relay-8"],
        )

    def test_unrelated_name_introducer_is_not_identity_evidence(self):
        before = (
            "积分叠加日模板队长新无印328\n"
            "新无印4 炉石战旗小白白1\n"
            "旧名字3 战痕辉哥6\n"
            "无名少年7 炉石成就控8\n"
            "我的信仰5 睡之魔神2"
        )
        final = (
            "积分叠加日模板队长新无印328\n"
            "新无印4 炉石战旗小白白1\n"
            "陌生战网ID3 战痕辉哥6\n"
            "无名少年7 炉石成就控8\n"
            "我的信仰5 睡之魔神2\n"
            "@隐蔽之裤#566925"
        )
        rows = [
            (ROOM, "before", "wxid_1", "新无印#5001", 900, 1, before, before, 1, 1, ""),
            (ROOM, "final", "wxid_3", "wpx52#5003", 1000, 2, final, final, 1, 1, ""),
        ]
        self.connection.executemany("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        strict_result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )
        introduced = next(
            item for item in strict_result["pending_matches"] if item["input_id"] == "陌生战网ID"
        )
        self.assertEqual(introduced["match_method"], "not_found")
        self.assertEqual(introduced["confidence_level"], "未匹配")
        self.assertEqual(strict_result["auto_confirmed_matches"], [])

        trusted_result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
            trust_context=True,
        )
        self.assertEqual(trusted_result["valid_message_count"], 0)
        self.assertEqual(trusted_result["pending_message_count"], 1)
        self.assertEqual(trusted_result["auto_confirmed_matches"], [])

    def test_unique_member_match_survives_unrelated_final_sender(self):
        lonely = Member(
            "wxid_lonely", "有局丨孤独患者#5224", "", "", "", True,
        )
        helper = Member(
            "wxid_helper", "外面下雨了#5965", "", "", "", True,
        )
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, lonely.username, lonely.room_nickname, lonely.global_nickname, "", "", 1),
                (ROOM, helper.username, helper.room_nickname, helper.global_nickname, "", "", 1),
            ],
        )
        known = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        before_names = [known[0], "待补", *known[2:]]
        final_names = [known[0], "孤独患者", *known[2:]]

        def template(names: list[str], mention: str = "") -> str:
            return "八排内战车队 队长新无印\n" + "\n".join(
                f"第{rank}名:{name}"
                for rank, name in zip("一二三四五六七八", names)
            ) + mention

        before = template(before_names)
        final = template(final_names, "\n@萌友小鹿机器人")
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "before-lonely", "wxid_1", "新无印#5001", 900, 1,
                 before, before, 1, 1, ""),
                (ROOM, "final-lonely", helper.username, helper.room_nickname, 1000, 2,
                 final, final, 1, 1, ""),
            ],
        )

        strict = analyze_points(
            self.connection, ROOM, 0, 2000, timezone=ZoneInfo("Asia/Shanghai")
        )
        strict_match = next(
            item for item in strict["pending_matches"] if item["input_id"] == "孤独患者"
        )
        self.assertEqual(strict_match["match_method"], "unique_contains")
        self.assertEqual(strict_match["suggested_room_nickname"], lonely.room_nickname)

        trusted = analyze_points(
            self.connection, ROOM, 0, 2000,
            timezone=ZoneInfo("Asia/Shanghai"), trust_context=True,
        )
        self.assertEqual(trusted["valid_message_count"], 1)
        participant = next(
            item for item in trusted["valid_messages"][0]["participants"]
            if item["input_id"] == "孤独患者"
        )
        self.assertEqual(participant["member_username"], lonely.username)
        self.assertEqual(participant["match_method"], "unique_contains")
        self.assertEqual(participant["match_confidence"], 0.9)

    def test_captain_mention_keeps_score_revisions_and_formal_battle_id(self):
        captain = Member("wxid_milk", "请多多奶我#51111（备注）", "", "", "", True)
        self.connection.execute(
            "insert into group_members values (?, ?, ?, ?, ?, ?, ?)",
            (ROOM, captain.username, captain.room_nickname, "", "", "", 1),
        )
        names = ["请多多奶我", *[item.room_nickname.split("#", 1)[0] for item in MEMBERS[1:]]]
        body = weekend_score_lines(names)
        partial = f"积分叠加日模板队长请多多奶我\n{body}"
        final = f"积分叠加日模板队长请多多奶我@隐蔽之裤#566925\n{body}"
        rows = [
            (ROOM, "partial", "wxid_milk", captain.room_nickname, 900, 1, partial, partial, 1, 1, ""),
            (ROOM, "final", "wxid_milk", captain.room_nickname, 1000, 2, final, final, 1, 1, ""),
        ]
        self.connection.executemany("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )
        self.assertEqual(result["car_count"], 1)
        car = result["car_table"][0]
        self.assertEqual(car["captain_id"], "请多多奶我")
        self.assertEqual(car["captain_battle_id"], "请多多奶我#51111")
        self.assertEqual(
            [message["message_key"] for message in car["score_messages"]],
            ["partial"],
        )

    def test_free_form_final_captain_line_populates_car_captain(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        rank_names = "一二三四五六七八"
        final = (
            "萌友杯击杀局 队长炉石战旗小白白\n"
            + "\n".join(
                f"第{rank_names[index]}名：{name}"
                for index, name in enumerate(names)
            )
            + "\n@隐蔽之裤#566925"
        )
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "free-captain", "wxid_2", "炉石战旗小白白#5002", 1000, 1, final, final, 1, 1, ""),
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["car_table"][0]["captain_id"], "炉石战旗小白白")
        self.assertEqual(
            result["car_table"][0]["captain_battle_id"],
            "炉石战旗小白白#5002",
        )

    def test_generated_depart_template_reads_captain_from_second_line(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        final = (
            "八排内战  今晚欢乐局\n"
            "队长 新无印#5001\n"
            + "\n".join(
                f"第{rank}名:{name}"
                for rank, name in zip("一二三四五六七八", names)
            )
            + "\n@萌友小鹿机器人"
        )
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "generated-depart", "wxid_1", "新无印#5001", 1000, 1,
             final, final, 1, 1, ""),
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["car_table"][0]["captain_id"], "新无印")
        self.assertEqual(
            result["car_table"][0]["captain_battle_id"],
            "新无印#5001",
        )

    def test_two_cars_count_same_captain_when_second_omits_rank_colon(self):
        from wechat_group_stats.captain_points import _captain_counts

        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        for number, timestamp in [("一", 1000), ("二", 5000)]:
            # Distinct results, not an identical final-score resend.
            game_names = names if number == "一" else names[1:] + names[:1]
            final = f"队长 新无印 第{number}车\n" + "\n".join(
                f"第{rank}名{'' if number == '二' and rank == '一' else ':'}{name}"
                for rank, name in zip("一二三四五六七八", game_names)
            ) + "\n@隐蔽之裤#566925"
            self.connection.execute(
                "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ROOM, f"car-{number}", "wxid_1", "新无印#5001", timestamp, timestamp,
                 final, final, 1, 1, ""),
            )
        result = analyze_points(self.connection, ROOM, 0, 6000, timezone=ZoneInfo("Asia/Shanghai"))
        self.assertEqual(result["valid_message_count"], 2)
        self.assertEqual(_captain_counts([result])["新无印#5001"], 2)

    def test_single_blank_rank_row_is_an_x_placeholder(self):
        for blank in ["", " ", ":", "：：  "]:
            with self.subTest(blank=blank):
                final = "队长 新无印\n第一名" + blank + "\n" + "\n".join(
                    f"第{rank}名:{item.room_nickname}"
                    for rank, item in zip("二三四五六七八", MEMBERS[1:])
                ) + "\n@隐蔽之裤#566925"
                self.connection.execute("delete from messages")
                self.connection.execute(
                    "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (ROOM, "blank", "wxid_1", "新无印#5001", 1000, 1, final, final, 1, 1, ""),
                )
                result = analyze_points(self.connection, ROOM, 0, 2000, timezone=ZoneInfo("Asia/Shanghai"))
                self.assertEqual(result["valid_message_count"], 0)
                self.assertEqual(result["pending_message_count"], 1)
                self.assertEqual(result["rejected_message_count"], 0)
                blank_entry = result["pending_messages"][0]["participants"][0]
                self.assertEqual(blank_entry["input_id"], "x")
                self.assertTrue(blank_entry["is_unknown_placeholder"])
                self.assertEqual(result["car_table"][0]["pending_ids"], ["第1名（X）"])
                self.assertTrue(result["car_table"][0]["scoring_status"].startswith("待确认："))

    def test_single_x_then_complete_correction_counts_once_and_confirms_x(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]

        def score(fourth: str) -> str:
            values = [*names]
            values[3] = fourth
            return "下午档队长新无印\n" + "\n".join(
                f"第{rank}名:{name}"
                for rank, name in zip("一二三四五六七八", values)
            ) + "\n@萌友小鹿机器人"

        first = score("x")
        corrected = score(names[3])
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "single-x", "wxid_2", "统计员", 1000, 1,
                 first, first, 1, 1, ""),
                # The final repost may arrive just after the ordinary ten-minute
                # roster window; exact seven-rank evidence remains valid for 30m.
                (ROOM, "complete-correction", "wxid_4", "战痕辉哥#5004", 1674, 2,
                 corrected, corrected, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            3000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["car_count"], 1)
        self.assertEqual(result["valid_message_count"], 1)
        self.assertEqual(result["total_points"], 36)
        self.assertEqual(result["valid_messages"][0]["message_key"], "complete-correction")
        self.assertEqual(result["car_table"][0]["captain_id"], "新无印")
        self.assertEqual(result["car_table"][0]["captain_battle_id"], "新无印#5001")
        duplicate = result["deduplicated_messages"][0]
        self.assertEqual(duplicate["message_key"], "single-x")
        self.assertEqual(
            duplicate["deduplication_reason"],
            "single_unknown_corrected_result",
        )
        inferred = next(
            participant
            for participant in duplicate["participants"]
            if participant["rank"] == 4
        )
        self.assertEqual(inferred["room_nickname"], "战痕辉哥#5004")
        self.assertEqual(inferred["match_method"], "context_corrected_result")
        self.assertTrue(inferred["is_confirmed"])
        status = next(
            message["analysis_status"]
            for message in result["all_messages"]
            if message["message_key"] == "single-x"
        )
        self.assertIn("单个X已由完整更正消息确认", status)

    def test_single_blank_rank_is_inferred_from_complete_relay_roster(self):
        relay = "#接龙\n" + "\n".join(
            f"{index}. {item.room_nickname}"
            for index, item in enumerate(MEMBERS, start=1)
        )
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS[:7]]
        score = "萌友杯今日对局\n" + "\n".join(
            [
                *(f"第{rank}名：{name}" for rank, name in zip("一二三四五六七", names)),
                "第八名：",
            ]
        ) + "\n@萌友小鹿机器人"
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "relay-blank", "captain", "队长", 900, 1, relay, relay, 1, 1, ""),
                (ROOM, "single-blank", "sender", "统计员", 1000, 2, score, score, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["valid_message_count"], 1)
        self.assertEqual(result["pending_message_count"], 0)
        inferred = result["valid_messages"][0]["participants"][-1]
        self.assertEqual(inferred["input_id"], "x")
        self.assertEqual(inferred["member_username"], MEMBERS[7].username)
        self.assertEqual(inferred["match_method"], "context_relay_difference")
        self.assertTrue(inferred["is_confirmed"])
        self.assertFalse(inferred["is_unknown_placeholder"])
        self.assertEqual(result["car_table"][0]["scoring_status"], "已记分")

    def test_multiple_blank_rank_rows_score_known_players_and_leave_x_pending(self):
        names = [item.room_nickname for item in MEMBERS[:6]]
        final = "队长 新无印\n" + "\n".join(
            [
                *(f"第{rank}名：{name}" for rank, name in zip("一二三四五六", names)),
                "第七名：",
                "第八名：",
            ]
        ) + "\n@隐蔽之裤#566925"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "multiple-blanks", "wxid_1", "新无印#5001", 1000, 1,
             final, final, 1, 1, ""),
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["valid_message_count"], 0)
        self.assertEqual(result["pending_message_count"], 1)
        self.assertEqual(result["rejected_message_count"], 0)
        self.assertEqual(result["total_points"], 33)
        self.assertEqual(
            result["car_table"][0]["pending_ids"],
            ["第7名（X）", "第8名（X）"],
        )

    def test_one_named_player_and_seven_blank_or_x_rows_is_partial_score(self):
        final = "队长 新无印\n" + "\n".join([
            f"第一名：{MEMBERS[0].room_nickname}",
            "第二名：x",
            "第三名：×",
            "第四名：",
            "第五名：",
            "第六名：x",
            "第七名：",
            "第八名：",
        ]) + "\n@萌友小鹿机器人"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "mostly-unknown", "wxid_1", "新无印#5001", 1000, 1,
             final, final, 1, 1, ""),
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["candidate_message_count"], 1)
        self.assertEqual(result["pending_message_count"], 1)
        self.assertEqual(result["rejected_message_count"], 0)
        self.assertEqual(result["total_points"], 8)
        self.assertEqual(len(result["car_table"][0]["pending_ids"]), 7)

    def test_omitted_rank_row_still_rejects_incomplete_template(self):
        final = "队长 新无印\n" + "\n".join(
            f"第{rank}名:{item.room_nickname}"
            for rank, item in zip("一二三四五六七", MEMBERS[:7])
        ) + "\n@隐蔽之裤#566925"
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "omitted-rank", "wxid_1", "新无印#5001", 1000, 1,
             final, final, 1, 1, ""),
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["car_table"], [])
        self.assertEqual(result["rejected_messages"][0]["reason"], "participant_count_not_8")

    def test_missing_final_captain_uses_first_relay_participant(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        relay = "#接龙\n9.3早起第一把\n\n" + "\n".join(
            f"{index}. {item.room_nickname}"
            for index, item in enumerate(MEMBERS, start=1)
        )
        rank_names = "一二三四五六七八"
        final = (
            "萌友杯击杀局\n"
            + "\n".join(
                f"第{rank_names[index]}名：{name}"
                for index, name in enumerate(names)
            )
            + "\n@隐蔽之裤#566925"
        )
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "captain-relay", "wxid_1", "新无印#5001", 900, 1, relay, relay, 1, 1, ""),
                (ROOM, "captain-final", "wxid_2", "炉石战旗小白白#5002", 1000, 2, final, final, 1, 1, ""),
            ],
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["car_table"][0]["captain_id"], "新无印")
        self.assertEqual(
            result["car_table"][0]["captain_battle_id"],
            "新无印#5001",
        )

    def test_missing_captain_and_relay_stays_pending(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        rank_names = "一二三四五六七八"
        final = (
            "管理内战第二局\n"
            + "\n".join(
                f"第{rank_names[index]}名：{name}"
                for index, name in enumerate(names)
            )
            + "\n@隐蔽之裤#566925"
        )
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ROOM,
                "sender-captain-final",
                "wxid_2",
                "炉石战旗小白白#5002（复读机）",
                1000,
                1,
                final,
                final,
                1,
                1,
                "",
            ),
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["car_table"][0]["captain_id"], "")
        self.assertEqual(result["car_table"][0]["captain_battle_id"], "")

    def test_identical_lone_resend_merges_with_contextual_car_and_keeps_latest(self):
        names = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        relay = "#接龙\n" + "\n".join(
            f"{index}. {name}" for index, name in enumerate(names, start=1)
        )
        final = (
            "积分叠加日模板队长新无印\n"
            f"{weekend_score_lines(names)}\n"
            "@隐蔽之裤#566925"
        )
        rows = [
            (ROOM, "relay", "wxid_1", "新无印#5001", 100, 1, relay, relay, 1, 1, ""),
            (ROOM, "old-final", "wxid_1", "新无印#5001", 1000, 2, final, final, 1, 1, ""),
            (ROOM, "latest-final", "wxid_1", "新无印#5001", 2200, 3, final, final, 1, 1, ""),
        ]
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

        result = analyze_points(
            self.connection,
            ROOM,
            0,
            3000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )

        self.assertEqual(result["car_count"], 1)
        self.assertEqual(result["valid_message_count"], 1)
        self.assertEqual(result["deduplicated_message_count"], 1)
        self.assertEqual(result["valid_messages"][0]["message_key"], "latest-final")
        self.assertEqual(result["car_table"][0]["final_message"]["message_key"], "latest-final")
        self.assertEqual(
            [message["message_key"] for message in result["car_table"][0]["relay_messages"]],
            ["relay"],
        )
        self.assertEqual(
            result["deduplicated_messages"][0]["deduplication_reason"],
            "exact_result_standalone",
        )
        old_message = next(
            message for message in result["all_messages"] if message["message_key"] == "old-final"
        )
        self.assertEqual(old_message["analysis_status"], "完全相同的孤立重复登记")

    def test_consecutive_cars_keep_separate_relay_and_score_processes(self):
        extra = member(9, "额外选手")
        self.connection.execute(
            "insert into group_members values (?, ?, ?, ?, ?, ?, ?)",
            (ROOM, extra.username, extra.room_nickname, extra.global_nickname, "", "", 1),
        )
        names_a = [item.room_nickname.split("#", 1)[0] for item in MEMBERS]
        names_b = [*names_a[:7], "额外选手"]

        def relay_text(names: list[str], count: int) -> str:
            return "#接龙\n" + "\n".join(
                f"{index}. {name}" for index, name in enumerate(names[:count], start=1)
            )

        body_a = weekend_score_lines(names_a)
        body_b = weekend_score_lines(names_b)
        draft_a = f"积分叠加日模板队长新无印\n{body_a}"
        final_a = f"{draft_a}\n@隐蔽之裤#566925"
        draft_b = f"积分叠加日模板队长额外选手\n{body_b}"
        final_b = f"积分叠加日模板队长额外选手@隐蔽之裤#566925\n{body_b}"
        rows = [
            (ROOM, "relay-a-7", "wxid_1", "新无印#5001", 100, 1, relay_text(names_a, 7), relay_text(names_a, 7), 1, 1, ""),
            (ROOM, "relay-a-8", "wxid_8", "睡之魔神#5008", 150, 2, relay_text(names_a, 8), relay_text(names_a, 8), 1, 1, ""),
            (ROOM, "draft-a", "wxid_1", "新无印#5001", 200, 3, draft_a, draft_a, 1, 1, ""),
            (ROOM, "final-a", "wxid_1", "新无印#5001", 250, 4, final_a, final_a, 1, 1, ""),
            (ROOM, "relay-b-8", "wxid_9", "额外选手#5009", 300, 5, relay_text(names_b, 8), relay_text(names_b, 8), 1, 1, ""),
            (ROOM, "draft-b", "wxid_9", "额外选手#5009", 400, 6, draft_b, draft_b, 1, 1, ""),
            (ROOM, "final-b", "wxid_9", "额外选手#5009", 450, 7, final_b, final_b, 1, 1, ""),
        ]
        self.connection.executemany("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
        )
        self.assertEqual(result["car_count"], 2)
        first, second = result["car_table"]
        self.assertEqual(
            [message["message_key"] for message in first["relay_messages"]],
            ["relay-a-7", "relay-a-8"],
        )
        self.assertEqual(
            [message["message_key"] for message in second["relay_messages"]],
            ["relay-b-8"],
        )
        self.assertEqual(
            [message["message_key"] for message in first["score_messages"]],
            ["draft-a"],
        )
        self.assertEqual(
            [message["message_key"] for message in second["score_messages"]],
            ["draft-b"],
        )
        self.assertEqual(first["captain_id"], "新无印")
        self.assertEqual(first["captain_battle_id"], "新无印#5001")
        self.assertEqual(second["captain_id"], "额外选手")
        self.assertEqual(second["captain_battle_id"], "额外选手#5009")


if __name__ == "__main__":
    unittest.main()
