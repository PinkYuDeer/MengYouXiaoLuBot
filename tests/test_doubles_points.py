from __future__ import annotations

import unittest
from datetime import date

from wechat_group_stats.doubles_points import (
    GAMES_PER_SHEET,
    _detail_sheet_identity,
    _slice_matrix,
)
from wechat_group_stats.online_points import Season


class DoublesWorkbookTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
