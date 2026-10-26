from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook

from wechat_group_stats.online_points import (
    PointTotals,
    Season,
    _combined_multiplier_game_points,
    _combined_ordinary_game_columns,
    _daily_sheet_totals,
    _detail_sheets_performance,
    _replace_daily_sheet,
    daily_rows,
)
from wechat_group_stats.points import AliasRow, AliasTable, analyze_points, load_aliases
from wechat_group_stats.realtime import (
    RealtimeEvent,
    _feedback_delta,
    _record_processing_outcomes,
)
from wechat_group_stats.workbook_cli import combine_results


ROOM = "cup@chatroom"
TIMEZONE = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 10, 25)
START = int(datetime(2026, 10, 25, tzinfo=TIMEZONE).timestamp())
IDS = (
    "大白鼠233#5349", "pororo#51217", "选手甲#5101", "选手乙#5102",
    "选手丙#5103", "选手丁#5104", "选手戊#5105", "选手己#5106",
)


class CupPointsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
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
        """)
        self.connection.executemany(
            "insert into group_members values (?, ?, ?, '', '', '', 1)",
            [(ROOM, f"wxid_{index}", name) for index, name in enumerate(IDS)],
        )
        self.aliases = AliasTable((AliasRow("大白鼠#5349", IDS[0], IDS[0]),))

    def tearDown(self) -> None:
        self.connection.close()

    def report(self, title: str, names: tuple[str, ...] = IDS) -> str:
        return title + "\n" + "\n".join(
            f"第{rank}名：{name}" for rank, name in zip("一二三四五六七八", names)
        ) + "\n@萌友小鹿机器人"

    def add(self, key: str, text: str, offset: int = 0, *, valid: bool = True) -> None:
        timestamp = START + 3600 + offset
        self.connection.execute(
            "insert into messages values (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (ROOM, key, "wxid_0", IDS[0], timestamp, timestamp, text, text,
             int(valid), "" if valid else "recalled"),
        )

    def analyze(self) -> dict:
        result = analyze_points(
            self.connection, ROOM, START, START + 86400,
            timezone=TIMEZONE, aliases=self.aliases, trust_context=True,
        )
        result["room_short_name"] = "2"
        return result

    def test_awards_are_three_times_except_pororo_five_times_and_keep_ranks(self) -> None:
        self.add("cup", self.report("熬鹰杯 第一局\n队长 大白鼠233#5349"))
        result = self.analyze()
        self.assertEqual(result["valid_message_count"], 1)
        record = result["valid_messages"][0]
        for rank, participant in enumerate(record["participants"], 1):
            multiplier = 5 if rank == 2 else 3
            self.assertEqual(participant["rank"], rank)
            self.assertEqual(participant["points_multiplier"], multiplier)
            self.assertEqual(participant["points"], (9 - rank) * multiplier)
            self.assertEqual(participant["personal_points"], 9 - rank)
        rows = {row["群昵称"]: row for row in result["points_table"]["rows"]}
        self.assertEqual(rows[IDS[0]]["合计"], 24)
        self.assertEqual(rows[IDS[1]]["合计"], 35)
        self.assertTrue(all(row["局数"] == 1 for row in rows.values()))
        self.assertEqual(result["total_points"], 122)

    def test_cup_in_same_header_line_as_captain_is_recognized(self) -> None:
        self.add("cup", self.report("队长大白鼠 熬鹰杯席位赛 bo5第一局"))
        result = self.analyze()
        self.assertEqual(result["total_points"], 122)

    def test_ordinary_game_has_no_bonus_including_pororo(self) -> None:
        self.add("ordinary", self.report("普通比赛 第一局"))
        result = self.analyze()
        self.assertEqual(result["total_points"], 36)
        rows = {row["群昵称"]: row for row in result["points_table"]["rows"]}
        self.assertEqual(rows[IDS[1]]["合计"], 7)
        self.assertEqual(rows[IDS[1]]["局数"], 1)

    def test_five_times_bonus_requires_pororos_exact_canonical_battletag(self) -> None:
        other = "pororo#59999"
        self.connection.execute(
            "insert into group_members values (?, 'other', ?, '', '', '', 1)",
            (ROOM, other),
        )
        self.add("cup", self.report("熬鹰杯 第一局", (IDS[0], other, *IDS[2:])))
        result = self.analyze()
        rows = {row["群昵称"]: row for row in result["points_table"]["rows"]}
        self.assertEqual(rows[other]["合计"], 21)
        self.assertNotIn(IDS[1], rows)

    def test_player_name_and_mention_note_do_not_make_an_ordinary_game_a_cup(self) -> None:
        for title, names in (
            ("八排内战\n队长 大白鼠233#5349", ("熬鹰杯#5349", *IDS[1:])),
            ("队长 熬鹰杯#5349", IDS),
            ("普通比赛\n队长 大白鼠233#5349", IDS),
        ):
            with self.subTest(title=title, names=names):
                self.connection.execute("delete from messages")
                text = self.report(title, names) + " 熬鹰杯结束后再聊"
                self.add("ordinary", text)
                result = self.analyze()
                record = (result["valid_messages"] + result["pending_messages"])[0]
                self.assertTrue(all(p["points_multiplier"] == 1 for p in record["participants"]))

    def test_overlay_player_with_cup_name_does_not_enable_cup_multiplier(self) -> None:
        names = ("熬鹰杯#5349", *IDS[1:])
        self.connection.execute(
            "update group_members set room_nickname = ? where member_username = 'wxid_0'",
            (names[0],),
        )
        pairs = "\n".join(
            f"{names[index]}:{8 - index} {names[index + 1]}:{7 - index}"
            for index in range(0, 8, 2)
        )
        self.add("overlay", f"积分叠加日模板 队长 {IDS[1]}\n{pairs}\n@萌友小鹿机器人")
        result = self.analyze()
        self.assertEqual(result["valid_message_count"], 1)
        record = result["valid_messages"][0]
        self.assertEqual(record["template_type"], "weekend_overlay")
        self.assertTrue(all(p["points_multiplier"] == 1 for p in record["participants"]))
        self.assertEqual([p["points"] for p in record["participants"]], [15, 15, 11, 11, 7, 7, 3, 3])

    def test_thirteen_different_rounds_count_thirteen_games_and_alias_points(self) -> None:
        names = ("大白鼠#5349", *IDS[1:])
        for index in range(13):
            self.add(f"round-{index}", self.report(f"熬鹰杯 第{index + 1}局", names), index * 5)
        result = self.analyze()
        self.assertEqual(result["valid_message_count"], 13)
        self.assertEqual(result["pending_message_count"], 0)
        rows = {row["群昵称"]: row for row in result["points_table"]["rows"]}
        self.assertNotIn("大白鼠#5349", rows)
        self.assertEqual((rows[IDS[0]]["局数"], rows[IDS[0]]["合计"]), (13, 312))
        self.assertEqual((rows[IDS[1]]["局数"], rows[IDS[1]]["合计"]), (13, 455))
        alias = load_aliases(Path(__file__).resolve().parents[1] / "config/积分别名表.csv")
        self.assertTrue(any(row.template_id == "大白鼠#5349" and row.battle_id == IDS[0] for row in alias.rows))

    def test_resend_and_recall_do_not_award_twice(self) -> None:
        first = self.report("熬鹰杯 第一局")
        self.add("first", first)
        self.add("resend", first, 10)
        self.add("recalled-round", self.report("熬鹰杯 第二局"), 20, valid=False)
        result = self.analyze()
        self.assertEqual(result["valid_message_count"], 1)
        self.assertEqual(result["total_points"], 122)
        self.assertTrue(all(row["局数"] == 1 for row in result["points_table"]["rows"]))

    def test_saved_daily_workbook_retains_awards_average_and_actual_placements(self) -> None:
        for index in range(13):
            self.add(f"round-{index}", self.report(f"熬鹰杯 第{index + 1}局"), index * 5)
        result = self.analyze()
        ranks, points = combine_results([result])
        headers, rows, overlays = daily_rows(
            points, rank_table=ranks,
            ordinary_game_columns=_combined_ordinary_game_columns([result]),
            multiplier_game_points=_combined_multiplier_game_points([result]),
        )
        by_id = {row[0]: row for row in rows}
        self.assertEqual(by_id[IDS[0]][1:14], ["8(24)"] * 13)
        self.assertEqual(by_id[IDS[1]][1:14], ["7(35)"] * 13)
        self.assertEqual(by_id[IDS[0]][-1], 8.0)
        self.assertEqual(by_id[IDS[1]][-1], 7.0)
        workbook = Workbook()
        season = Season("S4", date(2026, 9, 21), date.max, date(2026, 9, 21), ())
        _replace_daily_sheet(workbook, "S4(10.25)", headers, rows, (season,), overlays)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cup.xlsx"
            workbook.save(path)
            restored = load_workbook(path)
            try:
                totals = _daily_sheet_totals(restored["S4(10.25)"])
                self.assertEqual(totals[IDS[0]], PointTotals(312, 13, 104, 13))
                self.assertEqual(totals[IDS[1]], PointTotals(455, 13, 91, 13))
                performance = _detail_sheets_performance(restored, [("S4(10.25)", DAY)], totals)
                self.assertTrue(performance[IDS[0]].complete)
                self.assertEqual(performance[IDS[0]].leaderboard_values(), [1.0, 13, 1.0, 13, 13, None])
                self.assertEqual(performance[IDS[1]].wins, 13)
                self.assertEqual(performance[IDS[1]].championships, 0)
                self.assertEqual(performance[IDS[-1]].wins, 0)
                self.assertEqual(performance[IDS[-1]].longest_eighth_streak, 13)
            finally:
                restored.close()

    def test_doubles_cup_save_readback_keeps_raw_eight_six_four_two_points(self) -> None:
        text = "熬鹰杯 双打第一局\n队长 大白鼠233#5349\n" + "\n".join(
            f"第{rank}名：{name}"
            for rank, name in zip("一一二二三三四四", IDS)
        ) + "\n@萌友小鹿机器人"
        self.add("doubles-cup", text)
        result = self.analyze()
        result["room_short_name"] = "3"
        self.assertEqual(result["valid_message_count"], 1)
        self.assertEqual(result["valid_messages"][0]["template_type"], "doubles_ranking")
        ranks, points = combine_results([result])
        headers, rows, overlays = daily_rows(
            points, rank_table=ranks,
            ordinary_game_columns=_combined_ordinary_game_columns([result]),
            multiplier_game_points=_combined_multiplier_game_points([result]),
        )
        by_id = {row[0]: row for row in rows}
        self.assertEqual([by_id[name][1] for name in IDS], ["8(24)", "8(40)", "6(18)", "6(18)", "4(12)", "4(12)", "2(6)", "2(6)"])
        workbook = Workbook()
        season = Season("S4", date(2026, 9, 21), date.max, date(2026, 9, 21), ())
        _replace_daily_sheet(workbook, "S4(10.25)", headers, rows, (season,), overlays)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "doubles-cup.xlsx"
            workbook.save(path)
            restored = load_workbook(path)
            try:
                totals = _daily_sheet_totals(restored["S4(10.25)"])
                for name, raw in zip(IDS, (8, 8, 6, 6, 4, 4, 2, 2)):
                    self.assertEqual(totals[name].average_points, raw)
                    self.assertEqual(totals[name].average_games, 1)
                    self.assertEqual(totals[name].games, 1)
                performance = _detail_sheets_performance(
                    restored, [("S4(10.25)", DAY)], totals, doubles=True,
                )
                self.assertTrue(all(value.complete for value in performance.values()))
                self.assertEqual([performance[name].wins for name in IDS], [1, 1, 1, 1, 0, 0, 0, 0])
                self.assertEqual([performance[name].championships for name in IDS], [1, 1, 0, 0, 0, 0, 0, 0])
            finally:
                restored.close()

    def test_realtime_receipt_and_recall_use_awards_but_raw_average_points(self) -> None:
        self.add("cup", self.report("熬鹰杯 第一局"))
        result = self.analyze()
        state = {"processed_messages": {}}
        _record_processing_outcomes([result], state)
        self.assertEqual(len(state["processed_messages"]), 1)
        outcome, = state["processed_messages"].values()
        participants = {row["battle_id"]: row for row in outcome["participants"]}
        self.assertEqual(participants[IDS[1]]["points"], 35)
        self.assertEqual(participants[IDS[1]]["average_points"], 7)
        for kind, sign in (("message", 1), ("recall", -1)):
            event = RealtimeEvent(kind, ROOM, "cup", START + 3600)
            delta = _feedback_delta(event, outcome)
            pororo = next(row for row in delta.values() if row["battle_id"] == IDS[1])
            self.assertEqual(pororo["points"], sign * 35)
            self.assertEqual(pororo["average_points"], sign * 7)
            self.assertEqual(pororo["games"], sign)
            self.assertEqual(pororo["average_games"], sign)


if __name__ == "__main__":
    unittest.main()
