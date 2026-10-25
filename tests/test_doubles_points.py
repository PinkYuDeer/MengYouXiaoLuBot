from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import Workbook

from wechat_group_stats.doubles_points import (
    GAMES_PER_SHEET,
    _detail_sheet_identity,
    _analysis_cache_path,
    _read_analysis_cache,
    _write_analysis_cache,
    DOUBLES_ANALYSIS_CACHE_SCHEMA,
    _reject_suspicious_history_drop,
    _seasons_through,
    _slice_matrix,
    _sort_matrix_game_columns,
    _game_column_datetime,
)
from wechat_group_stats.online_points import Season


class DoublesWorkbookTest(unittest.TestCase):
    def test_open_season_car_dates_do_not_use_unbounded_end_year(self) -> None:
        season = Season("S4", date(2026, 9, 21), date.max, date(2026, 9, 21), ())
        value = _game_column_datetime("3群-车01_01-01_20-00", season)
        self.assertEqual(value.date(), date(2027, 1, 1))
        self.assertEqual((value.hour, value.minute), (20, 0))
        self.assertEqual(
            _game_column_datetime("3群-车01_2028-02-29_20-00", season).date(), date(2028, 2, 29),
        )
        name, _ = _detail_sheet_identity(season, ["3群-车01_2027-09-21_20-00"], 1)
        self.assertEqual(name, "S4(2027.9.21)")

    def test_analysis_cache_is_small_metadata_sidecar_and_round_trips(self) -> None:
        with TemporaryDirectory() as directory:
            output = Path(directory) / "points.xlsx"
            cache = _analysis_cache_path(output)
            payload = {
                "schema": DOUBLES_ANALYSIS_CACHE_SCHEMA,
                "seasons": {"S4": {"key": "abc", "detail_sheets": ["S4(10.7)"]}},
            }
            _write_analysis_cache(cache, payload)

            self.assertEqual(_read_analysis_cache(cache), payload)
            self.assertEqual(cache.name, "points.analysis-cache.json")

    def test_matrix_is_split_without_losing_totals(self) -> None:
        game_columns = [
            f"3群-车{index:02d}_09-{12 + (index - 1) // 10:02d}_20-00"
            for index in range(1, 52)
        ]
        matrix = {
            "columns": ["群昵称", *game_columns, "局数", "合计"],
            "rows": [{
                "群昵称": "小鹿#1234",
                "member_username": "wxid_deer",
                **{column: 8 for column in game_columns},
                "局数": 51,
                "合计": 408,
            }],
        }

        first = _slice_matrix(matrix, 0, GAMES_PER_SHEET)
        second = _slice_matrix(matrix, GAMES_PER_SHEET, 51)

        self.assertEqual(first["rows"][0]["局数"], 50)
        self.assertEqual(first["rows"][0]["合计"], 400)
        self.assertEqual(second["rows"][0]["局数"], 1)
        self.assertEqual(second["rows"][0]["合计"], 8)

    def test_detail_sheet_name_contains_car_date_range(self) -> None:
        season = Season(
            "S3", date(2026, 8, 3), date(2026, 9, 25), date(2026, 8, 31), (),
        )
        name, title = _detail_sheet_identity(
            season,
            ["3群-车01_09-12_20-00", "3群-车50_09-19_23-00"],
            1,
        )

        self.assertEqual(name, "S3(9.12-9.19)")
        self.assertIn("9月12日-9月19日", title)

    def test_same_date_range_gets_readable_batch_suffix(self) -> None:
        season = Season(
            "S3", date(2026, 8, 3), date(2026, 9, 25), date(2026, 8, 31), (),
        )
        name, title = _detail_sheet_identity(
            season,
            ["3群-车51_09-19_20-00", "3群-车60_09-19_23-00"],
            2,
        )

        self.assertEqual(name, "S3(9.19)-2")
        self.assertIn("第2批", title)

    def test_historic_correction_rebuilds_all_started_seasons(self) -> None:
        seasons = (
            Season("S3", date(2026, 8, 3), date(2026, 9, 25), date(2026, 8, 31), ()),
            Season("S4", date(2026, 9, 26), date(2026, 10, 25), date(2026, 9, 26), ()),
        )

        selected = _seasons_through(seasons, date(2026, 9, 28))

        self.assertEqual([season.name for season in selected], ["S3", "S4"])

    def test_empty_season_does_not_delete_existing_scored_detail_sheets(self) -> None:
        season = Season(
            "S3", date(2026, 8, 3), date(2026, 9, 25), date(2026, 8, 31), (),
        )
        workbook = Workbook()
        workbook.active.title = "S3(9.12-9.18)"
        workbook.active.append(["标题"])
        workbook.active.append(["战网ID", "3群-车01-09/12-20:00", "总分", "分数排名", "参与局数", "局数排名", "场均分"])
        workbook.active.append(["小鹿#1234", 8, 8, 1, 1, 1, 8])

        with self.assertRaisesRegex(RuntimeError, "防止意外清空"):
            _reject_suspicious_history_drop(workbook, season, [])

    def test_empty_old_daily_shell_does_not_block_first_no_data_migration(self) -> None:
        season = Season(
            "S3", date(2026, 8, 3), date(2026, 9, 25), date(2026, 8, 31), (),
        )
        workbook = Workbook()
        workbook.active.title = "S3(9.12)"
        workbook.active.append(["标题"])
        workbook.active.append(["战网ID", "总分", "分数排名", "参与局数", "局数排名", "场均分"])

        _reject_suspicious_history_drop(workbook, season, [])

    def test_large_history_drop_is_rejected_before_pruning(self) -> None:
        season = Season(
            "S3", date(2026, 8, 3), date(2026, 9, 25), date(2026, 8, 31), (),
        )
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "S3(9.12-9.18)"
        cars = [f"3群-车{index:02d}-09/12-20:00" for index in range(1, 9)]
        sheet.append(["标题"])
        sheet.append(["战网ID", *cars, "总分", "分数排名", "参与局数", "局数排名", "场均分"])
        sheet.append(["小鹿#1234", *([8] * len(cars)), 64, 1, 8, 1, 8])

        with self.assertRaisesRegex(RuntimeError, "低于现有 8 车的一半"):
            _reject_suspicious_history_drop(workbook, season, cars[:3])

    def test_car_columns_are_sorted_across_multiple_doubles_rooms(self) -> None:
        season = Season(
            "S3", date(2026, 8, 3), date(2026, 9, 25), date(2026, 8, 31), (),
        )
        later = "4群-车01_09-18_20-00"
        earlier = "3群-车01_09-12_20-00"
        matrix = {
            "columns": ["群昵称", later, earlier, "局数", "合计"],
            "rows": [{
                "群昵称": "小鹿#1234", "member_username": "wxid_deer",
                later: 6, earlier: 8, "局数": 2, "合计": 14,
            }],
        }

        ordered = _sort_matrix_game_columns(matrix, season)

        self.assertEqual(ordered["columns"][1:3], [earlier, later])
        self.assertEqual(ordered["rows"][0][earlier], 8)


if __name__ == "__main__":
    unittest.main()
