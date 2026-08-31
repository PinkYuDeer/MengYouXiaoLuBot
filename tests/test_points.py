from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from wechat_group_stats.points import (
    AliasRow,
    AliasTable,
    Member,
    MemberIndex,
    ScoreEntry,
    ScoreRecord,
    _build_matrix,
    _template_header,
    analyze_points,
    deduplicate_records,
    load_aliases,
    parse_score_message,
    resolve_period,
    save_alias,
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
        first = record.entries[0]
        second = record.entries[1]
        self.assertEqual((first.rank, second.rank), (5, 8))
        self.assertEqual((first.points, second.points), (5, 5))
        self.assertEqual(record.entries[2].member.room_nickname, "wpx52#5003")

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
        self.assertEqual([entry.points for entry in record.entries], list(range(8, 0, -1)))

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
        self.assertEqual(result["rejected_message_count"], 2)
        self.assertEqual(
            {item["reason"] for item in result["rejected_messages"]},
            {"message_invalid:recalled", "invalid_pair_lines"},
        )
        self.assertEqual(progress_updates[-1], (100, "Analysis complete"))
        self.assertEqual(
            [percent for percent, _ in progress_updates],
            sorted(percent for percent, _ in progress_updates),
        )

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

    def test_trust_accepts_context_name_introducer(self):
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
        self.assertEqual(introduced["match_method"], "context_name_introducer")
        self.assertEqual(introduced["confidence_level"], "中")
        self.assertEqual(strict_result["auto_confirmed_matches"], [])

        trusted_result = analyze_points(
            self.connection,
            ROOM,
            0,
            2000,
            timezone=ZoneInfo("Asia/Shanghai"),
            trust_context=True,
        )
        self.assertEqual(trusted_result["valid_message_count"], 1)
        participant = next(
            participant
            for participant in trusted_result["valid_messages"][0]["participants"]
            if participant["input_id"] == "陌生战网ID"
        )
        self.assertEqual(participant["match_method"], "context_name_introducer")
        self.assertEqual(participant["member_username"], "wxid_3")
        automatic = next(
            item
            for item in trusted_result["auto_confirmed_matches"]
            if item["input_id"] == "陌生战网ID"
        )
        self.assertEqual(automatic["match_method"], "context_name_introducer")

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
