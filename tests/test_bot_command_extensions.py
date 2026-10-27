from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

from wechat_group_stats import points, realtime
from wechat_group_stats.rooms import RoomRow


SEVEN = "seven@chatroom"
OTHER = "other@chatroom"
NOTICE = "notice@chatroom"
BOT_NAMES = ("萌友小鹿机器人", "小鹿萌友机器人")
SCOREBOARD_ALIASES = (
    "计分板", "记分板", "积分板", "计分表", "积分表", "记分牌",
    "记分版", "记分器", "记分饭", "计分", "接龙",
)
CALL_PEOPLE_REPLY = "需要根据群名联系管理员，小鹿暂时不可以打扰大家喵~"
RULES_BODY = "① 先登记，再开车\n\n  ② Ａ组请保持礼貌\n③ 保留　全角空格与繁體字"
SCORE_LIKE_RULES_BODIES = (
    pytest.param("第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁", 4, id="four-named-ranks"),
    pytest.param(
        "\n".join(f"第{rank}名:玩家{number}" for number, rank in enumerate("一二三四五六七八", 1)),
        8, id="eight-named-ranks",
    ),
    pytest.param(
        "\n".join(f"第{rank}名:{'甲' if number == 1 else 'X'}" for number, rank in enumerate("一二三四五六七八", 1)),
        1, id="seven-placeholders-one-player",
    ),
    pytest.param(
        "积分叠加日模板\n" + points.WEEKEND_RANK_INSTRUCTION + "\n\n"
        + "\n\n".join(f"玩家{number}:{rank}\n玩家{number + 1}:{rank + 1}" for number, rank in ((1, 1), (3, 3), (5, 5), (7, 7))),
        8, id="sunday-rank-template",
    ),
)


@pytest.fixture
def configured_rooms():
    rows = (
        RoomRow("测试七群", "7", SEVEN),
        RoomRow("其他群", "2", OTHER),
        RoomRow("内幕群", "0", NOTICE),
    )
    with mock.patch.object(realtime, "load_room_table", return_value=rows) as load:
        yield load


@pytest.fixture
def connection():
    database = sqlite3.connect(":memory:")
    database.row_factory = sqlite3.Row
    database.executescript(
        """
        create table messages (
            room_username text, message_key text, created_at integer,
            local_type integer, content text, raw_content text,
            sender_username text, is_self_sent integer
        );
        create table recall_events (
            room_username text, matched_message_key text, occurred_at integer
        );
        """
    )
    try:
        yield database
    finally:
        database.close()


def add_message(
    connection: sqlite3.Connection,
    room: str,
    key: str,
    content: str,
    *,
    raw_content: str | None = None,
    self_sent: bool = False,
) -> None:
    connection.execute(
        "insert into messages values (?, ?, 101, 1, ?, ?, 'wxid-player', ?)",
        (room, key, content, content if raw_content is None else raw_content, int(self_sent)),
    )


def event(kind: str, *, room: str = SEVEN, content: str = "") -> realtime.RealtimeEvent:
    return realtime.RealtimeEvent(
        kind, room, "extension-command", 101, content=content,
        sender_username="wxid-player",
    )


@pytest.mark.parametrize("alias", SCOREBOARD_ALIASES)
@pytest.mark.parametrize("bot_name", BOT_NAMES)
@pytest.mark.parametrize("note", ("", " 今晚欢乐局"))
def test_scoreboard_aliases_keep_optional_notes(alias: str, bot_name: str, note: str) -> None:
    assert realtime.parse_bot_command_request(f"@{bot_name} {alias}{note}") == (
        "bot_car_depart", note.strip(),
    )


@pytest.mark.parametrize("alias", (
    "計分板", "記分板", "積分板", "計分表", "積分表", "記分牌",
    "記分版", "記分器", "記分飯", "計分", "接龍",
))
def test_traditional_scoreboard_aliases(alias: str) -> None:
    assert realtime.parse_bot_command_request(f"@萌友小鹿机器人 {alias} 午夜場") == (
        "bot_car_depart", "午夜場",
    )


@pytest.mark.parametrize("command", ("发车接龙", "發車接龍"))
def test_car_invitation_wins_over_standalone_relay_alias(command: str) -> None:
    assert realtime.parse_bot_command_request(f"@萌友小鹿机器人 {command} 今晚开车") == (
        "bot_car_invite", "今晚开车",
    )


@pytest.mark.parametrize("command", ("喊人", "帮忙叫人", "帮忙拉人", "幫忙叫人", "幫忙拉人"))
@pytest.mark.parametrize("bot_name", BOT_NAMES)
def test_call_people_aliases_accept_no_argument(command: str, bot_name: str) -> None:
    assert realtime.parse_bot_command_request(f"@{bot_name} {command}") == (
        "bot_call_people", "",
    )
    assert realtime.parse_bot_command_request(f"@{bot_name} {command} 所有人") is None


@pytest.mark.parametrize("command", ("规则", "規則"))
@pytest.mark.parametrize("bot_name", BOT_NAMES)
def test_rules_query_accepts_no_argument(command: str, bot_name: str) -> None:
    assert realtime.parse_bot_command_request(f"@{bot_name} {command}") == ("bot_rules", "")
    assert realtime.parse_bot_command_request(f"@{bot_name} {command} 帮我看看") is None


def test_native_prefix_and_visual_mention_spacing_work_for_aliases() -> None:
    assert realtime.parse_bot_command_request(
        "", "wxid-player:\n@小鹿萌友机器人\u2005記分飯 午夜場",
    ) == ("bot_car_depart", "午夜場")
    assert realtime.parse_bot_command_request(
        "", "wxid-player：\n@萌友小鹿机器人\u2005幫忙叫人",
    ) == ("bot_call_people", "")


def test_call_people_response_does_not_load_season_or_member_identity() -> None:
    database = mock.Mock(spec=sqlite3.Connection)
    database.execute.side_effect = AssertionError("fixed reply must not query members")
    with mock.patch.object(
        realtime, "_current_season_for_event", side_effect=AssertionError("must not load season"),
    ), mock.patch.object(
        realtime, "_query_battle_id", side_effect=AssertionError("must not resolve identity"),
    ):
        response = realtime.build_bot_response(
            event("bot_call_people", room=OTHER), realtime._new_state(), database,
            command_room_username=NOTICE,
        )
    assert response == CALL_PEOPLE_REPLY
    database.execute.assert_not_called()


def test_rules_room_uses_configured_short_name(configured_rooms) -> None:
    assert realtime.is_rules_room(SEVEN)
    assert not realtime.is_rules_room(OTHER)
    assert not realtime.is_rules_room(NOTICE)
    assert not realtime.is_rules_room("unconfigured7@chatroom")
    assert not realtime.is_rules_room("")
    configured_rooms.assert_called_with(realtime.online_points.DEFAULT_ROOMS)


@pytest.mark.parametrize("rows", (
    (),
    (RoomRow("名字中有7群", "2", SEVEN),),
    (RoomRow("第一七群", "7", SEVEN), RoomRow("第二七群", "7", OTHER)),
    (RoomRow("第一七群", "7", SEVEN), RoomRow("重复七群", "7", SEVEN)),
))
def test_missing_or_ambiguous_rules_room_fails_closed(rows) -> None:
    with mock.patch.object(realtime, "load_room_table", return_value=rows):
        assert not realtime.is_rules_room(SEVEN)
        assert not realtime.is_rules_room(OTHER)


@pytest.mark.parametrize("bot_name", BOT_NAMES)
@pytest.mark.parametrize("command", ("更新规则", "更新規則"))
def test_rules_update_parser_preserves_body_format(bot_name: str, command: str) -> None:
    assert realtime.parse_rules_update(f"@{bot_name}\u2005{command}\r\n{RULES_BODY}") == RULES_BODY


def test_rules_update_parser_accepts_native_sender_prefix() -> None:
    assert realtime.parse_rules_update(
        "", f"wxid-player:\n@小鹿萌友机器人 更新規則\n{RULES_BODY}",
    ) == RULES_BODY


def test_rules_update_prefers_native_body_over_truncated_display_content() -> None:
    assert realtime.parse_rules_update(
        "@萌友小鹿机器人 更新规则\n① 先登记",
        f"wxid-player:\n@萌友小鹿机器人 更新规则\n{RULES_BODY}",
    ) == RULES_BODY


@pytest.mark.parametrize("command", (
    "@萌友小鹿机器人 更新规则",
    "@萌友小鹿机器人 更新规则\n",
    "@小鹿萌友机器人 更新規則\n \t\n",
))
def test_empty_rules_update_remains_a_command_for_usage_response(command: str) -> None:
    assert realtime.parse_rules_update(command) == ""


@pytest.mark.parametrize("command", (
    "更新规则\n正文",
    "@其他机器人 更新规则\n正文",
    "前缀 @萌友小鹿机器人 更新规则\n正文",
    "@萌友小鹿机器人 更新规则 正文",
    "@萌友小鹿机器人 更新公告\n正文",
))
def test_rules_update_parser_rejects_noncommands(command: str) -> None:
    assert realtime.parse_rules_update(command) is None


def test_oversize_rules_update_is_recognized_before_validation() -> None:
    body = "规" * 1601
    assert realtime.parse_rules_update(f"@萌友小鹿机器人 更新规则\n{body}") == body


def test_rules_query_reads_separate_document(tmp_path: Path, configured_rooms) -> None:
    rules_path = tmp_path / "rules.json"
    realtime.write_json(rules_path, {
        "room_username": SEVEN, "content": RULES_BODY, "updated_at": 101,
    })
    database = mock.Mock(spec=sqlite3.Connection)
    database.execute.side_effect = AssertionError("rules query must not query members")
    with mock.patch.object(
        realtime, "_current_season_for_event", side_effect=AssertionError("must not load season"),
    ):
        response = realtime.build_bot_response(
            event("bot_rules"), realtime._new_state(), database,
            command_room_username=NOTICE, rules_path=rules_path,
        )
    assert response == "当前规则：\n\n" + RULES_BODY
    database.execute.assert_not_called()


def test_rules_query_without_document_explains_setup(tmp_path: Path, configured_rooms) -> None:
    response = realtime.build_bot_response(
        event("bot_rules"), realtime._new_state(), mock.Mock(spec=sqlite3.Connection),
        command_room_username=NOTICE, rules_path=tmp_path / "missing-rules.json",
    )
    assert "更新规则" in response
    assert "@萌友小鹿机器人" in response


def test_rules_saved_for_another_room_are_not_reused(tmp_path: Path, configured_rooms) -> None:
    rules_path = tmp_path / "rules.json"
    realtime.write_json(rules_path, {
        "room_username": "previous-seven@chatroom", "content": RULES_BODY, "updated_at": 101,
    })
    response = realtime.build_bot_response(
        event("bot_rules"), realtime._new_state(), mock.Mock(spec=sqlite3.Connection),
        command_room_username=NOTICE, rules_path=rules_path,
    )
    assert RULES_BODY not in response
    assert "更新规则" in response


def test_rules_query_cannot_disclose_content_outside_seven(tmp_path: Path, configured_rooms) -> None:
    rules_path = tmp_path / "rules.json"
    realtime.write_json(rules_path, {
        "room_username": SEVEN, "content": RULES_BODY, "updated_at": 101,
    })
    response = realtime.build_bot_response(
        event("bot_rules", room=OTHER), realtime._new_state(), mock.Mock(spec=sqlite3.Connection),
        command_room_username=NOTICE, rules_path=rules_path,
    )
    assert RULES_BODY not in response
    assert "7群" in response


def test_event_reader_only_accepts_seven_rules_commands(connection, configured_rooms) -> None:
    update = "@萌友小鹿机器人 更新规则\n" + RULES_BODY
    query = "@萌友小鹿机器人 规则"
    for room, key, content, own in (
        (SEVEN, "update", update, False),
        (SEVEN, "query", query, False),
        (SEVEN, "own-update", update, True),
        (SEVEN, "own-query", query, True),
        (OTHER, "other-update", update, False),
        (OTHER, "other-query", query, False),
        (NOTICE, "notice-update", update, False),
        (NOTICE, "notice-query", query, False),
    ):
        add_message(connection, room, key, content, self_sent=own)
    events, message_cursor, recall_cursor = realtime.read_new_events(
        connection, realtime._new_state(), [OTHER],
        command_room_username=NOTICE, bot_room_usernames=[SEVEN],
    )
    assert [(item.kind, item.message_key, item.content) for item in events] == [
        ("update_rules", "update", RULES_BODY),
        ("bot_rules", "query", ""),
    ]
    assert message_cursor == 8
    assert recall_cursor == 0


def test_rules_update_has_priority_over_score_detection(connection, configured_rooms) -> None:
    body = "第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁\n@萌友小鹿机器人"
    command = f"@萌友小鹿机器人 更新规则\n{body}"
    add_message(connection, SEVEN, "rules-score-text", command)
    add_message(connection, OTHER, "unauthorized-score-text", command)
    with mock.patch.object(
        realtime, "is_scoring_candidate_text", side_effect=AssertionError("rules are not scores"),
    ):
        events, _, _ = realtime.read_new_events(
            connection, realtime._new_state(), [SEVEN, OTHER],
        )
    assert [(item.kind, item.room_username, item.content) for item in events] == [
        ("update_rules", SEVEN, body),
    ]


def test_rules_query_in_other_room_never_reaches_scoring(connection, configured_rooms) -> None:
    add_message(connection, OTHER, "rules-query", "@萌友小鹿机器人 规则")
    with mock.patch.object(
        realtime, "is_scoring_candidate_text", side_effect=AssertionError("commands are not scores"),
    ):
        events, _, _ = realtime.read_new_events(connection, realtime._new_state(), [OTHER])
    assert events == []


@pytest.mark.parametrize("body,participant_count", SCORE_LIKE_RULES_BODIES)
@pytest.mark.parametrize("bot_name", BOT_NAMES)
@pytest.mark.parametrize("command", ("更新规则", "更新規則"))
@pytest.mark.parametrize("native", (False, True))
def test_history_analysis_excludes_score_examples_inside_rules_update(
    body: str, participant_count: int, bot_name: str, command: str, native: bool,
) -> None:
    score_text = body + "\n@萌友小鹿机器人"
    rules_update = f"@{bot_name} {command}\n{score_text}"
    raw_content, content = (
        (f"wxid-player:\n{rules_update}", score_text) if native else ("", rules_update)
    )
    assert points.recognized_score_participant_count(raw_content, content) == 0
    assert not points.is_scoring_candidate_text(raw_content, content)


@pytest.mark.parametrize("body,participant_count", SCORE_LIKE_RULES_BODIES)
@pytest.mark.parametrize("native", (False, True))
def test_history_analysis_still_recognizes_actual_score_reports(
    body: str, participant_count: int, native: bool,
) -> None:
    score_text = body + "\n@萌友小鹿机器人"
    raw_content = f"wxid-player:\n{score_text}" if native else score_text
    assert points.recognized_score_participant_count(raw_content, score_text) == participant_count
    assert points.is_scoring_candidate_text(raw_content, score_text)


@pytest.mark.parametrize("prefix,header", (
    ("wxid-player：\n", "@萌友小鹿机器人 更新规则"),
    ("", "\u200b@萌友小鹿机器人 更新规则"),
    ("", "@萌友小鹿机器人\u200b 更新规则"),
    ("", "@萌友小鹿机器人 更\u200b新规则"),
    ("wxid-player：\n", "\ufeff@小鹿萌友机器人 更\u200d新規則"),
))
def test_history_and_realtime_share_rules_header_normalization(prefix: str, header: str) -> None:
    body = "第一名:甲\n第二名:乙\n第三名:丙\n第四名:丁"
    raw = prefix + header + "\n" + body
    assert realtime.parse_rules_update("", raw) == body
    assert points.recognized_score_participant_count(raw, "") == 0
    assert not points.is_scoring_candidate_text(raw, "")


def test_native_rules_body_reaches_event_without_unicode_folding(connection, configured_rooms) -> None:
    add_message(
        connection, SEVEN, "native-rules", "",
        raw_content=f"wxid-player:\n@小鹿萌友机器人 更新規則\n{RULES_BODY}",
    )
    events, _, _ = realtime.read_new_events(connection, realtime._new_state(), [SEVEN])
    assert [(item.kind, item.content) for item in events] == [("update_rules", RULES_BODY)]


@pytest.mark.parametrize("body", ("", "规" * 1601))
def test_invalid_rules_bodies_still_emit_update_for_validation(
    connection, configured_rooms, body: str,
) -> None:
    add_message(connection, SEVEN, "invalid-body", f"@萌友小鹿机器人 更新规则\n{body}")
    events, _, _ = realtime.read_new_events(connection, realtime._new_state(), [SEVEN])
    assert [(item.kind, item.content) for item in events] == [("update_rules", body)]


def test_call_people_events_work_in_configured_bot_rooms(connection, configured_rooms) -> None:
    add_message(connection, OTHER, "call", "@萌友小鹿机器人 帮忙叫人")
    add_message(connection, SEVEN, "extra-call", "@小鹿萌友机器人 喊人")
    add_message(connection, OTHER, "own-call", "@萌友小鹿机器人 帮忙拉人", self_sent=True)
    events, _, _ = realtime.read_new_events(
        connection, realtime._new_state(), [OTHER], bot_room_usernames=[SEVEN],
    )
    assert [(item.kind, item.message_key) for item in events] == [
        ("bot_call_people", "call"), ("bot_call_people", "extra-call"),
    ]


@pytest.mark.parametrize("body", ("规", "规" * 1600, RULES_BODY))
def test_rules_update_persists_separate_json_and_acknowledges_same_group(
    tmp_path: Path, configured_rooms, body: str,
) -> None:
    rules_path = tmp_path / "rules.json"
    state_path = tmp_path / "state.json"
    state = realtime._new_state()
    database = tmp_path / "messages.db"
    call = mock.AsyncMock()
    send = mock.AsyncMock(return_value="sent")
    with mock.patch.object(realtime, "_send_text_attempt", send):
        asyncio.run(realtime.handle_rules_update(
            event("update_rules", content=body), state, state_path,
            rules_path=rules_path, database=database, call=call,
        ))
    stored = json.loads(rules_path.read_text(encoding="utf-8"))
    assert stored["room_username"] == SEVEN
    assert stored["content"] == body
    assert stored["updated_at"]
    assert not state_path.exists()
    send.assert_awaited_once()
    args, kwargs = send.await_args
    assert args[0] == SEVEN
    assert "规则" in args[1]
    assert "更新" in args[1]
    assert args[3] is state
    assert args[4] == state_path
    assert kwargs["call"] is call
    assert kwargs["database"] == database
    call.assert_not_awaited()


@pytest.mark.parametrize("body", ("", " \n\t ", "规" * 1601))
def test_invalid_rules_update_cannot_overwrite_previous_document(
    tmp_path: Path, configured_rooms, body: str,
) -> None:
    rules_path = tmp_path / "rules.json"
    realtime.write_json(rules_path, {
        "room_username": SEVEN, "content": RULES_BODY, "updated_at": 101,
    })
    previous = rules_path.read_bytes()
    send = mock.AsyncMock(return_value="sent")
    with mock.patch.object(realtime, "_send_text_attempt", send):
        asyncio.run(realtime.handle_rules_update(
            event("update_rules", content=body), realtime._new_state(), tmp_path / "state.json",
            rules_path=rules_path,
        ))
    assert rules_path.read_bytes() == previous
    send.assert_awaited_once()
    assert send.await_args.args[0] == SEVEN
    assert "更新规则" in send.await_args.args[1]


def test_rules_update_handler_rejects_other_rooms(tmp_path: Path, configured_rooms) -> None:
    rules_path = tmp_path / "rules.json"
    send = mock.AsyncMock()
    with mock.patch.object(realtime, "_send_text_attempt", send):
        with pytest.raises(RuntimeError, match="7"):
            asyncio.run(realtime.handle_rules_update(
                event("update_rules", room=OTHER, content=RULES_BODY),
                realtime._new_state(), tmp_path / "state.json", rules_path=rules_path,
            ))
    assert not rules_path.exists()
    send.assert_not_awaited()


@pytest.mark.parametrize("privileged", (False, True))
@pytest.mark.parametrize("doubles", (False, True))
def test_help_menu_keeps_new_commands_and_aliases_hidden(privileged: bool, doubles: bool) -> None:
    menu = realtime._help_menu(privileged=privileged, doubles=doubles)
    assert "• @萌友小鹿机器人 发车 [附言]：发起接龙并登记自己为队长" in menu
    assert "发车接龙" not in menu
    assert "• @萌友小鹿机器人 记分板 [附言]：生成报分模板" in menu
    for hidden in (*SCOREBOARD_ALIASES, "喊人", "帮忙叫人", "帮忙拉人", "规则", "更新规则"):
        if hidden == "记分板":
            continue
        assert f"@萌友小鹿机器人 {hidden}" not in menu
