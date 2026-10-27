from __future__ import annotations

import sqlite3
import tempfile
import unittest
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from openpyxl import Workbook

from wechat_group_stats import online_points, realtime
from wechat_group_stats.points import AliasTable, MemberIndex, analyze_points
from wechat_group_stats.rooms import RoomRow
from wechat_group_stats.workbook_cli import combine_results


OLD_TAG = "孤将 | 独赴万壑#5633"
NEW_TAG = "孤将丨独赴万壑#5633"
PLAYER_WXID = "wxid-transferred-player"
ROOM_EIGHT = "eight@chatroom"
ROOM_FOUR = "four@chatroom"
ROOM_DOUBLES = "doubles@chatroom"
TZ = ZoneInfo("Asia/Shanghai")
QUERY_TIME = int(datetime(2026, 10, 16, 12, tzinfo=TZ).timestamp())
SEASON = online_points.Season(
    "S4", date(2026, 9, 21), date(2026, 10, 25), date(2026, 9, 21), (),
)


def board_row(points: int, games: int) -> dict[str, int]:
    return {
        "points": points,
        "games": games,
        "average_points": points,
        "average_games": games,
    }


def matrix_result(short_name: str, tag: str, points: int) -> dict:
    """One independently scored game, as emitted by a room analysis."""
    return {
        "room_username": f"{short_name}@chatroom",
        "room_short_name": short_name,
        "rank_table": {
            "columns": ["群昵称", "车01_10-01_20-00", "局数", "平均名次"],
            "rows": [{
                "群昵称": tag, "member_username": PLAYER_WXID,
                "车01_10-01_20-00": 9 - points, "局数": 1, "平均名次": 9 - points,
            }],
        },
        "points_table": {
            "columns": ["群昵称", "车01_10-01_20-00", "局数", "合计"],
            "rows": [{
                "群昵称": tag, "member_username": PLAYER_WXID,
                "车01_10-01_20-00": points, "局数": 1, "合计": points,
            }],
        },
    }


def add_daily_sheet(
    workbook: Workbook, name: str, tag: str, scores: list[int], *, day: int = 1,
) -> None:
    sheet = workbook.create_sheet(name)
    sheet.append(["单打积分表 S4"])
    sheet.append([
        "战网ID", *(f"8群-车{index:02d}-10/{day:02d}-20:{index:02d}" for index in range(1, len(scores) + 1)),
        "总分", "分数排名", "参与局数", "局数排名", "场均分",
    ])
    sheet.append([tag, *scores, sum(scores), 1, len(scores), 1, sum(scores) / len(scores)])


class CrossRoomIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.addCleanup(self.connection.close)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.missing_input = Path(self.directory.name) / "not-configured.csv"
        self.connection.executescript("""
            create table group_members (
                room_username text, member_username text, room_nickname text,
                global_nickname text, remark text, alias text, active integer
            );
            create table messages (
                room_username text, message_key text, sender_username text,
                sender_room_nickname text, created_at integer, sort_seq integer,
                content text, raw_content text, local_type integer,
                is_valid integer, invalid_reason text, is_self_sent integer
            );
        """)
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, '', '', '', ?)",
            [
                (ROOM_EIGHT, PLAYER_WXID, OLD_TAG, 0),
                (ROOM_FOUR, PLAYER_WXID, NEW_TAG, 1),
                (ROOM_DOUBLES, PLAYER_WXID, NEW_TAG, 1),
            ],
        )

    def test_transfer_keeps_inactive_old_room_scores_and_merges_new_spelling(self) -> None:
        for room in (ROOM_EIGHT, ROOM_FOUR):
            index = MemberIndex.from_database(self.connection, room, AliasTable())
            old = index.resolve(OLD_TAG).member
            new = index.resolve(NEW_TAG).member
            self.assertIsNotNone(old)
            self.assertIsNotNone(new)
            self.assertEqual(old.username, PLAYER_WXID)
            self.assertEqual(new.username, PLAYER_WXID)
            self.assertEqual(old.score_identity_key, new.score_identity_key)

        opponents = [f"对手{number}#60{number:02d}" for number in range(1, 8)]
        for room, player_tag, active, stamp, player_rank in (
            (ROOM_EIGHT, OLD_TAG, 0, QUERY_TIME - 2 * 86400, 1),
            (ROOM_FOUR, NEW_TAG, 1, QUERY_TIME - 86400, 3),
        ):
            self.connection.executemany(
                "insert into group_members values (?, ?, ?, '', '', '', 1)",
                [(room, f"wxid-opponent-{number}", tag) for number, tag in enumerate(opponents)],
            )
            names = list(opponents)
            names.insert(player_rank - 1, player_tag)
            text = f"队长 {player_tag}\n" + "\n".join(
                f"第{rank}名：{tag}" for rank, tag in zip("一二三四五六七八", names)
            ) + "\n@萌友小鹿机器人"
            self.connection.execute(
                "insert into messages values (?, ?, ?, ?, ?, 1, ?, ?, 1, 1, '', 0)",
                (room, f"score-{active}", PLAYER_WXID, player_tag, stamp, text, text),
            )

        results = []
        for room, short_name in ((ROOM_EIGHT, "8"), (ROOM_FOUR, "4")):
            result = analyze_points(
                self.connection, room, 0, QUERY_TIME,
                timezone=TZ, aliases=AliasTable(), trust_context=False,
                score_confirmations_path=self.missing_input,
                score_invalidations_path=self.missing_input,
                captain_confirmations_path=self.missing_input,
            )
            result["room_short_name"] = short_name
            self.assertEqual(result["points_table"]["rows"][0]["局数"], 1)
            results.append(result)

        _, combined = combine_results(results)
        player_rows = [row for row in combined["rows"] if PLAYER_WXID in row["member_username"]]
        self.assertEqual(len(player_rows), 1)
        self.assertEqual((player_rows[0]["合计"], player_rows[0]["局数"]), (14, 2))

    def test_old_daily_sheets_sum_39_points_and_continue_streak_across_spelling_change(self) -> None:
        workbook = Workbook()
        workbook.remove(workbook.active)
        add_daily_sheet(workbook, "S4(10.1)", OLD_TAG, [8, 7, 6, 5, 5])
        add_daily_sheet(workbook, "S4(10.2)", NEW_TAG, [8], day=2)

        totals = online_points._season_daily_totals(workbook, SEASON, (SEASON,))
        self.assertEqual(list(totals.values()), [online_points.PointTotals(39, 6, 39, 6)])
        performance = online_points._season_daily_performance(workbook, SEASON, (SEASON,), totals)
        self.assertEqual(set(performance), set(totals))
        actual = next(iter(performance.values()))
        self.assertTrue(actual.complete)
        self.assertEqual((actual.games, actual.ranked_games, actual.wins, actual.championships), (6, 6, 6, 2))
        self.assertEqual(actual.longest_win_streak, 6)
        self.assertEqual(actual.longest_championship_streak, 1)

        add_daily_sheet(workbook, "S4(10.3)", NEW_TAG, [6], day=3)
        totals = online_points._season_daily_totals(workbook, SEASON, (SEASON,))
        performance = online_points._season_daily_performance(workbook, SEASON, (SEASON,), totals)
        extended = next(iter(performance.values()))
        self.assertTrue(extended.complete)
        self.assertEqual(extended.leaderboard_values()[3], 7)

    def test_two_old_spelling_rows_on_same_daily_sheet_do_not_overwrite_scores(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "S4(10.1)"
        sheet.append(["单打积分表 S4"])
        sheet.append(["战网ID", "8群-车01-10/01-20:00", "4群-车02-10/01-21:00", "总分", "参与局数"])
        sheet.append([OLD_TAG, 8, None, 8, 1])
        sheet.append([NEW_TAG, None, 6, 6, 1])

        totals = online_points._season_daily_totals(workbook, SEASON, (SEASON,))
        self.assertEqual(list(totals.values()), [online_points.PointTotals(14, 2, 14, 2)])
        performance = online_points._season_daily_performance(workbook, SEASON, (SEASON,), totals)
        self.assertTrue(next(iter(performance.values())).complete)
        self.assertEqual(next(iter(performance.values())).longest_win_streak, 2)

    def test_legacy_split_snapshot_queries_share_single_board_and_rank_after_full_aggregation(self) -> None:
        state = realtime._new_state()
        old_performance = asdict(online_points.SeasonPerformance(
            games=5, ranked_games=5, wins=5, championships=1, longest_win_streak=5,
        ))
        state["leaderboard_snapshots"] = {
            "S4": {
                OLD_TAG: {**board_row(31, 5), "performance": old_performance},
                NEW_TAG: board_row(8, 1),
                "对手 | 甲#7777": board_row(20, 2),
                "对手丨甲#7777": board_row(20, 2),
            },
            "doubles:S4": {NEW_TAG: board_row(16, 2)},
        }
        state["last_published_at"] = QUERY_TIME - 60
        single = realtime._validated_leaderboard(state, "S4")
        self.assertEqual(len(single), 2)
        player = next(row for row in single.values() if row["points"] == 39)
        self.assertEqual(player, board_row(39, 6))
        doubles = realtime._validated_leaderboard(state, "doubles:S4")
        self.assertEqual(list(doubles.values()), [board_row(16, 2)])

        rooms = (
            RoomRow("8群", "8", ROOM_EIGHT, "single"),
            RoomRow("4群", "4", ROOM_FOUR, "single"),
            RoomRow("双打群", "3", ROOM_DOUBLES, "doubles"),
        )
        with patch.object(online_points, "load_seasons", return_value=(SEASON,)), patch.object(
            realtime, "load_room_table", return_value=rooms,
        ), patch.object(realtime, "_load_captain_leaderboard", return_value=None):
            answers = []
            for room, tag in ((ROOM_EIGHT, OLD_TAG), (ROOM_FOUR, NEW_TAG), (ROOM_DOUBLES, NEW_TAG)):
                event = realtime.RealtimeEvent(
                    "bot_summary", room, f"query-{room}", QUERY_TIME,
                    sender_username=PLAYER_WXID, sender_room_nickname=tag,
                )
                answers.append(realtime.build_bot_response(
                    event, state, self.connection,
                    command_room_username="admin@chatroom", aliases_path=self.missing_input,
                ))

        for answer in answers[:2]:
            self.assertIn("积分：39 分", answer)
            self.assertIn("积分排名：第 2 名", answer)
            self.assertIn("场次：6 场", answer)
            self.assertIn("场次排名：第 1 名", answer)
            self.assertIn("场均分：6.50", answer)
        self.assertIn("积分：16 分", answers[2])
        self.assertIn("场次：2 场", answers[2])
        self.assertNotIn("积分：39 分", answers[2])
        self.assertEqual(state["leaderboard_snapshots"]["S4"][OLD_TAG]["points"], 31)

    def test_distinct_suffixes_and_numeric_name_boundaries_remain_separate_everywhere(self) -> None:
        tags = [OLD_TAG, NEW_TAG, "孤将丨独赴万壑#5634", "Player1#234", "Player#1234"]
        scores = [8, 6, 7, 2, 3]
        _, combined = combine_results([
            matrix_result(str(number), tag, score)
            for number, (tag, score) in enumerate(zip(tags, scores), start=1)
        ])
        self.assertEqual(len(combined["rows"]), 4)
        self.assertEqual(sorted(row["合计"] for row in combined["rows"]), [2, 3, 7, 14])
        merged = online_points._merge_totals({
            tag: online_points.PointTotals(score, 1, score, 1)
            for tag, score in zip(tags, scores)
        })
        self.assertEqual(len(merged), 4)
        self.assertEqual(merged["Player1#234"].points, 2)
        self.assertEqual(merged["Player#1234"].points, 3)
        snapshot = realtime._validated_leaderboard({"leaderboard_snapshots": {"S4": {
            tag: board_row(score, 1) for tag, score in zip(tags, scores)
        }}}, "S4")
        self.assertEqual(len(snapshot), 4)
        self.assertEqual(snapshot["Player1#234"]["points"], 2)
        self.assertEqual(snapshot["Player#1234"]["points"], 3)

        workbook = Workbook()
        workbook.remove(workbook.active)
        for day, (tag, score) in enumerate(zip(tags, scores), start=1):
            add_daily_sheet(workbook, f"S4(10.{day})", tag, [score], day=day)
        totals = online_points._season_daily_totals(workbook, SEASON, (SEASON,))
        performance = online_points._season_daily_performance(workbook, SEASON, (SEASON,), totals)
        self.assertEqual(len(performance), 4)
        self.assertTrue(performance["Player1#234"].complete)
        self.assertTrue(performance["Player#1234"].complete)
        self.assertEqual(performance["Player1#234"].ranked_games, 1)
        self.assertEqual(performance["Player#1234"].ranked_games, 1)

    def test_spelling_variant_adjustments_change_games_without_splitting_points_or_averages(self) -> None:
        original = {OLD_TAG: online_points.PointTotals(39, 6, 39, 6)}
        adjusted = online_points.apply_game_adjustments(original, {NEW_TAG: 2, OLD_TAG: -1})
        self.assertEqual(adjusted, {OLD_TAG: online_points.PointTotals(39, 7, 39, 6)})
        self.assertEqual(original, {OLD_TAG: online_points.PointTotals(39, 6, 39, 6)})

    def test_receipt_totals_include_both_old_snapshot_rows_even_for_exact_spelling(self) -> None:
        split = {OLD_TAG: board_row(31, 5), NEW_TAG: board_row(8, 1)}
        for tag in (OLD_TAG, NEW_TAG):
            with self.subTest(tag=tag):
                self.assertEqual(realtime._totals_for_battle_id(split, tag), board_row(39, 6))
        numeric_names = {"Player1#234": board_row(8, 1), "Player#1234": board_row(6, 1)}
        self.assertEqual(realtime._totals_for_battle_id(numeric_names, "Player#1234"), board_row(6, 1))


if __name__ == "__main__":
    unittest.main()
