from __future__ import annotations

import random
import sqlite3
import tempfile
import unittest
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from openpyxl import Workbook

from wechat_group_stats import online_points, realtime
from wechat_group_stats.points import (
    AliasRow,
    AliasTable,
    MemberIndex,
    is_scoring_candidate_text,
    load_aliases,
    parse_score_message,
    recognized_score_participant_count,
    write_aliases,
)
from wechat_group_stats.realtime import (
    CAR_DEPART_POOL,
    CAR_INVITE_POOL,
    HIGH_AVERAGE_EASTER_EGG_POOL,
    HIGH_CAPTAIN_EASTER_EGG_POOL,
    HIGH_POINTS_EASTER_EGG_POOL,
    LOW_GAMES_EASTER_EGG_POOL,
    PRAISE_DOUBLE_POOL,
    PRAISE_GENERAL_POOL,
    PRAISE_HIGH_AVERAGE_POOL,
    PRAISE_HIGH_CAPTAIN_POOL,
    PRAISE_HIGH_POINTS_POOL,
    PRAISE_LOW_GAMES_POOL,
    PRAISE_TRIPLE_POOL,
    SCOLD_POOL,
    RealtimeEvent,
    _new_state,
    build_bot_response,
    handle_bot_query,
    parse_bot_command,
    parse_bot_command_request,
    read_new_events,
    _load_captain_leaderboard,
    _current_season_for_event,
    alias_command_response,
    parse_quoted_void_target,
    record_score_invalidation,
)


ROOM = "123456789@chatroom"
NOTICE_ROOM = "987654321@chatroom"
TZ = ZoneInfo("Asia/Shanghai")
EVENT_TIME = int(datetime(2026, 9, 10, 12, 0, tzinfo=TZ).timestamp())

EXPECTED_CAR_INVITE_POOL = (
    "收到啦！小鹿这就来把牌桌和名册准备好~",
    "好耶，又要开一桌啦！小鹿正在整理接龙，马上就能招呼大家入座喵。",
    "来啦来啦！小鹿先把这一车的接龙铺好，朋友们准备上车啦。",
    "新的战局要开张啦！小鹿正在把接龙牌摆整齐，很快就可以叫大家上桌啦。",
    "听见招呼啦！小鹿这就准备这一车的接龙名册，炉火旁先给你留个位置喵。",
)


def season() -> online_points.Season:
    return online_points.Season(
        "S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), (), False,
    )


def leaderboard_row(points: int, games: int, average_points: int | None = None) -> dict[str, int]:
    return {
        "points": points,
        "games": games,
        "average_points": points if average_points is None else average_points,
        "average_games": games,
    }


class BotCommandParserTests(unittest.TestCase):
    def test_alias_commands_parse_with_notice_room_gate(self) -> None:
        for source, expected in (
            ("@萌友小鹿机器人 别名 萌萌 萌萌#1234", ("bot_alias", "萌萌 萌萌#1234")),
            ("@萌友小鹿机器人 別名 萌萌", ("bot_alias", "萌萌")),
            ("@萌友小鹿机器人 展示別名 2", ("bot_alias_list", "2")),
            ("@萌友小鹿机器人 刪除別名 萌萌", ("bot_alias_delete", "萌萌")),
        ):
            with self.subTest(source=source):
                self.assertEqual(parse_bot_command_request(source), expected)

    def test_quoted_void_requires_exact_title_and_server_id(self) -> None:
        def source(title: str, server_id: str) -> str:
            return (
                "wxid_sender:\n<?xml version='1.0'?><msg><appmsg>"
                f"<title>{title}</title><type>57</type><refermsg>"
                f"<svrid>{server_id}</svrid><fromusr>{ROOM}</fromusr>"
                "</refermsg></appmsg></msg>"
            )
        for command in ("作废", "废除", "取消"):
            with self.subTest(command=command):
                self.assertEqual(
                    parse_quoted_void_target(source(command, "123456789")),
                    ("123456789", ROOM),
                )
        self.assertIsNone(parse_quoted_void_target(source("这车作废", "123456789")))
        self.assertIsNone(parse_quoted_void_target(source("作废", "0")))
        self.assertIsNone(parse_quoted_void_target("作废\n引用：玩家: 积分消息"))
        desktop = source("作废", "123456789").replace(
            f"<fromusr>{ROOM}</fromusr>", "<fromusr>wxid_author</fromusr><chatusr/>",
        )
        self.assertEqual(parse_quoted_void_target(desktop), ("123456789", ""))
        self.assertEqual(
            parse_quoted_void_target(desktop.replace("<chatusr/>", f"<chatusr>{ROOM}</chatusr>")),
            ("123456789", ROOM),
        )
        self.assertIsNone(parse_quoted_void_target(
            source("作废", "123456789").replace(
                "</refermsg>", "<chatusr>another@chatroom</chatusr></refermsg>",
            ),
        ))

    def test_quoted_void_is_routed_to_exact_scoring_message(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            create table messages (
                room_username text, message_key text, server_id text,
                created_at integer, local_type integer, content text,
                raw_content text, sender_username text,
                sender_room_nickname text,
                sender_room_nickname_is_explicit integer, is_self_sent integer
            );
            create table recall_events (
                room_username text, matched_message_key text, occurred_at integer
            );
            create table group_members (
                room_username text, member_username text, room_nickname text,
                active integer
            );
        """)
        score = "第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁\n@萌友小鹿机器人"
        quoted = (
            f"wxid_sender:\n<msg><appmsg><title>作废</title><type>57</type>"
            f"<refermsg><svrid>123456789</svrid><fromusr>{ROOM}</fromusr>"
            "</refermsg></appmsg></msg>"
        )
        connection.executemany("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            (ROOM, "123456789", "123456789", EVENT_TIME, 1, score, score,
             "wxid-a", "甲#1234", 1, 0),
            (ROOM, "reply", "987654321", EVENT_TIME + 300, 244813135921,
             "作废\n引用：甲: ...", quoted, "wxid-b", "乙#1234", 1, 0),
        ])
        connection.execute(
            "insert into group_members values (?, ?, ?, 1)",
            (ROOM, "wxid-b", "乙#1234"),
        )
        events, cursor, _ = read_new_events(connection, _new_state(), [ROOM])
        self.assertEqual([(item.kind, item.message_key) for item in events], [
            ("message", "123456789"), ("manual_void", "123456789"),
        ])
        self.assertEqual(events[1].created_at, EVENT_TIME)
        self.assertEqual(events[1].content, "reply")
        self.assertEqual(cursor, 2)
        for from_user, chat_user, expected in (
            ("wxid-a", "", True),
            ("wxid-a", ROOM, True),
            ("wxid-a", "other@chatroom", False),
            ("other@chatroom", "", False),
        ):
            with self.subTest(from_user=from_user, chat_user=chat_user):
                desktop = quoted.replace(
                    f"<fromusr>{ROOM}</fromusr>",
                    f"<fromusr>{from_user}</fromusr><chatusr>{chat_user}</chatusr>",
                )
                connection.execute("update messages set raw_content=? where message_key='reply'", (desktop,))
                replay, _, _ = read_new_events(connection, _new_state(message_rowid=1), [ROOM])
                self.assertEqual(any(item.kind == "manual_void" for item in replay), expected)
        connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ROOM, "pasted-xml", "111111111", EVENT_TIME + 400, 1,
             "作废", quoted, "wxid-b", "乙#1234", 1, 0),
        )
        state = _new_state(message_rowid=cursor)
        later, _, _ = read_new_events(connection, state, [ROOM])
        self.assertEqual(later, [])
        connection.close()

    def test_quoted_void_can_target_bot_sent_test_score(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            create table messages (
                room_username text, message_key text, server_id text,
                created_at integer, local_type integer, content text,
                raw_content text, sender_username text,
                sender_room_nickname text,
                sender_room_nickname_is_explicit integer, is_self_sent integer
            );
            create table recall_events (
                room_username text, matched_message_key text, occurred_at integer
            );
            create table group_members (
                room_username text, member_username text, room_nickname text,
                active integer
            );
        """)
        score = (
            "【作废功能测试】\n第一名:测试玩家\n第二名:x\n第三名:x\n第四名:x\n"
            "第五名:x\n第六名:x\n第七名:x\n第八名:x\n@萌友小鹿机器人"
        )
        quoted = (
            f"wxid_sender:\n<msg><appmsg><title>取消</title><type>57</type>"
            f"<refermsg><svrid>5291259053213214385</svrid><fromusr>{ROOM}</fromusr>"
            f"<createtime>{EVENT_TIME}</createtime><content>{score}</content>"
            "</refermsg></appmsg></msg>"
        )
        connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "local:7600", "0", EVENT_TIME, 1, score, score,
                 "wxid-bot", "萌友小鹿机器人", 1, 1),
                (ROOM, "reply", "987654321", EVENT_TIME + 1, 244813135921,
                 "取消\n引用：萌友小鹿机器人: ...", quoted,
                 "wxid-player", "玩家#1234", 1, 0),
            ],
        )
        connection.execute(
            "insert into group_members values (?, ?, ?, 1)",
            (ROOM, "wxid-player", "玩家#1234"),
        )

        events, _, _ = read_new_events(connection, _new_state(), [ROOM])

        self.assertEqual(
            [(item.kind, item.message_key, item.content) for item in events],
            [("manual_void", "local:7600", "reply")],
        )
        connection.close()

    def test_quoted_void_self_sent_fallback_fails_closed_when_ambiguous(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            create table messages (
                room_username text, message_key text, server_id text,
                created_at integer, local_type integer, content text,
                raw_content text, sender_username text,
                sender_room_nickname text,
                sender_room_nickname_is_explicit integer, is_self_sent integer
            );
            create table recall_events (
                room_username text, matched_message_key text, occurred_at integer
            );
            create table group_members (
                room_username text, member_username text, room_nickname text,
                active integer
            );
        """)
        score = "第一名:甲\n第二名:x\n第三名:x\n第四名:x\n第五名:x\n第六名:x\n第七名:x\n第八名:x\n@萌友小鹿机器人"
        quoted = (
            f"<msg><appmsg><title>作废</title><type>57</type><refermsg>"
            f"<svrid>5291259053213214385</svrid><fromusr>{ROOM}</fromusr>"
            f"<createtime>{EVENT_TIME}</createtime><content>{score}</content>"
            "</refermsg></appmsg></msg>"
        )
        connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "local:1", "0", EVENT_TIME, 1, score, score,
                 "wxid-bot", "萌友小鹿机器人", 1, 1),
                (ROOM, "local:2", "0", EVENT_TIME, 1, score, score,
                 "wxid-bot", "萌友小鹿机器人", 1, 1),
                (ROOM, "reply", "987654321", EVENT_TIME + 1, 244813135921,
                 "作废", quoted, "wxid-player", "玩家#1234", 1, 0),
            ],
        )

        events, _, _ = read_new_events(connection, _new_state(), [ROOM])

        self.assertFalse(any(item.kind == "manual_void" for item in events))
        connection.close()

    def test_realtime_season_switches_at_beijing_midnight(self) -> None:
        before = RealtimeEvent(
            "bot_summary", ROOM, "before-s4",
            int(datetime(2026, 9, 20, 23, 59, 59, tzinfo=TZ).timestamp()),
        )
        after = RealtimeEvent(
            "bot_summary", ROOM, "after-s4",
            int(datetime(2026, 9, 21, 0, 0, 0, tzinfo=TZ).timestamp()),
        )

        before_season = _current_season_for_event(before)
        after_season = _current_season_for_event(after)
        self.assertIsNotNone(before_season)
        self.assertIsNotNone(after_season)
        self.assertEqual(before_season.name, "S3")
        self.assertEqual(after_season.name, "S4")

    def test_car_invite_pool_uses_relay_preparation_copy(self) -> None:
        self.assertEqual(CAR_INVITE_POOL, EXPECTED_CAR_INVITE_POOL)

    def test_query_mentions_accept_both_spacing_forms(self) -> None:
        for command, kind in (("查询", "bot_summary"), ("查询积分", "bot_points"),
                              ("查询场次", "bot_games"), ("查询车夫", "bot_captain")):
            for gap in ("", " ", "\u2005"):
                with self.subTest(command=command, gap=gap):
                    self.assertEqual(parse_bot_command_request(
                        f"@萌友小鹿机器人 {command}{gap}@对手＃4321\u2005"
                    ), (kind, "@对手#4321"))
        self.assertIsNone(parse_bot_command_request("@所有人 查询"))
        self.assertIsNone(parse_bot_command_request("@萌友小鹿机器人 查询对手#4321"))

    def test_exact_commands_accept_wechat_spacing_and_reject_extra_text(self) -> None:
        self.assertEqual(parse_bot_command("\u2005@萌友小鹿机器人\u2005查询"), "bot_summary")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 查询积分"), "bot_points")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 查询场次"), "bot_games")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 查询车夫"), "bot_captain")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 夸我"), "bot_praise")
        self.assertEqual(parse_bot_command("@小鹿萌友机器人 夸我"), "bot_praise")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 帮助"), "bot_help")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 查询成员"), "collector_member_query")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 发个车"), "bot_car_invite")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 发车接龙"), "bot_car_invite")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 记分板"), "bot_car_depart")
        self.assertEqual(
            parse_bot_command("@萌友小鹿机器人 随机发车"),
            "bot_doubles_random_car",
        )
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 随机8"), "bot_random_eight")
        self.assertEqual(
            parse_bot_command_request("@萌友小鹿机器人 发个车 今晚欢乐局"),
            ("bot_car_invite", "今晚欢乐局"),
        )
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 出发咯"), "bot_car_depart")
        self.assertEqual(
            parse_bot_command_request("@萌友小鹿机器人 出发咯 今晚欢乐局"),
            ("bot_car_depart", "今晚欢乐局"),
        )
        self.assertIsNone(parse_bot_command("@萌友小鹿机器人 来一车"))
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 发车"), "bot_car_invite")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 出发"), "bot_car_depart")
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 出发啦"), "bot_car_depart")
        self.assertEqual(
            parse_bot_command_request("@萌友小鹿机器人 查询积分 玩家#1234"),
            ("bot_points", "玩家#1234"),
        )
        self.assertEqual(parse_bot_command("@萌友小鹿机器人 查询 一下"), "bot_summary")
        self.assertIsNone(parse_bot_command("@萌友小鹿机器人 夸我 玩家#1234"))
        self.assertIsNone(parse_bot_command("前缀 @萌友小鹿机器人 查询"))

    def test_hidden_aliases_and_traditional_commands_are_accepted(self) -> None:
        commands = {
            "发车咯": "bot_car_invite",
            "發車咯": "bot_car_invite",
            "发车啦": "bot_car_invite",
            "發車啦": "bot_car_invite",
            "发车了": "bot_car_invite",
            "發車了": "bot_car_invite",
            "发车": "bot_car_invite",
            "發車": "bot_car_invite",
            "发车接龙": "bot_car_invite",
            "發車接龍": "bot_car_invite",
            "记分板": "bot_car_depart",
            "記分板": "bot_car_depart",
            "开一车": "bot_car_invite",
            "開一車": "bot_car_invite",
            "车来": "bot_car_invite",
            "車來": "bot_car_invite",
            "夸夸": "bot_praise",
            "誇誇": "bot_praise",
            "哄我": "bot_praise",
            "骂我": "bot_scold",
            "罵我": "bot_scold",
            "幫助": "bot_help",
            "查詢": "bot_summary",
            "查詢積分": "bot_points",
            "查詢場次": "bot_games",
            "查詢車夫": "bot_captain",
            "查詢成員": "collector_member_query",
            "發個車": "bot_car_invite",
            "出發咯": "bot_car_depart",
            "出發": "bot_car_depart",
            "出發啦": "bot_car_depart",
            "出發了": "bot_car_depart",
            "隨機發車": "bot_doubles_random_car",
            "隨機8": "bot_random_eight",
        }
        for command, kind in commands.items():
            with self.subTest(command=command):
                self.assertEqual(
                    parse_bot_command(f"@萌友小鹿机器人 {command}"), kind,
                )
        self.assertEqual(
            parse_bot_command_request("@萌友小鹿机器人 開一車 午夜场"),
            ("bot_car_invite", "午夜场"),
        )
        self.assertEqual(
            parse_bot_command_request("@萌友小鹿机器人 發車咯 决赛桌"),
            ("bot_car_invite", "决赛桌"),
        )

    def test_raw_command_body_wins_when_rendered_battletag_is_truncated(self) -> None:
        self.assertEqual(
            parse_bot_command_request(
                "@萌友小鹿机器人\u2005查询 TheViolinGuy#51",
                "fangzheng760529:\n@萌友小鹿机器人\u2005查询 TheViolinGuy#51276",
            ),
            ("bot_summary", "TheViolinGuy#51276"),
        )

    def test_conflicting_decoded_commands_fail_closed(self) -> None:
        self.assertIsNone(parse_bot_command_request(
            "@萌友小鹿机器人 查询积分",
            "wxid-player:\n@萌友小鹿机器人 查询场次",
        ))

    def test_score_gate_requires_four_recognizable_players(self) -> None:
        three = "第一名:甲\n第二名:乙\n第三名:丙\n@萌友小鹿机器人"
        four = three.replace("@萌友", "第四名:丁\n@萌友")
        overlay = "甲8乙1\n丙7丁2\n@萌友小鹿机器人"
        self.assertEqual(recognized_score_participant_count("", three), 3)
        self.assertFalse(is_scoring_candidate_text("", three))
        self.assertTrue(is_scoring_candidate_text("", four))
        self.assertTrue(is_scoring_candidate_text("", overlay))
        mostly_unknown = (
            "第一名:甲\n第二名:x\n第三名:×\n第四名:\n第五名:\n"
            "第六名:x\n第七名:\n第八名:\n@萌友小鹿机器人"
        )
        self.assertEqual(recognized_score_participant_count("", mostly_unknown), 1)
        self.assertTrue(is_scoring_candidate_text("", mostly_unknown))
        self.assertFalse(is_scoring_candidate_text(
            "",
            "\n".join([
                "第一名:", "第二名:x", "第三名:×", "第四名:",
                "第五名:", "第六名:x", "第七名:", "第八名:",
                "@萌友小鹿机器人",
            ]),
        ))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 查询积分 玩家#1234"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 查询车夫"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 夸我"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 发个车 今晚欢乐局"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 出发咯"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 随机发车"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 隨機8"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 来一车 今晚欢乐局"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 发车"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 開一車 午夜场"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 誇誇"))
        self.assertFalse(is_scoring_candidate_text("", "@萌友小鹿机器人 罵我"))
        self.assertFalse(is_scoring_candidate_text(
            "",
            "【萌友积分核查】\n第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁\n@萌友小鹿机器人",
        ))

    def test_poll_routes_queries_before_score_detection(self) -> None:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            create table messages (
                room_username text, message_key text, created_at integer,
                local_type integer, content text, raw_content text,
                sender_username text, sender_room_nickname text,
                sender_room_nickname_is_explicit integer, is_self_sent integer
            );
            create table recall_events (
                room_username text, matched_message_key text, occurred_at integer
            );
            create table group_members (
                room_username text, member_username text, room_nickname text,
                global_nickname text default '', remark text default '',
                alias text default '', active integer
            );
            """
        )
        connection.execute(
            "insert into group_members values (?, ?, ?, '', '', '', 1)",
            (ROOM, "wxid-player", "玩家#1234"),
        )
        rows = [
            (ROOM, "summary", EVENT_TIME, 1, "@萌友小鹿机器人 查询", "", "wxid-player", "玩家#1234", 1, 0),
            (ROOM, "target", EVENT_TIME, 1, "@萌友小鹿机器人 查询积分 对手#4321", "", "wxid-player", "玩家#1234", 1, 0),
            (ROOM, "praise", EVENT_TIME, 1, "@小鹿萌友机器人 夸我", "", "wxid-player", "玩家#1234", 1, 0),
            (ROOM, "scold", EVENT_TIME, 1, "@萌友小鹿机器人 罵我", "", "wxid-player", "玩家#1234", 1, 0),
            (ROOM, "invite", EVENT_TIME, 1, "@萌友小鹿机器人 发个车 今晚欢乐局", "", "wxid-player", "玩家#1234", 1, 0),
            (ROOM, "depart", EVENT_TIME, 1, "@萌友小鹿机器人 出发咯", "", "wxid-player", "玩家#1234", 1, 0),
            (ROOM, "members", EVENT_TIME, 1, "@萌友小鹿机器人 查询成员", "", "wxid-player", "玩家#1234", 1, 0),
            (ROOM, "alias-denied", EVENT_TIME, 1, "@萌友小鹿机器人 别名 小号 玩家#1234", "", "wxid-player", "玩家#1234", 1, 0),
            (NOTICE_ROOM, "alias-admin", EVENT_TIME, 1, "@萌友小鹿机器人 别名 小号 玩家#1234", "", "wxid-player", "管理员", 1, 0),
            (ROOM, "self", EVENT_TIME, 1, "@萌友小鹿机器人 帮助", "", "wxid-bot", "萌友小鹿机器人", 1, 1),
            # A bot review notice quotes a real score report.  Its own @
            # mention must never re-enter the scoring pipeline.
            (ROOM, "self-review", EVENT_TIME, 1,
             "【萌友积分核查】\n第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁\n@萌友小鹿机器人",
             "", "wxid-bot", "萌友小鹿机器人", 1, 1),
            (ROOM, "chat", EVENT_TIME, 1, "@萌友小鹿机器人 你在吗", "", "wxid-player", "玩家#1234", 1, 0),
            (ROOM, "partial", EVENT_TIME, 1, "第一名:甲\n第二名:乙\n第三名:丙\n@萌友小鹿机器人", "", "wxid-player", "玩家#1234", 1, 0),
            (ROOM, "car", EVENT_TIME, 1, "第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁\n@萌友小鹿机器人", "", "wxid-player", "玩家#1234", 1, 0),
        ]
        connection.executemany("insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)

        events, message_cursor, _ = read_new_events(
            connection, _new_state(), [ROOM], command_room_username=NOTICE_ROOM,
        )

        self.assertEqual([(event.kind, event.message_key) for event in events], [
            ("bot_summary", "summary"),
            ("bot_points", "target"),
            ("bot_praise", "praise"),
            ("bot_scold", "scold"),
            ("bot_car_invite", "invite"),
            ("bot_car_depart", "depart"),
            ("bot_alias", "alias-admin"),
            ("message", "car"),
        ])
        self.assertEqual(events[1].content, "对手#4321")
        self.assertEqual(events[0].sender_username, "wxid-player")
        self.assertEqual(events[0].sender_mention_name, "玩家#1234")
        self.assertEqual(message_cursor, 14)
        connection.close()

    def test_announcement_only_room_accepts_commands_but_never_scores(self) -> None:
        extra_room = "333333333@chatroom"
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            create table messages (
                room_username text, message_key text, created_at integer,
                local_type integer, content text, raw_content text,
                sender_username text, sender_room_nickname text,
                sender_room_nickname_is_explicit integer, is_self_sent integer
            );
            create table recall_events (
                room_username text, matched_message_key text, occurred_at integer
            );
            """
        )
        score = "第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁\n@萌友小鹿机器人"
        connection.executemany(
            "insert into messages values (?, ?, ?, 1, ?, ?, 'wxid-player', '玩家', 1, 0)",
            [
                (extra_room, "query", EVENT_TIME, "@萌友小鹿机器人 查询", ""),
                (extra_room, "score", EVENT_TIME + 1, score, score),
            ],
        )

        events, message_cursor, _ = read_new_events(
            connection,
            _new_state(),
            [ROOM],
            bot_room_usernames=[extra_room],
        )

        self.assertEqual([(event.kind, event.message_key) for event in events], [
            ("bot_summary", "query"),
            ("bot_help", "score"),
        ])
        self.assertEqual(message_cursor, 2)
        connection.close()


class AliasCommandTests(unittest.TestCase):
    def test_register_query_list_delete_and_uniqueness(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "aliases.csv"
            write_aliases(path, AliasTable((
                AliasRow("旧名", "群昵称#1234", "玩家#1234"),
            )))
            def command(kind: str, content: str) -> str:
                return alias_command_response(
                    RealtimeEvent(kind, NOTICE_ROOM, "command", EVENT_TIME, content),
                    aliases_path=path,
                )

            self.assertIn("玩家#1234", command("bot_alias", "旧名"))
            self.assertIn("玩家#1234", command("bot_alias", "群昵称#1234"))
            self.assertIn("已登记", command("bot_alias", "新名 玩家#1234"))
            self.assertIn("已对应", command("bot_alias", "新名 玩家#1234"))
            self.assertIn("登记被拒绝", command("bot_alias", "新名 他人#5678"))
            self.assertEqual(len(load_aliases(path).rows), 2)
            listing = command("bot_alias_list", "")
            self.assertIn("第 1/1 页", listing)
            self.assertIn("模板中ID｜群昵称ID｜战网ID", listing)
            self.assertIn("旧名｜群昵称#1234｜玩家#1234", listing)
            self.assertIn("已删除", command("bot_alias_delete", "群昵称#1234"))
            rows = load_aliases(path).rows
            self.assertTrue(any(row.template_id == "旧名" for row in rows))
            self.assertFalse(any(row.room_nickname_id == "群昵称#1234" for row in rows))
            self.assertIn("已删除", command("bot_alias_delete", "新名"))
            self.assertIn("没有找到", command("bot_alias", "新名"))

    def test_alias_listing_has_twenty_per_page(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "aliases.csv"
            write_aliases(path, AliasTable(tuple(
                AliasRow(f"别名{index:02d}", f"群昵称{index:02d}", f"玩家{index}#1234")
                for index in range(21)
            )))
            event = RealtimeEvent("bot_alias_list", NOTICE_ROOM, "list", EVENT_TIME, "2")
            answer = alias_command_response(event, aliases_path=path)
            self.assertIn("第 2/2 页", answer)
            self.assertIn("别名20｜群昵称20｜玩家20#1234", answer)
            self.assertEqual(len(answer.splitlines()), 3)

    def test_exact_invalidation_is_persistent_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalidations.csv"
            self.assertTrue(record_score_invalidation(ROOM, "123456789", "reply", path=path))
            self.assertFalse(record_score_invalidation(ROOM, "123456789", "reply2", path=path))
            self.assertEqual(path.read_text(encoding="utf-8-sig").count("msg-123456789"), 1)


class BotResponseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            create table group_members (
                room_username text, member_username text, room_nickname text,
                global_nickname text, remark text, alias text, active integer
            );
            create table messages (
                room_username text, message_key text, created_at integer,
                local_type integer, content text, raw_content text,
                sender_username text, is_self_sent integer, is_valid integer
            );
            """
        )
        self.connection.execute(
            "insert into group_members values (?, ?, ?, '', '', '', 1)",
            (ROOM, "wxid-player", "玩家#1234"),
        )
        self.connection.commit()
        self.aliases = Path(tempfile.gettempdir()) / "definitely-missing-wechat-aliases.csv"

    def tearDown(self) -> None:
        self.connection.close()

    def event(self, kind: str, *, room: str = ROOM, key: str = "query") -> RealtimeEvent:
        return RealtimeEvent(
            kind, room, key, EVENT_TIME,
            sender_mention_name="玩家#1234",
            sender_username="wxid-player",
            sender_room_nickname="玩家#1234",
        )

    def state(self, player: dict[str, int], others: int = 0) -> dict:
        state = _new_state()
        board = {"玩家#1234": player}
        for index in range(others):
            board[f"其他{index}#1{index:03d}"] = leaderboard_row(100 - index, 20)
        state["leaderboard_snapshots"] = {"S3": board}
        state["last_published_at"] = EVENT_TIME - 60
        return state

    def build(
        self,
        event: RealtimeEvent,
        state: dict,
        *,
        captain_snapshot: tuple[dict[str, int], int] | None = None,
    ) -> str:
        with mock.patch(
            "wechat_group_stats.realtime.online_points.load_seasons",
            return_value=(season(),),
        ), mock.patch(
            "wechat_group_stats.realtime._load_captain_leaderboard",
            return_value=captain_snapshot,
        ):
            return build_bot_response(
                event,
                state,
                self.connection,
                command_room_username=NOTICE_ROOM,
                aliases_path=self.aliases,
            )

    def test_summary_returns_all_metrics_and_adjustment(self) -> None:
        state = self.state({
            "points": 120,
            "games": 25,
            "average_points": 75,
            "average_games": 15,
        })
        state["leaderboard_snapshots"]["S3"]["领先者#9999"] = leaderboard_row(130, 30)

        response = self.build(self.event("bot_summary"), state)

        self.assertIn("S3｜玩家#1234", response)
        self.assertIn("积分：120 分", response)
        self.assertIn("积分排名：第 2 名", response)
        self.assertIn("场次：25 场", response)
        self.assertNotIn("实际登记", response)
        self.assertNotIn("奖惩", response)
        self.assertIn("场次排名：第 2 名", response)
        self.assertIn("场均分：5.00", response)
        self.assertNotIn("开车次数：", response)
        self.assertIn("数据截至：09-10 11:59", response)

    def test_points_and_games_queries_use_requested_metric(self) -> None:
        state = self.state({
            "points": 50, "games": 15, "average_points": 20, "average_games": 5,
        }, others=20)
        points_response = self.build(self.event("bot_points", key="points"), state)
        games_response = self.build(self.event("bot_games", key="games"), state)
        self.assertIn("已有积分：50 分", points_response)
        self.assertNotIn("积分排名：", points_response)
        self.assertIn("本赛季场次：15 场", games_response)
        self.assertNotIn("登记", games_response)
        self.assertNotIn("奖惩", games_response)
        self.assertIn("数据截至", games_response)

    def test_summary_adds_three_performance_lines_after_average(self) -> None:
        player = leaderboard_row(120, 22)
        player["average_points"] = 60
        player["average_games"] = 12
        player["performance"] = asdict(online_points.SeasonPerformance(
            games=12, ranked_games=12, wins=8, championships=3,
            longest_win_streak=7, longest_championship_streak=3,
            longest_eighth_streak=3,
        ))

        response = self.build(self.event("bot_summary"), self.state(player))

        self.assertIn("场次：22 场", response)
        self.assertIn(
            "场均分：5.00\n胜率：66.7%\n夺冠率：25.0%\n成就：7连胜 · 3连冠 · 3连八",
            response,
        )
        self.assertNotIn("夺冠：", response)
        self.assertEqual(response.count("成就："), 1)

    def test_summary_achievement_thresholds_and_partial_achievement_line(self) -> None:
        cases = (
            ((6, 2, 2), None),
            ((7, 2, 2), "成就：7连胜"),
            ((6, 3, 2), "成就：3连冠"),
            ((6, 2, 3), "成就：3连八"),
            ((9, 4, 2), "成就：9连胜 · 4连冠"),
        )
        for streaks, expected in cases:
            with self.subTest(streaks=streaks):
                player = leaderboard_row(80, 20)
                player["performance"] = asdict(online_points.SeasonPerformance(
                    games=20, ranked_games=20, wins=12, championships=4,
                    longest_win_streak=streaks[0],
                    longest_championship_streak=streaks[1],
                    longest_eighth_streak=streaks[2],
                ))
                response = self.build(self.event("bot_summary"), self.state(player))
                achievements = [
                    line for line in response.splitlines() if line.startswith("成就：")
                ]
                self.assertEqual(achievements, [] if expected is None else [expected])
                self.assertIn("胜率：60.0%\n夺冠率：20.0%", response)

    def test_summary_real_zero_rates_are_not_unknown(self) -> None:
        player = leaderboard_row(5, 5)
        player["performance"] = asdict(online_points.SeasonPerformance(
            games=5, ranked_games=5,
        ))

        response = self.build(self.event("bot_summary"), self.state(player))

        self.assertIn("胜率：0.0%\n夺冠率：0.0%", response)
        self.assertNotIn("暂无数据", response)
        self.assertNotIn("成就：", response)

    def test_summary_empty_and_incomplete_placements_omit_rate_lines(self) -> None:
        for performance in (
            online_points.SeasonPerformance(),
            online_points.SeasonPerformance(
                games=12, ranked_games=9, wins=8, championships=3, complete=False,
            ),
        ):
            with self.subTest(performance=performance):
                player = leaderboard_row(60, 12)
                player["performance"] = asdict(performance)
                response = self.build(self.event("bot_summary"), self.state(player))
                self.assertIn("积分：60 分", response)
                self.assertNotIn("胜率：", response)
                self.assertNotIn("夺冠率：", response)
                self.assertNotIn("暂无数据", response)
                self.assertNotIn("成就：", response)

    def test_summary_incomplete_rates_keep_verified_achievements(self) -> None:
        player = leaderboard_row(60, 12)
        # Fixed historical games can lack personal score/average counters.
        player["average_games"] = 9
        player["performance"] = asdict(online_points.SeasonPerformance(
            games=12, ranked_games=9, wins=8, championships=3,
            longest_win_streak=7, longest_championship_streak=3, complete=False,
        ))

        response = self.build(self.event("bot_summary"), self.state(player))

        self.assertIn("成就：7连胜 · 3连冠", response)
        self.assertNotIn("胜率：", response)
        self.assertNotIn("夺冠率：", response)
        self.assertNotIn("暂无数据", response)

    def test_summary_legacy_snapshot_does_not_guess_placement_rates(self) -> None:
        response = self.build(
            self.event("bot_summary"), self.state(leaderboard_row(80, 20)),
        )

        self.assertIn("积分：80 分", response)
        self.assertNotIn("胜率：", response)
        self.assertNotIn("夺冠率：", response)
        self.assertNotIn("暂无数据", response)
        self.assertNotIn("成就：", response)

    def test_summary_malformed_performance_keeps_existing_score_query(self) -> None:
        valid = asdict(online_points.SeasonPerformance(
            games=12, ranked_games=12, wins=8, championships=3,
        ))
        cases = (
            None,
            "broken",
            [],
            {},
            {**valid, "games": "12"},
            {**valid, "games": -1},
            {**valid, "wins": True},
            {**valid, "wins": 8.0},
            {**valid, "wins": 13},
            {**valid, "championships": -1},
            {**valid, "championships": 9},
            {**valid, "ranked_games": 11},
            {**valid, "longest_win_streak": 13},
            {**valid, "games": 13, "ranked_games": 13},
            {**valid, "complete": "false"},
        )
        for performance in cases:
            with self.subTest(performance=performance):
                player = leaderboard_row(60, 12)
                player["performance"] = performance
                state = self.state(player)
                response = self.build(self.event("bot_summary"), state)
                self.assertIn("积分：60 分", response)
                self.assertIn("场次：12 场", response)
                self.assertNotIn("胜率：", response)
                self.assertNotIn("夺冠率：", response)
                self.assertNotIn("暂无数据", response)
                self.assertNotIn("成就：", response)
                points_response = self.build(self.event("bot_points"), state)
                self.assertIn("已有积分：60 分", points_response)

    def test_doubles_summary_uses_own_performance_snapshot(self) -> None:
        single = leaderboard_row(120, 12)
        single["performance"] = asdict(online_points.SeasonPerformance(
            games=12, ranked_games=12, wins=9, championships=3,
            longest_win_streak=7,
        ))
        doubles = leaderboard_row(42, 7)
        doubles["average_games"] = 4
        doubles["performance"] = asdict(online_points.SeasonPerformance(
            games=4, ranked_games=4, wins=2, championships=1,
        ))
        state = self.state(single)
        state["leaderboard_snapshots"]["doubles:S3"] = {"玩家#1234": doubles}

        with mock.patch.object(realtime, "_room_mode", return_value="doubles"):
            response = self.build(self.event("bot_summary"), state)

        self.assertIn("积分：42 分", response)
        self.assertIn("场次：7 场", response)
        self.assertIn("胜率：50.0%\n夺冠率：25.0%", response)
        self.assertNotIn("胜率：75.0%", response)
        self.assertNotIn("成就：", response)

    def test_doubles_legacy_snapshot_does_not_borrow_single_rates(self) -> None:
        single = leaderboard_row(120, 12)
        single["performance"] = asdict(online_points.SeasonPerformance(
            games=12, ranked_games=12, wins=9, championships=3,
            longest_win_streak=7,
        ))
        state = self.state(single)
        state["leaderboard_snapshots"]["doubles:S3"] = {
            "玩家#1234": leaderboard_row(42, 7),
        }

        with mock.patch.object(realtime, "_room_mode", return_value="doubles"):
            response = self.build(self.event("bot_summary"), state)

        self.assertIn("积分：42 分", response)
        self.assertNotIn("胜率：", response)
        self.assertNotIn("夺冠率：", response)
        self.assertNotIn("成就：", response)
        self.assertNotIn("暂无数据", response)

    def test_explicit_summary_uses_target_performance(self) -> None:
        target = leaderboard_row(120, 12)
        target["performance"] = asdict(online_points.SeasonPerformance(
            games=12, ranked_games=12, wins=9, championships=3,
            longest_win_streak=7,
        ))
        state = self.state(leaderboard_row(5, 5))
        state["leaderboard_snapshots"]["S3"]["PinkYuDeer#5929"] = target
        event = self.event("bot_summary")
        event = RealtimeEvent(**{**event.__dict__, "content": "PinkYuDeer#5929"})

        response = self.build(event, state)

        self.assertIn("S3｜PinkYuDeer#5929", response)
        self.assertIn("积分：120 分", response)
        self.assertIn("胜率：75.0%\n夺冠率：25.0%\n成就：7连胜", response)

    def test_simple_queries_and_praise_omit_performance_lines(self) -> None:
        player = leaderboard_row(120, 12)
        player["performance"] = asdict(online_points.SeasonPerformance(
            games=12, ranked_games=12, wins=9, championships=3,
            longest_win_streak=7, longest_championship_streak=3,
            longest_eighth_streak=3,
        ))
        state = self.state(player)
        for kind in ("bot_points", "bot_games", "bot_captain", "bot_praise"):
            with self.subTest(kind=kind):
                response = self.build(
                    self.event(kind), state,
                    captain_snapshot=({"玩家#1234": 3}, EVENT_TIME),
                )
                self.assertNotIn("胜率：", response)
                self.assertNotIn("夺冠率：", response)
                self.assertNotIn("成就：", response)

    def test_explicit_battletag_queries_that_player(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        state["leaderboard_snapshots"]["S3"]["对手#4321"] = leaderboard_row(88, 12)
        event = self.event("bot_points", key="explicit")
        event = RealtimeEvent(**{**event.__dict__, "content": "对手#4321"})
        response = self.build(event, state)
        self.assertIn("S3｜对手#4321", response)
        self.assertIn("已有积分：88 分", response)

    def test_mention_battletag_and_bound_nickname_query_target(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        state["leaderboard_snapshots"]["S3"]["对手#4321"] = leaderboard_row(88, 12)
        self.connection.execute("insert into group_members values (?, ?, ?, '', '', '', 1)",
                                (ROOM, "wxid-target", "小鼠"))
        self.connection.execute("insert into group_members values (?, ?, ?, '', '', '', 1)",
                                (NOTICE_ROOM, "wxid-target", "对手#4321"))
        for argument in ("@对手＃4321", "@小鼠"):
            event = self.event("bot_points")
            event = RealtimeEvent(**{**event.__dict__, "content": argument})
            self.assertIn("已有积分：88 分", self.build(event, state))
        self.connection.execute("insert into group_members values (?, ?, ?, '', '', '', 1)",
                                (ROOM, "wxid-duplicate", "小鼠"))
        self.assertIn("未能唯一确定", self.build(event, state))
        event = RealtimeEvent(**{**event.__dict__, "content": "@所有人"})
        self.assertIn("用法：", self.build(event, state))

    def test_doubles_room_queries_namespaced_leaderboard(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        state["leaderboard_snapshots"]["doubles:S3"] = {
            "玩家#1234": leaderboard_row(42, 7),
        }
        event = self.event("bot_summary", key="doubles-query")

        with mock.patch.object(realtime, "_room_mode", return_value="doubles"):
            response = self.build(event, state)

        self.assertIn("积分：42 分", response)
        self.assertIn("场次：7 场", response)

    def test_doubles_praise_for_unscored_player_uses_low_games_pool(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        state["leaderboard_snapshots"]["doubles:S3"] = {
            "其他玩家#4321": leaderboard_row(42, 7),
        }

        with mock.patch.object(realtime, "_room_mode", return_value="doubles"):
            response = self.build(self.event("bot_praise", key="doubles-unscored"), state)

        self.assertIn(response, PRAISE_LOW_GAMES_POOL)
        self.assertNotIn("没有找到", response)

    def test_doubles_praise_uses_doubles_scores_and_shared_captain_board(self) -> None:
        # The ordinary board deliberately makes this player a triple-easter-egg
        # candidate.  A doubles command must ignore it, use the modest doubles
        # scores below, and still use the universal captain board.
        state = self.state({
            "points": 500, "games": 20, "average_points": 140, "average_games": 20,
        }, others=19)
        state["leaderboard_snapshots"]["doubles:S3"] = {
            "玩家#1234": leaderboard_row(10, 20, average_points=20),
            **{
                f"双打对手{index}#7{index:03d}": leaderboard_row(100, 20, average_points=200)
                for index in range(19)
            },
        }
        captain_board = {"玩家#1234": 10}
        captain_board.update({f"队长{index}#8{index:03d}": 9 for index in range(19)})

        with mock.patch.object(realtime, "_room_mode", return_value="doubles"):
            response = self.build(
                self.event("bot_praise", key="doubles-shared-captain"),
                state,
                captain_snapshot=(captain_board, EVENT_TIME),
            )

        self.assertIn(response, PRAISE_HIGH_CAPTAIN_POOL)

    def test_car_invite_returns_standalone_relay_template_with_captain(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        event = self.event("bot_car_invite", key="invite")
        event = RealtimeEvent(**{**event.__dict__, "content": "今晚欢乐局"})

        response = self.build(event, state)

        self.assertTrue(any(response.startswith(text) for text in CAR_INVITE_POOL))
        template = response.split("\n\n", 1)[1]
        self.assertEqual(
            template,
            "#接龙\n八排内战  今晚欢乐局\n队长 玩家#1234\n\n1.玩家#1234",
        )

    def test_default_scoreboard_headers_are_daily_room_scoped_and_retry_stable(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        first = self.event("bot_car_depart", key="board-1")
        second = self.event("bot_car_depart", key="board-2")
        def title(event, saved=state):
            return realtime._build_car_command_messages(
                event, saved, self.connection, aliases_path=self.aliases,
            )[1].splitlines()[0]
        self.assertEqual(title(first), "八排内战 09-10_12:00_车01")
        self.assertEqual(title(second), "八排内战 09-10_12:00_车02")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"state.json"
            realtime.write_json(path, state)
            self.assertEqual(title(first, realtime.load_state(path)), "八排内战 09-10_12:00_车01")
        other = RealtimeEvent(**{**first.__dict__, "room_username": NOTICE_ROOM})
        self.assertEqual(realtime._scoreboard_header(other, state, ""), "八排内战 09-10_12:00_车01")
        tomorrow = RealtimeEvent(**{**first.__dict__, "created_at": EVENT_TIME+86400})
        self.assertEqual(title(tomorrow), "八排内战 09-11_12:00_车01")
        with mock.patch.object(realtime, "_room_mode", return_value="doubles"):
            self.assertEqual(title(self.event("bot_car_depart", key="double-board")),
                             "八排内战 09-10_12:00_车03")

    def test_doubles_random_car_uses_complete_relay_and_builds_paired_template(self) -> None:
        roster = ["玩家#1234", *(f"玩家{index}#20{index:02d}" for index in range(2, 9))]
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, '', '', '', 1)",
            [(ROOM, f"wxid-{index}", name) for index, name in enumerate(roster[1:], start=2)],
        )
        relay = "\n".join([
            "#接龙", "八排双打", "队长 玩家#1234", "",
            *(f"{index}.{name}" for index, name in enumerate(roster, start=1)),
        ])
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "double-relay", EVENT_TIME - 20, 1, relay, relay, "wxid-8", 0, 1),
                (ROOM, "double-random", EVENT_TIME, 1,
                 "@萌友小鹿机器人 随机发车", "", "wxid-player", 0, 1),
            ],
        )
        event = self.event("bot_doubles_random_car", key="double-random")

        with mock.patch.object(realtime, "_room_mode", return_value="doubles"):
            response = self.build(event, self.state(leaderboard_row(10, 2)))

        pairing, template = response.split("\n\n", 1)
        self.assertEqual(pairing.splitlines()[0], "双打随机分组：")
        self.assertEqual(len(pairing.splitlines()), 5)
        self.assertEqual(template.splitlines(), [
            "八排内战 09-10_12:00_车01",
            "队长：玩家#1234",
            "第一名:", "第一名:", "第二名:", "第二名:",
            "第三名:", "第三名:", "第四名:", "第四名:",
            "所有人填好后在此处@我→",
        ])
        self.assertTrue(all(name in pairing for name in roster))

    def test_doubles_depart_uses_paired_template_even_on_sunday(self) -> None:
        sunday = int(datetime(2026, 9, 13, 20, 0, tzinfo=TZ).timestamp())
        event = RealtimeEvent(
            "bot_car_depart", ROOM, "doubles-sunday-depart", sunday,
            content="周日双打", sender_mention_name="玩家#1234",
            sender_username="wxid-player", sender_room_nickname="玩家#1234",
        )

        with mock.patch.object(realtime, "_room_mode", return_value="doubles"):
            response = self.build(event, self.state(leaderboard_row(10, 2)))

        self.assertTrue(any(response.startswith(text) for text in CAR_DEPART_POOL))
        template = response.split("\n\n", 1)[1]
        self.assertEqual(template.splitlines(), [
            "八排内战  周日双打",
            "队长：玩家#1234",
            "第一名:", "第一名:", "第二名:", "第二名:",
            "第三名:", "第三名:", "第四名:", "第四名:",
            "所有人填好后在此处@我→",
        ])
        self.assertNotIn("积分叠加日模板", template)

    def test_random_eight_is_deterministic_four_pair_message(self) -> None:
        event = self.event("bot_random_eight", key="random-eight")

        first = self.build(event, self.state(leaderboard_row(10, 2)))
        second = self.build(event, self.state(leaderboard_row(10, 2)))

        self.assertEqual(first, second)
        self.assertEqual(first.splitlines()[0], "双打随机分组：")
        self.assertEqual(len(first.splitlines()), 5)
        self.assertTrue(all(str(value) in first for value in range(1, 9)))

    def test_car_depart_recovers_same_captains_latest_invite_note(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "other-invite", EVENT_TIME - 30, 1,
                 "@萌友小鹿机器人 发个车 别人的车", "", "other-wxid", 0, 1),
                (ROOM, "own-invite", EVENT_TIME - 20, 1,
                 "@萌友小鹿机器人 发个车 今晚欢乐局", "", "wxid-player", 0, 1),
                (ROOM, "depart", EVENT_TIME, 1,
                 "@萌友小鹿机器人 出发咯", "", "wxid-player", 0, 1),
            ],
        )
        event = self.event("bot_car_depart", key="depart")

        response = self.build(event, state)

        self.assertTrue(any(response.startswith(text) for text in CAR_DEPART_POOL))
        template = response.split("\n\n", 1)[1]
        self.assertEqual(template.splitlines()[:2], [
            "八排内战  今晚欢乐局",
            "队长 玩家#1234",
        ])
        self.assertEqual(
            template.splitlines()[2:],
            [*(f"第{rank}名:" for rank in "一二三四五六七八"), "所有人填好后在此处@我→"],
        )

    def test_car_depart_direct_note_overrides_latest_invite_note(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "own-invite", EVENT_TIME - 20, 1,
                 "@萌友小鹿机器人 发个车 旧附言", "", "wxid-player", 0, 1),
                (ROOM, "depart-note", EVENT_TIME, 1,
                 "@萌友小鹿机器人 出发咯 决赛桌", "", "wxid-player", 0, 1),
            ],
        )
        event = self.event("bot_car_depart", key="depart-note")
        event = RealtimeEvent(**{**event.__dict__, "content": "决赛桌"})

        response = self.build(event, state)

        template = response.split("\n\n", 1)[1]
        self.assertEqual(template.splitlines()[:2], [
            "八排内战  决赛桌",
            "队长 玩家#1234",
        ])

    def test_sunday_depart_uses_own_latest_complete_relay_as_overlay_pairs(self) -> None:
        sunday = int(datetime(2026, 9, 13, 20, 0, tzinfo=TZ).timestamp())
        roster = ["玩家#1234", *(f"玩家{index}#20{index:02d}" for index in range(2, 9))]
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, '', '', '', 1)",
            [(ROOM, f"wxid-{index}", name) for index, name in enumerate(roster[1:], start=2)],
        )

        own_relay = "\n".join([
            "#接龙", "八排内战  周日欢乐局", "队长 玩家#1234", "",
            *(f"{index}.{name}" for index, name in enumerate(roster, start=1)),
        ])
        other_relay = "\n".join([
            "#接龙", "八排内战  别人的车", "队长 别人#9999", "",
            *(f"{index}.别人{index}#{3000 + index}" for index in range(1, 9)),
        ])
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "sunday-own-relay", sunday - 30, 1, own_relay, own_relay,
                 "wxid-bot", 1, 1),
                # A more recent simultaneous car must not steal this captain's roster.
                (ROOM, "sunday-other-relay", sunday - 20, 1, other_relay, other_relay,
                 "wxid-bot", 1, 1),
                (ROOM, "sunday-depart", sunday, 1, "@萌友小鹿机器人 出发咯", "",
                 "wxid-player", 0, 1),
            ],
        )
        event = RealtimeEvent(
            "bot_car_depart", ROOM, "sunday-depart", sunday,
            sender_mention_name="玩家#1234",
            sender_username="wxid-player",
            sender_room_nickname="玩家#1234",
        )

        state = self.state(leaderboard_row(10, 2))
        response = self.build(event, state)

        self.assertTrue(any(response.startswith(text) for text in CAR_DEPART_POOL))
        template = response.split("\n\n", 1)[1]
        self.assertEqual(template.splitlines()[:2], [
            "八排内战 09-13_20:00_车01", "积分叠加日模板 队长 玩家#1234",
        ])
        self.assertEqual(template.splitlines()[2], "在冒号后填写*名次*！随机分组结果：")
        self.assertEqual(template.splitlines()[-1], "所有人填好后在此处@我→")
        shuffled = list(roster)
        random.Random(f"{event.room_username}\0{event.message_key}\0{event.kind}").shuffle(shuffled)
        expected_groups = "\n\n".join(
            f"{shuffled[index]}:\n{shuffled[index + 1]}:" for index in range(0, 8, 2)
        )
        self.assertEqual(template, "\n".join([
            *template.splitlines()[:3], "", expected_groups, "", "所有人填好后在此处@我→",
        ]))
        self.assertNotEqual(shuffled, roster)
        repeated_template = self.build(event, state).split("\n\n", 1)[1]
        self.assertEqual(repeated_template, template)

        ranks = (5, 8, 6, 3, 2, 1, 4, 7)
        filled = "\n".join([
            *template.splitlines()[:3], "",
            "\n\n".join(
                f"{shuffled[index]}:{ranks[index]}\n{shuffled[index + 1]}: {ranks[index + 1]}"
                for index in range(0, 8, 2)
            ),
            "",
            template.splitlines()[-1] + "@萌友小鹿机器人 ",
        ])
        parsed = parse_score_message(
            {
                "message_key": "filled-sunday", "sender_username": "wxid-player",
                "sender_room_nickname": "玩家#1234", "created_at": sunday,
                "content": filled, "raw_content": filled,
            },
            MemberIndex.from_database(self.connection, ROOM),
        )
        self.assertEqual(parsed.template_type, "weekend_overlay")
        self.assertEqual(len(parsed.entries), 8)
        self.assertEqual([entry.input_id for entry in parsed.entries], shuffled)
        self.assertEqual([entry.rank for entry in parsed.entries], list(ranks))
        self.assertEqual([entry.pair_index for entry in parsed.entries], [1, 1, 2, 2, 3, 3, 4, 4])
        self.assertEqual([entry.points for entry in parsed.entries], [5, 5, 9, 9, 15, 15, 7, 7])

    def test_sunday_depart_direct_note_is_kept_and_remains_parseable(self) -> None:
        sunday = int(datetime(2026, 9, 13, 20, 0, tzinfo=TZ).timestamp())
        roster = ["玩家#1234", *(f"玩家{index}#20{index:02d}" for index in range(2, 9))]
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, '', '', '', 1)",
            [(ROOM, f"wxid-{index}", name) for index, name in enumerate(roster[1:], start=2)],
        )
        relay = "\n".join([
            "#接龙", "八排内战", "队长 玩家#1234", "",
            *(f"{index}.{name}" for index, name in enumerate(roster, start=1)),
        ])
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "sunday-note-relay", sunday - 20, 1, relay, relay, "wxid-8", 0, 1),
                (ROOM, "sunday-note-depart", sunday, 1,
                 "@萌友小鹿机器人 出发咯 周日欢乐局", "", "wxid-player", 0, 1),
            ],
        )
        event = RealtimeEvent(
            "bot_car_depart", ROOM, "sunday-note-depart", sunday,
            content="周日欢乐局", sender_username="wxid-player",
            sender_room_nickname="玩家#1234",
        )

        response = self.build(event, self.state(leaderboard_row(10, 2)))

        template = response.split("\n\n", 1)[1]
        self.assertEqual(
            template.splitlines()[1],
            "积分叠加日模板 周日欢乐局 队长 玩家#1234",
        )
        filled = "\n".join([
            *template.splitlines()[:3], "",
            "\n\n".join(
                f"{roster[index]}:{index + 1}\n{roster[index + 1]}:{index + 2}"
                for index in range(0, 8, 2)
            ),
            "", "所有人填好后在此处@我→@萌友小鹿机器人",
        ])
        parsed = parse_score_message(
            {
                "message_key": "filled-sunday-note", "sender_username": "wxid-player",
                "sender_room_nickname": "玩家#1234", "created_at": sunday,
                "content": filled, "raw_content": filled,
            },
            MemberIndex.from_database(self.connection, ROOM),
        )
        self.assertEqual(parsed.template_type, "weekend_overlay")
        self.assertEqual([entry.rank for entry in parsed.entries], list(range(1, 9)))
        self.assertEqual([entry.points for entry in parsed.entries], [15, 15, 11, 11, 7, 7, 3, 3])

    def test_sunday_depart_refuses_incomplete_relay(self) -> None:
        sunday = int(datetime(2026, 9, 13, 20, 0, tzinfo=TZ).timestamp())
        relay = "\n".join([
            "#接龙", "八排内战", "队长 玩家#1234", "",
            *(f"{index}.玩家{index}#20{index:02d}" for index in range(1, 8)),
        ])
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "sunday-seven", sunday - 20, 1, relay, relay, "wxid-bot", 1, 1),
                (ROOM, "sunday-seven-depart", sunday, 1, "@萌友小鹿机器人 出发咯", "",
                 "wxid-player", 0, 1),
            ],
        )
        event = RealtimeEvent(
            "bot_car_depart", ROOM, "sunday-seven-depart", sunday,
            sender_username="wxid-player", sender_room_nickname="玩家#1234",
        )

        response = self.build(event, self.state(leaderboard_row(10, 2)))

        self.assertIn("接满 8 人", response)
        self.assertFalse(any(response.startswith(text) for text in CAR_DEPART_POOL))

    def test_sunday_depart_uses_seat_one_without_a_captain_line(self) -> None:
        sunday = int(datetime(2026, 9, 13, 20, 0, tzinfo=TZ).timestamp())
        roster = ["玩家#1234", *(f"玩家{index}#20{index:02d}" for index in range(2, 9))]
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, '', '', '', 1)",
            [(ROOM, f"wxid-{index}", name) for index, name in enumerate(roster[1:], start=2)],
        )
        # Native relay snapshots are normally emitted by the most recently
        # joined player.  Some are stored as a non-text card and have no
        # explicit 队长 line; seat one is the captain in that format.
        relay = "展开\n" + "\n".join([
            "#接龙", "八排内战  周日欢乐局", "",
            *(f"{index}.{name}" for index, name in enumerate(roster, start=1)),
        ])
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "sunday-native-relay", sunday - 20, 244813135921, relay, relay,
                 "wxid-8", 0, 1),
                (ROOM, "sunday-native-depart", sunday, 1, "@萌友小鹿机器人 出发咯", "",
                 "wxid-player", 0, 1),
            ],
        )
        event = RealtimeEvent(
            "bot_car_depart", ROOM, "sunday-native-depart", sunday,
            sender_username="wxid-player", sender_room_nickname="玩家#1234",
        )

        response = self.build(event, self.state(leaderboard_row(10, 2)))

        template = response.split("\n\n", 1)[1]
        self.assertEqual(template.splitlines()[:2], [
            "八排内战 09-13_20:00_车01", "积分叠加日模板 队长 玩家#1234",
        ])
        self.assertEqual(template.splitlines()[2], "在冒号后填写*名次*！随机分组结果：")
        self.assertEqual(template.splitlines()[-1], "所有人填好后在此处@我→")
        shuffled = list(roster)
        random.Random(f"{event.room_username}\0{event.message_key}\0{event.kind}").shuffle(shuffled)
        self.assertEqual(template.split("\n\n")[1:-1], [
            f"{shuffled[index]}:\n{shuffled[index + 1]}:" for index in range(0, 8, 2)
        ])

    def test_sunday_relay_preserves_distinct_battletags_with_the_same_name(self) -> None:
        roster = ["甲#1001", "甲#2002", *(f"玩家{index}#20{index:02d}" for index in range(3, 9))]
        relay = "#接龙\n" + "\n".join(
            f"{index}.{name}" for index, name in enumerate(roster, start=1)
        )

        self.assertEqual(realtime._full_relay_entries(relay), tuple(roster))

    def test_sunday_relay_does_not_upgrade_a_weak_name_to_a_battletag(self) -> None:
        self.connection.execute(
            "insert into group_members values (?, ?, ?, '', '', '', 1)",
            (ROOM, "wxid-apple", "苹果手机#2002"),
        )
        index = MemberIndex.from_database(self.connection, ROOM)

        self.assertEqual(realtime._weekend_template_label("苹果", index), "苹果")

    def test_sunday_depart_refuses_ambiguous_bare_captain_instead_of_using_an_old_car(self) -> None:
        sunday = int(datetime(2026, 9, 13, 20, 0, tzinfo=TZ).timestamp())
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, '', '', '', 1)",
            [
                (ROOM, "wxid-a", "甲#1001"),
                (ROOM, "wxid-b", "甲#2002"),
                *[(ROOM, f"wxid-{index}", f"玩家{index}#20{index:02d}") for index in range(2, 9)],
            ],
        )
        older = "#接龙\n队长 甲#1001\n" + "\n".join([
            "1.甲#1001", *(f"{index}.玩家{index}#20{index:02d}" for index in range(2, 9)),
        ])
        ambiguous = "#接龙\n" + "\n".join([
            "1.甲", *(f"{index}.玩家{index}#20{index:02d}" for index in range(2, 9)),
        ])
        self.connection.executemany(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ROOM, "sunday-old-own", sunday - 40, 1, older, older, "wxid-8", 0, 1),
                (ROOM, "sunday-ambiguous-new", sunday - 20, 1, ambiguous, ambiguous,
                 "wxid-8", 0, 1),
                (ROOM, "sunday-ambiguous-depart", sunday, 1, "@萌友小鹿机器人 出发咯", "",
                 "wxid-a", 0, 1),
            ],
        )
        event = RealtimeEvent(
            "bot_car_depart", ROOM, "sunday-ambiguous-depart", sunday,
            sender_username="wxid-a", sender_room_nickname="甲#1001",
        )

        response = self.build(event, self.state(leaderboard_row(10, 2)))

        self.assertIn("接满 8 人", response)
        self.assertFalse(any(response.startswith(text) for text in CAR_DEPART_POOL))

    def test_invalid_argument_and_lookup_failures_do_not_use_random_intro(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        invalid = self.event("bot_points", key="bad-argument")
        invalid = RealtimeEvent(**{**invalid.__dict__, "content": "不是战网ID"})
        response = self.build(invalid, state)
        self.assertIn("用法：", response)
        self.assertFalse(any(intro in response for intro in realtime.QUERY_INTRO_POOL))

        missing = self.event("bot_points", key="not-found")
        missing = RealtimeEvent(**{**missing.__dict__, "content": "不存在#9999"})
        response = self.build(missing, state)
        self.assertIn("没有找到 不存在#9999", response)
        self.assertFalse(any(intro in response for intro in realtime.QUERY_INTRO_POOL))

    def test_missing_room_nickname_falls_back_to_same_wxid_in_other_room(self) -> None:
        self.connection.execute(
            "insert into group_members values (?, ?, '', '', '', '', 1)",
            (NOTICE_ROOM, "wxid-player"),
        )
        state = self.state(leaderboard_row(42, 8))
        event = RealtimeEvent(
            "bot_points", NOTICE_ROOM, "cross-room", EVENT_TIME,
            sender_username="wxid-player",
        )
        response = self.build(event, state)
        self.assertIn("S3｜玩家#1234", response)
        self.assertIn("已有积分：42 分", response)

    def test_help_has_extra_management_features_only_in_zero_room(self) -> None:
        normal = self.build(self.event("bot_help"), self.state(leaderboard_row(1, 1)))
        privileged_event = RealtimeEvent("bot_help", NOTICE_ROOM, "help-zero", EVENT_TIME)
        privileged = self.build(privileged_event, self.state(leaderboard_row(1, 1)))
        self.assertNotIn("0群管理功能", normal)
        self.assertIn("0群管理功能", privileged)
        self.assertIn("查询成员", privileged)
        self.assertIn("更新公告", privileged)
        self.assertIn("查询 / 查询积分 / 查询场次 / 查询车夫", normal)
        self.assertIn("发车接龙 [附言]", normal)
        self.assertIn("记分板 [附言]", normal)
        self.assertIn("公告：查看当前公告", normal)
        self.assertIn("夸我", normal)
        for hidden in ("发个车", "出发咯", "发车咯", "发车：", "开一车", "车来", "夸夸", "哄我", "骂我", "查詢"):
            with self.subTest(hidden=hidden):
                self.assertNotIn(hidden, normal)

    def test_scold_returns_only_the_requested_random_pool(self) -> None:
        state = self.state(leaderboard_row(1, 1))
        response = self.build(self.event("bot_scold", key="scold"), state)
        self.assertEqual(len(SCOLD_POOL), 20)
        self.assertEqual(len(set(SCOLD_POOL)), 20)
        self.assertIn(response, SCOLD_POOL)
        self.assertNotIn("S3｜", response)

    def test_captain_query_returns_count_rank_and_top_five_percent_egg(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        board = {"玩家#1234": 10}
        board.update({f"队长{index}#2{index:03d}": 9 - index // 3 for index in range(19)})
        response = self.build(
            self.event("bot_captain", key="captain"),
            state,
            captain_snapshot=(board, EVENT_TIME - 120),
        )
        self.assertIn("S3（仅统计9.4后）｜玩家#1234", response)
        self.assertIn("开车次数：10 次", response)
        self.assertIn("车夫排名：第 1 名", response)
        self.assertIn("数据截至：09-10 11:58", response)
        self.assertTrue(any(text in response for text in HIGH_CAPTAIN_EASTER_EGG_POOL))

    def test_doubles_captain_query_uses_shared_captain_board(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        board = {"玩家#1234": 4, "其他队长#4321": 3}

        with mock.patch.object(realtime, "_room_mode", return_value="doubles"):
            response = self.build(
                self.event("bot_captain", key="doubles-captain"),
                state,
                captain_snapshot=(board, EVENT_TIME),
            )

        self.assertIn("开车次数：4 次", response)
        self.assertIn("车夫排名：第 1 名", response)
        self.assertNotIn("尚未启用", response)

    def test_captain_easter_egg_requires_at_least_ten_cars(self) -> None:
        state = self.state(leaderboard_row(10, 2))
        board = {"玩家#1234": 9}
        board.update({f"队长{index}#3{index:03d}": 8 - index // 3 for index in range(19)})
        response = self.build(
            self.event("bot_captain", key="captain-nine"),
            state,
            captain_snapshot=(board, EVENT_TIME),
        )
        self.assertFalse(any(text in response for text in HIGH_CAPTAIN_EASTER_EGG_POOL))

    def test_captain_leaderboard_loader_reads_published_ranking_sheet(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workbook_path = root / "captains.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "S3排行榜"
            sheet.append(["title", None, None])
            sheet.append(["排名", "战网ID", "车次"])
            sheet.append([1, "玩家#1234", 12])
            sheet.append([2, "待确认：某人", 3])
            workbook.save(workbook_path)
            workbook.close()
            config_directory = root / "config"
            config_directory.mkdir()
            config = config_directory / "online.json"
            config.write_text(
                '{"captain_output":"captains.xlsx"}', encoding="utf-8",
            )
            realtime._CAPTAIN_LEADERBOARD_CACHE.clear()
            result = _load_captain_leaderboard("S3", online_config=config)
        self.assertIsNotNone(result)
        counts, updated_at = result or ({}, 0)
        self.assertEqual(counts, {"玩家#1234": 12})
        self.assertGreater(updated_at, 0)

    def test_multiple_query_easter_eggs_choose_only_one(self) -> None:
        state = self.state({
            "points": 500, "games": 20, "average_points": 140, "average_games": 20,
        }, others=19)
        response = self.build(self.event("bot_summary"), state)
        possible = (*HIGH_POINTS_EASTER_EGG_POOL, *HIGH_AVERAGE_EASTER_EGG_POOL)
        self.assertEqual(sum(text in response for text in possible), 1)

        low_state = self.state({
            "points": 10, "games": 5, "average_points": 10, "average_games": 5,
        }, others=19)
        low_response = self.build(self.event("bot_summary", key="low"), low_state)
        self.assertTrue(any(text in low_response for text in LOW_GAMES_EASTER_EGG_POOL))

    def test_summary_includes_nonzero_captain_count_and_captain_egg_candidate(self) -> None:
        state = self.state({
            "points": 500, "games": 20, "average_points": 140, "average_games": 20,
        }, others=19)
        captain_board = {"玩家#1234": 10}
        captain_board.update({f"队长{index}#4{index:03d}": 9 for index in range(19)})
        response = self.build(
            self.event("bot_summary", key="summary-with-captain"),
            state,
            captain_snapshot=(captain_board, EVENT_TIME),
        )
        self.assertIn("开车次数：10 次（仅统计9.4后）", response)
        possible = (
            *HIGH_POINTS_EASTER_EGG_POOL,
            *HIGH_AVERAGE_EASTER_EGG_POOL,
            *HIGH_CAPTAIN_EASTER_EGG_POOL,
        )
        self.assertEqual(sum(text in response for text in possible), 1)

    def test_praise_priority_triple_then_double_then_single(self) -> None:
        high_state = self.state({
            "points": 500, "games": 20, "average_points": 140, "average_games": 20,
        }, others=19)
        captain_board = {"玩家#1234": 10}
        captain_board.update({f"队长{index}#5{index:03d}": 9 for index in range(19)})
        triple = self.build(
            self.event("bot_praise", key="praise-triple"),
            high_state,
            captain_snapshot=(captain_board, EVENT_TIME),
        )
        self.assertTrue(any(text in triple for text in PRAISE_TRIPLE_POOL))

        double = self.build(
            self.event("bot_praise", key="praise-double"),
            self.state({
                "points": 500, "games": 20,
                "average_points": 140, "average_games": 20,
            }, others=19),
        )
        self.assertTrue(any(text in double for text in PRAISE_DOUBLE_POOL))

        captain_only = self.build(
            self.event("bot_praise", key="praise-captain"),
            self.state({
                "points": 10, "games": 20,
                "average_points": 80, "average_games": 20,
            }, others=19),
            captain_snapshot=(captain_board, EVENT_TIME),
        )
        self.assertTrue(any(text in captain_only for text in PRAISE_HIGH_CAPTAIN_POOL))

        points_only = self.build(
            self.event("bot_praise", key="praise-points"),
            self.state({
                "points": 500, "games": 20,
                "average_points": 80, "average_games": 20,
            }, others=19),
        )
        self.assertTrue(any(text in points_only for text in PRAISE_HIGH_POINTS_POOL))

        average_only = self.build(
            self.event("bot_praise", key="praise-average"),
            self.state({
                "points": 10, "games": 20,
                "average_points": 140, "average_games": 20,
            }, others=19),
        )
        self.assertTrue(any(text in average_only for text in PRAISE_HIGH_AVERAGE_POOL))

    def test_praise_uses_low_games_before_general(self) -> None:
        low = self.build(
            self.event("bot_praise", key="praise-low"),
            self.state({
                "points": 10, "games": 5,
                "average_points": 10, "average_games": 5,
            }, others=19),
        )
        self.assertTrue(any(text in low for text in PRAISE_LOW_GAMES_POOL))

        regular = self.build(
            self.event("bot_praise", key="praise-general"),
            self.state({
                "points": 10, "games": 20,
                "average_points": 80, "average_games": 20,
            }, others=19),
        )
        self.assertTrue(any(text in regular for text in PRAISE_GENERAL_POOL))

    def test_pending_scores_are_disclosed(self) -> None:
        state = self.state(leaderboard_row(20, 10))
        state["pending"]["pending"] = {"day": "2026-09-10"}
        response = self.build(self.event("bot_points"), state)
        self.assertIn("同步状态：有数据尚未发布", response)
        self.assertIn("预计上传云文档：09-10 12:05 后", response)

    def test_locally_published_quota_deferred_workbook_is_disclosed(self) -> None:
        state = self.state(leaderboard_row(20, 10))
        retry_at = int(datetime(2026, 9, 11, 8, 0, tzinfo=TZ).timestamp())
        state["kdocs_retry_at"] = retry_at
        state["kdocs_pending_days"] = {"2026-09-10": retry_at}

        response = self.build(self.event("bot_summary"), state)

        self.assertIn("同步状态：本地统计已更新，云文档尚未上传", response)
        self.assertIn("预计上传云文档：09-11 08:00 后", response)

    def test_inflight_publication_is_reported_without_fake_clock_time(self) -> None:
        state = self.state(leaderboard_row(20, 10))
        state["pending"]["pending"] = {
            "day": "2026-09-10", "due_at": EVENT_TIME - 1,
        }
        state["inflight"] = {"day": "2026-09-10"}

        response = self.build(self.event("bot_games"), state)

        self.assertIn("同步状态：有数据尚未发布", response)
        self.assertIn("预计上传云文档：正在生成，完成后立即上传", response)

    def test_missing_exact_battletag_binding_is_explained(self) -> None:
        event = RealtimeEvent(
            "bot_summary", ROOM, "missing", EVENT_TIME,
            sender_username="unknown-wxid", sender_room_nickname="普通昵称",
        )
        response = self.build(event, self.state(leaderboard_row(20, 10)))
        self.assertIn("没有找到你的战网ID绑定", response)

    def test_handler_targets_source_room_and_mentions_verified_sender(self) -> None:
        state = self.state(leaderboard_row(20, 10))
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "wechat_group_stats.realtime.online_points.load_seasons",
            return_value=(season(),),
        ), mock.patch(
            "wechat_group_stats.realtime._send_text_attempt",
            new=mock.AsyncMock(return_value="sent"),
        ) as send:
            database = Path(directory) / "messages.db"
            destination = sqlite3.connect(database)
            self.connection.backup(destination)
            destination.close()
            result = __import__("asyncio").run(handle_bot_query(
                self.event("bot_summary"),
                NOTICE_ROOM,
                state,
                Path(directory) / "state.json",
                database=database,
            ))
        self.assertEqual(result, "sent")
        self.assertEqual(send.await_args.args[0], ROOM)
        self.assertEqual(send.await_args.kwargs["at_user_name"], "玩家#1234")

    def test_handler_can_return_fixed_reply_for_announcement_only_room(self) -> None:
        event = self.event("bot_summary", key="double-pending")
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "wechat_group_stats.realtime._send_text_attempt",
            new=mock.AsyncMock(return_value="sent"),
        ) as send:
            result = __import__("asyncio").run(handle_bot_query(
                event,
                NOTICE_ROOM,
                self.state(leaderboard_row(20, 10)),
                Path(directory) / "state.json",
                database=Path(directory) / "does-not-need-to-exist.db",
                response_override="双打相关功能正在适配中，敬请期待",
            ))

        self.assertEqual(result, "sent")
        self.assertEqual(send.await_args.args[0], ROOM)
        self.assertEqual(
            send.await_args.args[1], "双打相关功能正在适配中，敬请期待",
        )
        self.assertEqual(send.await_args.kwargs["at_user_name"], "玩家#1234")

    def test_car_handler_sends_intro_then_standalone_relay(self) -> None:
        state = self.state(leaderboard_row(20, 10))
        event = self.event("bot_car_invite", key="invite-handler")
        event = RealtimeEvent(**{**event.__dict__, "content": "今晚欢乐局"})
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "wechat_group_stats.realtime._send_text_attempt",
            new=mock.AsyncMock(return_value="sent"),
        ) as send:
            database = Path(directory) / "messages.db"
            destination = sqlite3.connect(database)
            self.connection.backup(destination)
            destination.close()
            result = __import__("asyncio").run(handle_bot_query(
                event,
                NOTICE_ROOM,
                state,
                Path(directory) / "state.json",
                database=database,
            ))

        self.assertEqual(result, "sent,sent")
        self.assertEqual(send.await_count, 2)
        intro_call, template_call = send.await_args_list
        self.assertIn(intro_call.args[1], CAR_INVITE_POOL)
        self.assertEqual(intro_call.kwargs["at_user_name"], "玩家#1234")
        self.assertTrue(template_call.args[1].startswith("#接龙\n"))
        self.assertNotIn("at_user_name", template_call.kwargs)


if __name__ == "__main__":
    unittest.main()
