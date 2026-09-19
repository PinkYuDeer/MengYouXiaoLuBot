from __future__ import annotations

import json
import sqlite3
import tempfile
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from wechat_group_stats.captain_points import (
    _captain_counts,
    _collect_anomalies,
    _sync_captain_daily_from_cloud,
    parser,
    run,
)
from wechat_group_stats.online_points import Season


def test_captain_counts_include_pending_and_unresolved_cars() -> None:
    results = [
        {
            "car_table": [
                {
                    "scoring_status": "已记分",
                    "captain_id": "队长甲",
                    "captain_battle_id": "队长甲#1000",
                },
                {
                    "scoring_status": "待确认：选手乙",
                    "captain_id": "队长甲",
                    "captain_battle_id": "队长甲#1000",
                },
                {
                    "scoring_status": "待确认",
                    "captain_id": "队长丙",
                    "captain_battle_id": "",
                },
            ]
        }
    ]

    counts = _captain_counts(results)

    assert counts["队长甲#1000"] == 2
    assert counts["待确认：队长丙"] == 1


def test_collect_anomalies_reports_pending_missing_captain_and_duplicate_columns() -> None:
    participants = [
        {
            "rank": rank,
            "points": 9 - rank,
            "member_username": f"wxid_{rank}",
            "room_nickname": f"选手{rank}",
            "input_id": f"选手{rank}",
        }
        for rank in range(1, 9)
    ]
    results = [
        {
            "room_short_name": "2",
            "car_table": [
                {
                    "car_column": "车01_09-01_20-00",
                    "scoring_status": "待确认：选手8",
                    "captain_id": "",
                    "captain_battle_id": "",
                    "final_message": {"message_key": "100"},
                },
                {
                    "car_column": "车02_09-01_20-30",
                    "scoring_status": "已记分",
                    "captain_id": "队长乙",
                    "captain_battle_id": "队长乙#2000",
                    "final_message": {"message_key": "200"},
                },
            ],
            "valid_messages": [
                {"message_key": "100", "game_column": "旧列1", "participants": participants},
                {"message_key": "200", "game_column": "旧列2", "participants": participants},
            ],
            "pending_messages": [],
        }
    ]

    anomalies = _collect_anomalies(results, date(2026, 9, 1))

    assert {item["type"] for item in anomalies} == {"待确认车", "队长为空", "重复列"}
    duplicate = next(item for item in anomalies if item["type"] == "重复列")
    assert "msg-100" in duplicate["detail"]
    assert "msg-200" in duplicate["detail"]


def test_cloud_captain_day_replaces_stale_local_day_and_preserves_future() -> None:
    season = Season(
        "S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()
    )
    workbook = Workbook()
    workbook.active.title = "S3(9.3)"
    workbook.active.append(["旧标题", None, None])
    workbook.active.append(["排名", "战网ID", "车次"])
    workbook.active.append([1, "错误#1", 1])
    workbook.create_sheet("S3(9.4)")["A1"] = "必须保留"
    matrix = [
        ["云端标题", None, None],
        ["排名", "战网ID", "车次"],
        [1, "正确#2", 8],
    ]

    changed, imported = _sync_captain_daily_from_cloud(
        workbook, {"S3(9.3)": matrix}, (season,)
    )

    assert changed
    assert imported == ["S3(9.3)"]
    assert workbook["S3(9.3)"]["B3"].value == "正确#2"
    assert workbook["S3(9.3)"]["C3"].value == 8
    assert workbook["S3(9.4)"]["A1"].value == "必须保留"
    workbook.close()


def test_realtime_captain_build_reuses_precomputed_points_snapshot() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        database = root / "stats.db"
        sqlite3.connect(database).close()
        rooms = root / "rooms.csv"
        rooms.write_text(
            "群名,简称,房间ID\n测试群,2,123456789@chatroom\n",
            encoding="utf-8",
        )
        aliases = root / "aliases.csv"
        aliases.write_text("模板中ID,群昵称ID,战网ID\n", encoding="utf-8")
        seasons = root / "seasons.csv"
        seasons.write_text(
            "赛季,开始日期,结束日期,自动统计开始日期,历史积分工作表,封档\n"
            "S3,2026-09-09,2026-09-09,2026-09-09,,否\n",
            encoding="utf-8",
        )
        online = root / "online.json"
        online.write_text(
            json.dumps({"captain_url": "", "captain_output": str(root / "captains.xlsx")}),
            encoding="utf-8",
        )
        results = [{
            "room_username": "123456789@chatroom",
            "room_short_name": "2",
            "car_table": [{
                "scoring_status": "已记分",
                "pending_ids": [],
                "captain_id": "队长",
                "captain_battle_id": "队长#1234",
                "final_message": {"message_key": "score"},
            }],
            "valid_messages": [],
            "pending_messages": [],
        }]
        args = parser().parse_args([
            "--date", "2026-09-09",
            "--room", "3",
            "--database", str(database),
            "--rooms", str(rooms),
            "--aliases", str(aliases),
            "--seasons", str(seasons),
            "--online-config", str(online),
            "--local-only",
        ])
        with patch("wechat_group_stats.captain_points._analyze_rooms") as analyze:
            result = run(
                args,
                precomputed_day_results=results,
                reconcile=False,
            )
            analyze.assert_not_called()
        workbook = load_workbook(result["output"], read_only=True, data_only=True)
        try:
            self_sheet = workbook["S3(9.9)"]
            assert self_sheet["B3"].value == "队长#1234"
            assert self_sheet["C3"].value == 1
        finally:
            workbook.close()


def test_captain_build_accepts_doubles_room_snapshot() -> None:
    """The shared captain workbook must retain double-match captains too."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        database = root / "stats.db"
        sqlite3.connect(database).close()
        rooms = root / "rooms.csv"
        rooms.write_text(
            "群名,简称,房间ID,模式\n双打群,3,doubles@chatroom,双打\n",
            encoding="utf-8",
        )
        aliases = root / "aliases.csv"
        aliases.write_text("模板中ID,群昵称ID,战网ID\n", encoding="utf-8")
        seasons = root / "seasons.csv"
        seasons.write_text(
            "赛季,开始日期,结束日期,自动统计开始日期,历史积分工作表,封档\n"
            "S3,2026-09-09,2026-09-09,2026-09-09,,否\n",
            encoding="utf-8",
        )
        online = root / "online.json"
        online.write_text(
            json.dumps({"captain_url": "", "captain_output": str(root / "captains.xlsx")}),
            encoding="utf-8",
        )
        results = [{
            "room_username": "doubles@chatroom",
            "room_short_name": "3",
            "car_table": [
                {
                    "scoring_status": "已记分",
                    "pending_ids": [],
                    "captain_id": "双打队长",
                    "captain_battle_id": "双打队长#3000",
                    "final_message": {"message_key": "scored"},
                },
                {
                    "scoring_status": "待确认：选手甲",
                    "pending_ids": ["选手甲"],
                    "captain_id": "双打队长",
                    "captain_battle_id": "双打队长#3000",
                    "final_message": {"message_key": "pending"},
                },
            ],
            "valid_messages": [],
            "pending_messages": [],
        }]
        args = parser().parse_args([
            "--date", "2026-09-09",
            "--database", str(database),
            "--rooms", str(rooms),
            "--aliases", str(aliases),
            "--seasons", str(seasons),
            "--online-config", str(online),
            "--local-only",
        ])
        with patch("wechat_group_stats.captain_points._analyze_rooms") as analyze:
            result = run(args, precomputed_day_results=results, reconcile=False)
            analyze.assert_not_called()
        workbook = load_workbook(result["output"], read_only=True, data_only=True)
        try:
            sheet = workbook["S3(9.9)"]
            assert sheet["B3"].value == "双打队长#3000"
            assert sheet["C3"].value == 2
        finally:
            workbook.close()


def test_midnight_previous_day_publish_creates_empty_new_season_ranking() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        database = root / "stats.db"
        sqlite3.connect(database).close()
        rooms = root / "rooms.csv"
        rooms.write_text(
            "群名,简称,房间ID\n测试群,2,123456789@chatroom\n",
            encoding="utf-8",
        )
        aliases = root / "aliases.csv"
        aliases.write_text("模板中ID,群昵称ID,战网ID\n", encoding="utf-8")
        seasons = root / "seasons.csv"
        seasons.write_text(
            "赛季,开始日期,结束日期,自动统计开始日期,历史积分工作表,封档\n"
            "S3,2026-09-20,2026-09-20,2026-09-20,,否\n"
            "S4,2026-09-21,2026-10-25,2026-09-21,,否\n",
            encoding="utf-8",
        )
        online = root / "online.json"
        online.write_text(
            json.dumps({"captain_url": "", "captain_output": str(root / "captains.xlsx")}),
            encoding="utf-8",
        )
        args = parser().parse_args([
            "--date", "2026-09-20",
            "--database", str(database),
            "--rooms", str(rooms),
            "--aliases", str(aliases),
            "--seasons", str(seasons),
            "--online-config", str(online),
            "--local-only",
        ])
        fake_now = type(
            "FakeDateTime",
            (),
            {"now": staticmethod(lambda _timezone: datetime(2026, 9, 21, 0, 0, 1))},
        )
        with patch("wechat_group_stats.captain_points.datetime", fake_now), patch(
            "wechat_group_stats.captain_points._analyze_rooms", return_value=[]
        ):
            result = run(args, reconcile=False)

        workbook = load_workbook(result["output"], read_only=True, data_only=True)
        try:
            assert "S4排行榜" in workbook.sheetnames
            assert workbook["S4排行榜"]["A1"].value.endswith("（正在进行）")
            assert workbook["S4排行榜"].max_row == 2
        finally:
            workbook.close()
