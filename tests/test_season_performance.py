from __future__ import annotations

import unittest
import copy
from io import BytesIO
from datetime import date

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment

from wechat_group_stats.doubles_points import _game_column_datetime

from wechat_group_stats.online_points import (
    LEADERBOARD_HEADERS,
    OVERLAY_COMMENT_MARKER,
    PointTotals,
    Season,
    SeasonPerformance,
    _detail_sheets_performance,
    _desired_matrix,
    _matrix_equal,
    _replace_sheet,
    _refresh_leaderboard_summary_style,
    _season_daily_performance,
    apply_game_adjustments,
    leaderboard_rows,
)


DAY = date(2026, 9, 21)
PLAYER = "选手#12345"


def detail(workbook, name, values, *, headers=None, players=None):
    sheet = workbook.create_sheet(name)
    sheet.append(["积分表"])
    sheet.append([
        "战网ID",
        *(headers or [f"2群-车{i + 1:02}-09/21-20:{i:02}" for i in range(len(values))]),
        "总分", "分数排名", "参与局数", "局数排名", "场均分",
    ])
    for player in players or [PLAYER]:
        sheet.append([player, *values, 100, 1, len(values), 1, 8])
    return sheet


class SeasonPerformanceTest(unittest.TestCase):
    def setUp(self):
        self.workbook = Workbook()
        self.workbook.remove(self.workbook.active)

    def analyze(self, values, *, doubles=False):
        detail(self.workbook, "S4(9.21)", values)
        return _detail_sheets_performance(
            self.workbook, [("S4(9.21)", DAY)],
            {PLAYER: PointTotals(games=len(values))}, doubles=doubles,
        )[PLAYER]

    def test_single_win_rate_and_championships(self):
        result = self.analyze([8, 7, 6, 5, 4, 3, 2, 1])
        self.assertTrue(result.complete)
        self.assertEqual(result.leaderboard_values(), [0.5, 1, 0.125, None, None, None])
        self.assertEqual(result.longest_win_streak, 4)

    def test_doubles_top_two_groups_count_as_wins_for_both_players(self):
        other = "搭档#56789"
        detail(self.workbook, "S4(9.21-9.25)", [8, 6, 4, 2], players=[PLAYER, other])
        results = _detail_sheets_performance(
            self.workbook, [("S4(9.21-9.25)", DAY)],
            {PLAYER: PointTotals(games=4), other: PointTotals(games=4)}, doubles=True,
        )
        self.assertEqual(results[PLAYER], results[other])
        self.assertEqual(results[PLAYER].leaderboard_values(), [0.5, 1, 0.25, None, None, None])

    def test_overlay_uses_personal_points_not_pair_total(self):
        result = self.analyze(["8(15)", "4(15)"])
        self.assertEqual(result.leaderboard_values(), [0.5, 1, 0.5, None, None, None])

    def test_unknown_personal_overlay_result_breaks_streak(self):
        values = [8, 8, 8, 7, 8, 8, 8, 8]
        sheet = detail(self.workbook, "S4(9.21)", values)
        # A small numeric pair total is still unknown when marked as overlay.
        sheet.cell(2, 5).comment = Comment(OVERLAY_COMMENT_MARKER, "test")
        result = _detail_sheets_performance(
            self.workbook, [(sheet.title, DAY)], {PLAYER: PointTotals(games=8)},
        )[PLAYER]
        self.assertFalse(result.complete)
        self.assertEqual(result.ranked_games, 7)
        self.assertEqual(result.longest_win_streak, 4)
        self.assertEqual(result.longest_championship_streak, 4)
        self.assertEqual(result.leaderboard_values(), [None, None, None, None, 4, None])

    def test_streaks_merge_across_days_in_chronological_not_tab_order(self):
        detail(self.workbook, "S4(9.22)", [8] * 4, headers=[f"2群-车{i}_09-22_20-0{i}" for i in range(4)])
        detail(self.workbook, "S4(9.21)", [8] * 4)
        season = Season("S4", DAY, date(2026, 10, 25), DAY, ())
        result = _season_daily_performance(
            self.workbook, season, [season], {PLAYER: PointTotals(games=8)},
        )[PLAYER]
        self.assertEqual(result.leaderboard_values(), [1, 8, 1, 8, 8, None])

    def test_car_times_interleave_rooms_and_chunk_boundaries(self):
        first = [f"2群-车{i:02}_09-21_20-0{i}" for i in range(4)] + ["2群-车05_09-21_20-10"]
        second = [f"3群-车{i:02}-09/21-20:0{i}" for i in range(4, 7)]
        detail(self.workbook, "first", [5, 5, 5, 5, 4], headers=first)
        detail(self.workbook, "second", [5, 5, 5], headers=second)
        result = _detail_sheets_performance(
            self.workbook, [("first", DAY), ("second", DAY)], {PLAYER: PointTotals(games=8)},
        )[PLAYER]
        self.assertEqual(result.longest_win_streak, 7)
        self.assertEqual(result.leaderboard_values(), [7 / 8, 0, 0, 7, None, None])

    def test_non_participation_does_not_interrupt_personal_streak(self):
        values = [8] * 4 + [None] + [8] * 3
        detail(self.workbook, "daily", values)
        result = _detail_sheets_performance(
            self.workbook, [("daily", DAY)], {PLAYER: PointTotals(games=7)},
        )[PLAYER]
        self.assertTrue(result.complete)
        self.assertEqual(result.leaderboard_values()[-3:], [7, 7, None])

    def test_doubles_streak_crosses_the_fiftieth_game_sheet_boundary(self):
        detail(self.workbook, "first50", [2] * 44 + [8] * 6)
        detail(self.workbook, "next50", [8], headers=["3群-车51_09-22_20-00"])
        result = _detail_sheets_performance(
            self.workbook, [("first50", DAY), ("next50", DAY)],
            {PLAYER: PointTotals(games=51)}, doubles=True,
        )[PLAYER]
        self.assertEqual(result.leaderboard_values()[-3:], [7, 7, 44])

    def test_doubles_uses_season_year_when_a_season_crosses_new_year(self):
        season = Season("S5", date(2026, 12, 1), date(2027, 1, 31), date(2026, 12, 1), ())
        detail(self.workbook, "december", [8] * 4, headers=[f"3群-车{i}_12-31_20-0{i}" for i in range(4)])
        detail(self.workbook, "january", [8] * 3 + [2], headers=[f"3群-车{i}_01-01_20-0{i}" for i in range(3)] + ["3群-车9_01-02_20-00"])
        result = _detail_sheets_performance(
            self.workbook, [("december", season.start), ("january", season.start)],
            {PLAYER: PointTotals(games=8)}, doubles=True,
            game_time=lambda header: _game_column_datetime(header, season),
        )[PLAYER]
        self.assertEqual(result.leaderboard_values()[-3:], [7, 7, None])

    def test_achievement_thresholds_are_strict_and_have_separate_columns(self):
        self.assertEqual(SeasonPerformance(longest_win_streak=6, longest_championship_streak=2, longest_eighth_streak=2).leaderboard_values()[-3:], [None, None, None])
        self.assertEqual(SeasonPerformance(longest_win_streak=7, longest_championship_streak=3, longest_eighth_streak=3).leaderboard_values()[-3:], [7, 3, 3])

    def test_eighth_streak_counts_only_consecutive_last_places(self):
        result = self.analyze([1, 1, 1, 2, 1, 1, 1, 1, 8])
        self.assertEqual(result.longest_eighth_streak, 4)
        self.assertEqual(result.leaderboard_values()[-3:], [None, None, 4])

    def test_doubles_fourth_group_is_last_place_for_both_players(self):
        result = self.analyze([2, 2, 2, 4, 2, 2], doubles=True)
        self.assertEqual(result.longest_eighth_streak, 3)
        self.assertEqual(result.leaderboard_values()[-1], 3)

    def test_unknown_overlay_personal_result_breaks_eighth_streak(self):
        sheet = detail(self.workbook, "daily", [1, 1, 1, 3, 1, 1])
        sheet.cell(2, 5).comment = Comment(OVERLAY_COMMENT_MARKER, "test")
        result = _detail_sheets_performance(
            self.workbook, [("daily", DAY)], {PLAYER: PointTotals(games=6)},
        )[PLAYER]
        self.assertEqual(result.longest_eighth_streak, 3)
        self.assertFalse(result.complete)

    def test_missing_legacy_placements_do_not_fabricate_season_rates(self):
        detail(self.workbook, "daily", [8, 8, 8])
        result = _detail_sheets_performance(
            self.workbook, [("daily", DAY)], {PLAYER: PointTotals(games=100)},
        )[PLAYER]
        self.assertEqual(result.leaderboard_values(), [None, None, None, None, 3, None])

    def test_game_adjustments_do_not_change_rates_or_streaks(self):
        performance = self.analyze([8])
        totals = apply_game_adjustments({PLAYER: PointTotals(8, 1, 8, 1)}, {PLAYER: 10})
        row = leaderboard_rows(totals, {PLAYER: performance})[0]
        self.assertEqual(row[4], 11)
        self.assertEqual(row[7:], [1, 1, 1, None, None, None])

    def test_invalid_scores_do_not_count_as_wins_or_championships(self):
        result = self.analyze([9, 0])
        self.assertFalse(result.complete)
        self.assertEqual((result.wins, result.championships), (0, 0))

    def test_new_columns_have_numeric_rates_borders_and_same_total_hiding(self):
        sheet = _replace_sheet(
            self.workbook, "S4排行榜", "测试", LEADERBOARD_HEADERS,
            [[1, PLAYER, 100, 1, 20, 1, 5, 0.5, 3, 0.15, 7, 3, 3]],
            leaderboard=True,
        )
        self.assertEqual(sheet.max_column, 13)
        self.assertEqual(sheet.cell(4, 8).value, 0.5)
        self.assertEqual(sheet.cell(4, 8).number_format, "0.0%")
        self.assertEqual(sheet.cell(4, 10).number_format, "0.0%")
        self.assertEqual(sheet.cell(4, 9).number_format, "0")
        self.assertTrue(sheet.column_dimensions["C"].hidden)
        self.assertEqual(sheet.column_dimensions["B"].width, 20)
        for column in ("K", "L", "M"):
            self.assertEqual(sheet.column_dimensions[column].width, 8)
        self.assertEqual(sheet.cell(4, 13).border.bottom.style, "thin")
        self.assertIsNone(getattr(sheet.cell(1, 13).border.bottom, "style", None))
        self.assertEqual(sheet.auto_filter.ref, "A3:M4")
        self.assertEqual(sheet.freeze_panes, "A4")
        self.assertEqual(sheet["E2"].value, "局数")
        self.assertEqual(sheet["G2"].value, "场均分\n(10场以上）")
        self.assertEqual(sheet["K2"].value, "成就")
        self.assertEqual([sheet.cell(3, c).value for c in (11, 12, 13)], ["连胜", "连冠", "连八"])
        self.assertIsNone(sheet["B3"].value)
        self.assertEqual(sheet.row_dimensions[2].height + sheet.row_dimensions[3].height, 33)
        self.assertEqual(
            {str(item) for item in sheet.merged_cells.ranges},
            {"A1:M1", "K2:M2", *(f"{letter}2:{letter}3" for letter in "ABCDEFGHIJ")},
        )

    def test_achievement_counts_and_three_stop_scales_survive_round_trip(self):
        sheet = _replace_sheet(
            self.workbook, "S4排行榜", "测试", LEADERBOARD_HEADERS,
            [[1, PLAYER, 100, 1, 20, 1, 5, 0.5, 3, 0.15, 7, 3, 3],
             [2, "另一位#5678", 90, 2, 19, 2, 4, 0.4, 2, 0.1, 12, 5, 6],
             [3, "未达门槛#9012", 8, 3, 1, 3, 8, 1, 1, 1, None, None, None]],
            leaderboard=True,
        )
        output = BytesIO()
        self.workbook.save(output)
        output.seek(0)
        saved = load_workbook(output)
        self.addCleanup(saved.close)
        sheet = saved[sheet.title]
        for column, count in ((11, 7), (12, 3), (13, 3)):
            cell = sheet.cell(4, column)
            self.assertEqual(cell.value, count)
            self.assertEqual(cell.data_type, "n")
            self.assertEqual(cell.number_format, "0")
            self.assertIsNone(sheet.cell(6, column).value)
            self.assertEqual(sheet.cell(6, column).fill.fgColor.rgb, "00E7E6E6")
        self.assertEqual(sheet.column_dimensions["G"].width, 13)
        self.assertEqual(sheet.column_dimensions["H"].width, 9)
        self.assertEqual(sheet.column_dimensions["E"].width, 8)
        rules = {str(item.sqref): item.rules[0].colorScale for item in sheet.conditional_formatting}
        for column in ("K", "L", "M"):
            self.assertEqual(
                [(stop.type, stop.val) for stop in rules[f"{column}1:{column}1048576"].cfvo],
                [("min", None), ("percentile", 50.0), ("max", None)],
            )
        self.assertEqual(rules["M1:M1048576"].color[-1].rgb, "FFC0504D")
        self.assertEqual(rules["I1:I1048576"], rules["J1:J1048576"])
        self.assertEqual(copy.copy(sheet["I2"].fill), copy.copy(sheet["J2"].fill))
        for column in range(4, 14):
            header = sheet.cell(3 if column >= 11 else 2, column)
            letter = header.column_letter
            palette = rules[f"{letter}1:{letter}1048576"].color
            endpoint = palette[0] if column in (4, 6) else palette[-1]
            self.assertEqual(header.fill.fgColor, endpoint)
        self.assertEqual(sheet["K2"].fill.fgColor.rgb, "FF63BE7B")
        self.assertFalse(_refresh_leaderboard_summary_style(sheet))
        self.assertTrue(_matrix_equal(sheet, _desired_matrix(
            "测试", LEADERBOARD_HEADERS,
            [[1, PLAYER, 100, 1, 20, 1, 5, 0.5, 3, 0.15, 7, 3, 3],
             [2, "另一位#5678", 90, 2, 19, 2, 4, 0.4, 2, 0.1, 12, 5, 6],
             [3, "未达门槛#9012", 8, 3, 1, 3, 8, 1, 1, 1, None, None, None]],
            leaderboard=True,
        )))

    def test_style_refresh_upgrades_all_blank_achievements_without_rebuild(self):
        sheet = _replace_sheet(
            self.workbook, "S4排行榜", "测试", LEADERBOARD_HEADERS,
            [[1, PLAYER, 8, 1, 1, 1, 8, 1, 1, 1, None, None, None]],
            leaderboard=True,
        )
        # Simulate an existing workbook with unchanged data and older styling.
        from openpyxl.styles import PatternFill
        sheet["G2"].fill = PatternFill("solid", fgColor="FFFCFCFF")
        sheet["J2"].fill = copy.copy(sheet["G2"].fill)
        for column in ("K", "L", "M"):
            del sheet.conditional_formatting[f"{column}1:{column}1048576"]
            sheet[f"{column}4"].number_format = "General"
        before = list(sheet.values)
        self.assertTrue(_refresh_leaderboard_summary_style(sheet))
        self.assertEqual(list(sheet.values), before)
        self.assertEqual(sheet["G2"].fill.fgColor.rgb, "FF63BE7B")
        self.assertEqual(copy.copy(sheet["I2"].fill), copy.copy(sheet["J2"].fill))
        self.assertEqual(len(sheet.conditional_formatting), 11)
        self.assertFalse(_refresh_leaderboard_summary_style(sheet))
        self.assertEqual(len(sheet.conditional_formatting), 11)

    def test_empty_grouped_leaderboard_preserves_headers_and_stable_comparison(self):
        sheet = _replace_sheet(
            self.workbook, "S4排行榜", "测试", LEADERBOARD_HEADERS, [],
            leaderboard=True,
        )
        self.assertEqual(sheet.max_row, 3)
        self.assertEqual(sheet["K2"].value, "成就")
        self.assertEqual(sheet["K3"].value, "连胜")
        self.assertEqual(sheet["L3"].value, "连冠")
        self.assertEqual(sheet["M3"].value, "连八")
        self.assertNotEqual(sheet["K3"].fill.fgColor.rgb, "00E7E6E6")
        self.assertEqual(sheet.auto_filter.ref, "A3:M3")
        self.assertTrue(_matrix_equal(sheet, _desired_matrix(
            "测试", LEADERBOARD_HEADERS, [], leaderboard=True,
        )))
        self.assertFalse(_refresh_leaderboard_summary_style(sheet))


if __name__ == "__main__":
    unittest.main()
