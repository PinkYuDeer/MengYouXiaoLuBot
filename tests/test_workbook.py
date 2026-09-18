from __future__ import annotations

import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import Workbook

from wechat_group_stats.workbook_cli import (
    ContractError,
    assert_analysis_contract,
    build_combined_workbook,
    build_room_workbook,
    combine_results,
    duplicate_game_colors,
    _save_and_verify,
)


def empty_result(short_name: str = "2") -> dict[str, object]:
    return {
        "analysis_schema_version": 2,
        "room_username": f"room-{short_name}@chatroom",
        "room_short_name": short_name,
        "room_display_name": f"测试{short_name}群",
        "timezone": "Asia/Shanghai",
        "start": "2099-01-01 00:00:00",
        "end": "2099-01-02 00:00:00",
        "period_scope": "selected",
        "trust_context": True,
        "all_message_count": 0,
        "car_count": 0,
        "valid_message_count": 0,
        "pending_message_count": 0,
        "counted_member_count": 0,
        "total_points": 0,
        "all_messages": [],
        "car_table": [],
        "rank_table": {"columns": ["群昵称", "局数", "平均名次"], "rows": []},
        "points_table": {"columns": ["群昵称", "局数", "合计"], "rows": []},
        "pending_matches": [],
        "auto_confirmed_matches": [],
        "used_aliases": [],
    }


class WorkbookContractTest(unittest.TestCase):
    def test_room_workbook_excludes_room_alias_sheet(self):
        result = assert_analysis_contract(empty_result())

        workbook = build_room_workbook(result)

        self.assertNotIn("群组简称表", workbook.sheetnames)
        self.assertEqual(
            workbook.sheetnames,
            [
                "概览",
                "全部消息",
                "车次表",
                "名次表",
                "积分表",
                "待确认",
                "自动确认",
                "使用到的别名记录",
            ],
        )

    def test_contract_rejects_wrong_schema_version(self):
        result = empty_result()
        result["analysis_schema_version"] = 999

        with self.assertRaisesRegex(ContractError, "不支持的分析 JSON 版本"):
            assert_analysis_contract(result)

    def test_pending_car_lists_ids_and_counts_confirmed_players(self):
        result = empty_result()
        car_number = "车01_09-01_20-00"
        result["car_table"] = [
            {
                "car_number": car_number,
                "sent_at": "2099-01-01 20:00:00",
                "scoring_status": "待确认：模糊甲、模糊乙",
                "pending_ids": ["模糊甲", "模糊乙"],
                "captain_id": "队长",
                "captain_battle_id": "队长#1234",
                "relay_duration_seconds": None,
                "final_message": {
                    "message_key": "pending-final",
                    "sender_room_nickname": "队长#1234",
                    "content": "积分登记",
                    "created_at": 1,
                },
                "relay_messages": [],
                "score_messages": [],
            }
        ]
        result["car_count"] = 1
        result["pending_message_count"] = 1
        result["counted_member_count"] = 1
        result["total_points"] = 8
        result["rank_table"] = {
            "columns": ["群昵称", car_number, "局数", "平均名次"],
            "rows": [
                {
                    "群昵称": "已确认#1234",
                    "member_username": "wxid_confirmed",
                    car_number: 1,
                    "局数": 1,
                    "平均名次": 1,
                }
            ],
        }
        result["points_table"] = {
            "columns": ["群昵称", car_number, "局数", "合计"],
            "rows": [
                {
                    "群昵称": "已确认#1234",
                    "member_username": "wxid_confirmed",
                    car_number: 8,
                    "局数": 1,
                    "合计": 8,
                }
            ],
        }

        workbook = build_room_workbook(assert_analysis_contract(result))

        self.assertEqual(workbook["车次表"]["D5"].value, "待确认：模糊甲、模糊乙")
        self.assertEqual(workbook["概览"]["B7"].value, 1)
        self.assertEqual(workbook["积分表"]["C5"].value, 8)

    def test_combined_matrices_prefix_rooms_and_merge_same_battletag(self):
        room_two = empty_result("2")
        room_four = empty_result("4")
        room_two["rank_table"] = {
            "columns": ["群昵称", "车01_08-31_20-00", "局数", "平均名次"],
            "rows": [
                {
                    "群昵称": "玩家#1234",
                    "member_username": "wxid_two",
                    "车01_08-31_20-00": 1,
                    "局数": 1,
                    "平均名次": 1,
                }
            ],
        }
        room_two["points_table"] = {
            "columns": ["群昵称", "车01_08-31_20-00", "局数", "合计"],
            "rows": [
                {
                    "群昵称": "玩家#1234",
                    "member_username": "wxid_two",
                    "车01_08-31_20-00": 8,
                    "局数": 1,
                    "合计": 8,
                }
            ],
        }
        room_four["rank_table"] = {
            "columns": ["群昵称", "车01_08-31_20-00", "局数", "平均名次"],
            "rows": [
                {
                    "群昵称": "玩家#1234",
                    "member_username": "wxid_four",
                    "车01_08-31_20-00": 3,
                    "局数": 1,
                    "平均名次": 3,
                }
            ],
        }
        room_four["points_table"] = {
            "columns": ["群昵称", "车01_08-31_20-00", "局数", "合计"],
            "rows": [
                {
                    "群昵称": "玩家#1234",
                    "member_username": "wxid_four",
                    "车01_08-31_20-00": 6,
                    "局数": 1,
                    "合计": 6,
                }
            ],
        }

        ranks, points = combine_results([room_two, room_four])
        workbook = build_combined_workbook([room_two, room_four])

        self.assertEqual(
            ranks["columns"],
            ["群昵称", "2群-车01_08-31_20-00", "4群-车01_08-31_20-00", "局数", "平均名次"],
        )
        self.assertEqual(ranks["rows"][0]["平均名次"], 2)
        self.assertEqual(points["rows"][0]["合计"], 14)
        self.assertEqual(points["rows"][0]["局数"], 2)
        self.assertEqual(
            points["rows"][0]["member_username"],
            "wxid_four | wxid_two",
        )
        self.assertEqual(workbook.sheetnames, ["名次汇总", "积分汇总"])

    def test_identical_scored_cars_use_the_same_color(self):
        result = empty_result()
        games = ["车01_08-30_20-00", "车02_08-30_21-00", "车03_08-30_22-00"]

        def car(column: str, message_key: str) -> dict[str, object]:
            return {
                "car_number": column,
                "sent_at": "2099-01-01 20:00:00",
                "scoring_status": "已记分",
                "pending_ids": [],
                "captain_id": "队长",
                "captain_battle_id": "队长#1234",
                "relay_duration_seconds": None,
                "final_message": {
                    "message_key": message_key,
                    "sender_room_nickname": "队长#1234",
                    "content": "积分登记",
                    "created_at": 1,
                },
                "relay_messages": [],
                "score_messages": [],
            }

        result["car_table"] = [car(game, str(index)) for index, game in enumerate(games, 1)]
        result["car_count"] = 3
        result["valid_message_count"] = 3
        result["counted_member_count"] = 2
        result["rank_table"] = {
            "columns": ["群昵称", *games, "局数", "平均名次"],
            "rows": [
                {"群昵称": "甲#1111", "member_username": "wxid_a", games[0]: 1, games[1]: 1, games[2]: 3, "局数": 3, "平均名次": 1.67},
                {"群昵称": "乙#2222", "member_username": "wxid_b", games[0]: 3, games[1]: 3, games[2]: 1, "局数": 3, "平均名次": 2.33},
            ],
        }
        result["points_table"] = {
            "columns": ["群昵称", *games, "局数", "合计"],
            "rows": [
                {"群昵称": "甲#1111", "member_username": "wxid_a", games[0]: 8, games[1]: 8, games[2]: 6, "局数": 3, "合计": 22},
                {"群昵称": "乙#2222", "member_username": "wxid_b", games[0]: 6, games[1]: 6, games[2]: 8, "局数": 3, "合计": 20},
            ],
        }
        result["total_points"] = 42

        colors = duplicate_game_colors(result["points_table"])
        log = StringIO()
        with redirect_stderr(log):
            workbook = build_room_workbook(assert_analysis_contract(result))

        self.assertEqual(colors[games[0]], colors[games[1]])
        self.assertNotIn(games[2], colors)
        self.assertEqual(
            workbook["积分表"]["C4"].fill.fgColor.rgb,
            workbook["积分表"]["D4"].fill.fgColor.rgb,
        )
        self.assertNotEqual(
            workbook["积分表"]["C4"].fill.fgColor.rgb,
            workbook["积分表"]["E4"].fill.fgColor.rgb,
        )
        self.assertEqual(
            workbook["名次表"]["C5"].fill.fgColor.rgb,
            workbook["名次表"]["D5"].fill.fgColor.rgb,
        )
        self.assertEqual(
            workbook["车次表"]["A5"].fill.fgColor.rgb,
            workbook["车次表"]["A6"].fill.fgColor.rgb,
        )
        self.assertIn("Rendering 积分表", log.getvalue())

    def test_locked_output_retries_once_per_second_until_excel_releases_it(self):
        workbook = Workbook()
        workbook.active.title = "测试"
        log = StringIO()
        with TemporaryDirectory() as directory:
            output = Path(directory) / "已打开.xlsx"
            output.write_bytes(b"existing workbook placeholder")
            locked = PermissionError(13, "拒绝访问", str(output))
            with (
                patch("wechat_group_stats.workbook_cli.os.replace", side_effect=[locked, None]) as replace,
                patch("wechat_group_stats.workbook_cli.time.sleep") as sleep,
                redirect_stderr(log),
            ):
                _save_and_verify(workbook, output, ["测试"])

        self.assertEqual(replace.call_count, 2)
        sleep.assert_called_once_with(1)
        self.assertIn("正在被 Excel 占用", log.getvalue())
        self.assertIn("第 1 次重试，1 秒后继续", log.getvalue())
        self.assertIn("工作簿已关闭", log.getvalue())


if __name__ == "__main__":
    unittest.main()
