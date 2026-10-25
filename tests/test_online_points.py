from __future__ import annotations

import csv
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from wechat_group_stats.online_points import (
    DEFAULT_SEASONS,
    PointTotals,
    Season,
    _cloud_daily_matrices,
    _cloud_baseline_is_current,
    _record_cloud_baseline,
    _daily_sheet_totals,
    _daily_values_from_sheet,
    _apply_daily_car_header_layout,
    _copy_worksheet,
    _cached_legacy_groups,
    _normalize_sheet_names,
    _prepare_persistent_workbook,
    _replace_daily_sheet,
    _replace_sheet,
    _reorder_generated_sheets,
    _season_daily_totals,
    _season_signature,
    _verify_workbook,
    _write_legacy_state,
    _sheet_day,
    _sync_points_daily_from_cloud,
    _hide_leaderboard_total_column,
    KdocsClient,
    KdocsError,
    _is_transient_kdocs_error,
    _seasons_started_through,
    apply_game_adjustments,
    daily_rows,
    leaderboard_rows,
    load_historical_baseline,
    load_game_adjustments,
    load_legacy_scores,
    load_seasons,
    parser,
    run,
)


class SeasonConfigTest(unittest.TestCase):
    def test_production_config_switches_from_s3_to_s4_on_september_21(self) -> None:
        seasons = load_seasons(DEFAULT_SEASONS)
        s3 = next(item for item in seasons if item.name == "S3")
        s4 = next(item for item in seasons if item.name == "S4")

        self.assertEqual(s3.end, date(2026, 9, 20))
        self.assertEqual(s4.start, date(2026, 9, 21))
        self.assertEqual(s4.automatic_start, date(2026, 9, 21))
        self.assertEqual(s4.end, date.max)
        self.assertFalse(s4.final)
        self.assertEqual(s4.legacy_sheets, ())
        self.assertFalse(s3.archived)
        self.assertFalse(s4.archived)

    def test_latest_season_stays_active_until_an_end_is_confirmed(self) -> None:
        for end_text in ("未定", "", "2026-11-30"):
            with self.subTest(end=end_text), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "seasons.csv"
                path.write_text(
                    "赛季,开始日期,结束日期,自动统计开始日期,历史积分工作表,封档\n"
                    f"S4,2026-09-21,{end_text},2026-09-21,,否\n",
                    encoding="utf-8",
                )
                season, = load_seasons(path)
                expected_end = date(2026, 11, 30) if end_text.startswith("2026") else date.max
                self.assertEqual(season.end, expected_end)
                self.assertTrue(season.start <= date(2026, 10, 26) <= season.end)
                self.assertEqual(_sheet_day("S4(10.26)", (season,)), date(2026, 10, 26))

    def test_open_end_must_be_latest_and_cannot_be_archived(self) -> None:
        for rows, error in (
            ("S4,2026-09-21,未定,2026-09-21,,否\nS5,2026-11-01,未定,2026-11-01,,否\n", "只有最新赛季"),
            ("S4,2026-09-21,未定,2026-09-21,,是\n", "不能封档"),
        ):
            with self.subTest(rows=rows), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "seasons.csv"
                path.write_text(
                    "赛季,开始日期,结束日期,自动统计开始日期,历史积分工作表,封档\n" + rows,
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, error):
                    load_seasons(path)

    def test_open_season_can_be_explicitly_scheduled_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "seasons.csv"
            path.write_text(
                "赛季,开始日期,结束日期,自动统计开始日期,历史积分工作表,封档\n"
                "S4,2026-09-21,2026-11-30,2026-09-21,,否\n"
                "S5,2026-12-01,未定,2026-12-01,,否\n",
                encoding="utf-8",
            )
            seasons = load_seasons(path)
        for day, expected in ((date(2026, 11, 30), "S4"), (date(2026, 12, 1), "S5")):
            self.assertEqual(next(item.name for item in seasons if item.start <= day <= item.end), expected)
        self.assertEqual([item.name for item in _seasons_started_through(seasons, date(2026, 11, 30))], ["S4"])

    def test_open_season_month_day_labels_roll_over_to_next_year(self) -> None:
        from wechat_group_stats.captain_points import _sheet_day as captain_sheet_day, _day_name
        from wechat_group_stats.online_points import _daily_sheet_name

        season = Season("S4", date(2026, 9, 21), date.max, date(2026, 9, 21), ())
        self.assertEqual(_sheet_day("S4(1.1)", (season,)), date(2027, 1, 1))
        self.assertEqual(captain_sheet_day("S4(1.1)", (season,)), date(2027, 1, 1))
        self.assertIsNone(season.calendar_day(2, 30))
        for day in (date(2026, 9, 21), date(2027, 9, 21), date(2028, 2, 29)):
            name = _daily_sheet_name(season, day)
            self.assertEqual(_sheet_day(name, (season,)), day)
            self.assertEqual(_day_name(season, day), name)
            self.assertEqual(captain_sheet_day(name, (season,)), day)
        self.assertEqual(_daily_sheet_name(season, date(2027, 9, 21)), "S4(2027.9.21)")

    def test_future_season_stays_dormant_until_its_start(self) -> None:
        seasons = (
            Season("S3", date(2026, 8, 3), date(2026, 9, 20), date(2026, 8, 31), ()),
            Season("S4", date(2026, 9, 21), date(2026, 10, 25), date(2026, 9, 21), ()),
        )

        self.assertEqual(
            [item.name for item in _seasons_started_through(seasons, date(2026, 9, 20))],
            ["S3"],
        )
        self.assertEqual(
            [item.name for item in _seasons_started_through(seasons, date(2026, 9, 21))],
            ["S3", "S4"],
        )

    def test_loads_cutover_and_selects_season_by_date(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "seasons.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["赛季", "开始日期", "结束日期", "自动统计开始日期", "历史积分工作表"])
                writer.writerow(["S1", "2026-06-15", "2026-06-30", "2026-07-01", "old"])
                writer.writerow(["S2", "2026-07-10", "2026-07-30", "2026-07-20", ""])

            seasons = load_seasons(path)

        selected = next(item for item in seasons if item.start <= date(2026, 7, 15) <= item.end)
        self.assertEqual(selected.name, "S2")
        self.assertEqual(selected.automatic_start, date(2026, 7, 20))
        self.assertEqual(seasons[0].legacy_sheets, ("old",))


class KdocsUploadRetryTest(unittest.TestCase):
    def test_transient_timeout_accepts_upload_when_remote_hash_matches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "points.xlsx"
            source.write_bytes(b"known-good-workbook")
            digest = hashlib.sha1(source.read_bytes()).hexdigest()
            client = KdocsClient.__new__(KdocsClient)
            calls = []
            client.call = lambda service, action, payload: calls.append(action) or (_ for _ in ()).throw(
                KdocsError("金山文档调用失败：context deadline exceeded while awaiting headers")
            )
            client.file_info = lambda _url: {"hash": {"sum": digest}}

            with patch("wechat_group_stats.online_points.time_module.sleep") as sleep:
                self.assertEqual(
                    client.replace(
                        {"id": "file-1", "link_url": "https://kdocs.test/file"},
                        source,
                    ),
                    digest,
                )

        self.assertEqual(calls, ["upload-replace-file"])
        sleep.assert_not_called()

    def test_transient_timeout_retries_only_after_remote_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "points.xlsx"
            source.write_bytes(b"new-workbook")
            digest = hashlib.sha1(source.read_bytes()).hexdigest()
            client = KdocsClient.__new__(KdocsClient)
            calls = []
            remote_hashes = iter(["old-hash", digest])

            def call(_service, action, _payload):
                calls.append(action)
                if len(calls) == 1:
                    raise KdocsError("drive.upload-replace-file: context deadline exceeded")
                return {"ok": True}

            client.call = call
            client.file_info = lambda _url: {"hash": {"sum": next(remote_hashes)}}

            with patch("wechat_group_stats.online_points.time_module.sleep") as sleep:
                self.assertEqual(
                    client.replace(
                        {"id": "file-1", "link_url": "https://kdocs.test/file"},
                        source,
                    ),
                    digest,
                )

        self.assertEqual(calls, ["upload-replace-file", "upload-replace-file"])
        sleep.assert_called_once_with(2.0)

    def test_non_transient_kdocs_error_is_not_retried(self) -> None:
        error = KdocsError("金山文档调用失败（drive.upload-replace-file）：HTTP 401 Unauthorized")
        self.assertFalse(_is_transient_kdocs_error(error))
        self.assertTrue(_is_transient_kdocs_error(KdocsError("context deadline exceeded")))

    def test_last_upload_timeout_verifies_remote_before_reporting_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "points.xlsx"
            source.write_bytes(b"last-upload-accepted")
            digest = hashlib.sha1(source.read_bytes()).hexdigest()
            client = KdocsClient.__new__(KdocsClient)
            calls = []
            client.call = lambda _service, action, _payload: calls.append(action) or (_ for _ in ()).throw(
                KdocsError("upload-replace-file: context deadline exceeded")
            )
            hashes = iter(["old", "old", digest])
            client.file_info = lambda _url: {"hash": {"sum": next(hashes)}}
            with patch("wechat_group_stats.online_points.time_module.sleep") as sleep:
                self.assertEqual(client.replace({"id": "file", "link_url": "https://kdocs.test/file"}, source), digest)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleep.call_count, 2)

    def test_last_upload_timeout_still_fails_when_cloud_hash_does_not_match(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "points.xlsx"
            source.write_bytes(b"not-uploaded")
            client = KdocsClient.__new__(KdocsClient)
            client.call = lambda *_args: (_ for _ in ()).throw(KdocsError("context deadline exceeded"))
            checks = []
            client.file_info = lambda url: checks.append(url) or {"hash": {"sum": "old"}}
            with patch("wechat_group_stats.online_points.time_module.sleep"):
                with self.assertRaises(KdocsError):
                    client.replace({"id": "file", "link_url": "https://kdocs.test/file"}, source)
        self.assertEqual(len(checks), 3)

    def test_cloud_daily_matrices_exclude_target_and_keep_typed_values(self) -> None:
        seasons = (
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()),
        )

        class Client:
            def call(self, service, action, payload):
                if action == "get-sheets-info":
                    return {
                        "detail": {
                            "sheetsInfo": [
                                {"sheetName": "S3(9.3)", "sheetId": 3, "rowTo": 2, "colTo": 2},
                                {"sheetName": "S3(9.4)", "sheetId": 4, "rowTo": 2, "colTo": 2},
                            ]
                        }
                    }
                assert payload["worksheet_id"] == 4
                return {
                    "detail": {
                        "rangeData": [
                            {"originRow": 0, "originCol": 0, "understandableType": {"type": "string", "value": "标题"}},
                            {"originRow": 1, "originCol": 0, "understandableType": {"type": "string", "value": "战网ID"}},
                            {"originRow": 2, "originCol": 0, "understandableType": {"type": "string", "value": "甲#1"}},
                            {"originRow": 2, "originCol": 1, "understandableType": {"type": "double", "value": 8.0}},
                        ]
                    }
                }

        matrices = _cloud_daily_matrices(
            Client(), "https://www.kdocs.cn/l/test", seasons, exclude_day=date(2026, 9, 3)
        )

        self.assertEqual(set(matrices), {"S3(9.4)"})
        self.assertEqual(matrices["S3(9.4)"][2][:2], ["甲#1", 8])

    def test_cloud_baseline_cache_requires_current_remote_and_local_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "points.xlsx"
            output.write_bytes(b"known-good-workbook")
            url = "https://www.kdocs.cn/l/test"
            digest = hashlib.sha1(output.read_bytes()).hexdigest()
            _record_cloud_baseline(output, url, digest)

            self.assertTrue(_cloud_baseline_is_current(output, url, digest))
            self.assertFalse(_cloud_baseline_is_current(output, url, "0" * 40))
            changed_at = output.stat().st_mtime_ns + 1_000_000_000
            output.write_bytes(b"manual-local-change")
            # Same-size writes can share a timestamp tick on Linux filesystems.
            os.utime(output, ns=(changed_at, changed_at))
            self.assertFalse(_cloud_baseline_is_current(output, url, digest))

    def test_cloud_baseline_tracks_complete_local_and_separate_verified_projection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "complete.xlsx"
            projection = Path(directory) / "cloud.xlsx"
            output.write_bytes(b"full-local-history")
            projection.write_bytes(b"current-details-and-historical-rankings")
            url = "https://www.kdocs.cn/l/test"
            digest = hashlib.sha1(projection.read_bytes()).hexdigest()
            _record_cloud_baseline(output, url, digest, published_path=projection)
            self.assertTrue(_cloud_baseline_is_current(output, url, digest))
            with self.assertRaises(RuntimeError):
                _record_cloud_baseline(output, url, "0" * 40, published_path=projection)
            output.write_bytes(b"updated-complete-history")
            self.assertFalse(_cloud_baseline_is_current(output, url, digest))

    def test_cloud_points_day_is_imported_without_dropping_later_sheet(self) -> None:
        seasons = (
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()),
        )
        workbook = Workbook()
        workbook.remove(workbook.active)
        matrix = [
            ["标题", None, None, None, None, None, None, None],
            [
                "战网ID", "2群-车01-09/04-20:30", "4群-车01-09/04-21:30",
                "总分", "分数排名", "参与局数", "局数排名", "场均分",
            ],
            ["甲#1", 8, "1(5)", 13, 1, 2, 1, 8],
        ]

        changed, imported = _sync_points_daily_from_cloud(
            workbook, {"S3(9.4)": matrix}, seasons
        )

        self.assertTrue(changed)
        self.assertEqual(imported, ["S3(9.4)"])
        self.assertIn("S3(9.4)", workbook.sheetnames)
        self.assertEqual(_daily_sheet_totals(workbook["S3(9.4)"])["甲#1"].points, 13)
        workbook.close()

    def test_loads_fixed_historical_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.csv"
            path.write_text(
                "赛季,截止日期,战网ID,积分,局数,场均积分合计,场均局数\n"
                "S3,2026-08-30,小鹿#1234,100,20,80,15\n",
                encoding="utf-8-sig",
            )

            result = load_historical_baseline(path)

        self.assertEqual(result, {"S3": {"小鹿#1234": PointTotals(100, 20, 80, 15)}})


class LegacyWorkbookTest(unittest.TestCase):
    def test_legacy_group_cache_requires_unchanged_season_config(self) -> None:
        seasons = (
            Season(
                "S3",
                date(2026, 8, 3),
                date(2026, 9, 15),
                date(2026, 8, 31),
                ("S3(8.3-8.30)",),
            ),
        )
        cached_groups = {"S3": ["S3(8.3-8.30)", "历史过程表"]}
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "published.state.json"
            _write_legacy_state(
                state_path,
                "0" * 40,
                legacy_groups=cached_groups,
                seasons=seasons,
            )
            state = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(state["season_signature"], _season_signature(seasons))
        self.assertEqual(_cached_legacy_groups(state, seasons), cached_groups)

        # Each of these fields changes sheet classification or ordering.  The
        # source workbook hash alone cannot safely validate the old grouping.
        variants = (
            Season("S3", date(2026, 8, 4), date(2026, 9, 15), date(2026, 8, 31), ("S3(8.3-8.30)",)),
            Season("S3", date(2026, 8, 3), date(2026, 9, 16), date(2026, 8, 31), ("S3(8.3-8.30)",)),
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 9, 1), ("S3(8.3-8.30)",)),
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ("重新映射的历史表",)),
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ("S3(8.3-8.30)",), True),
        )
        for changed in variants:
            with self.subTest(changed=changed):
                self.assertIsNone(_cached_legacy_groups(state, (changed,)))

    def test_legacy_scores_reuse_current_source_and_return_independent_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "旧积分"
            sheet.append(["title", None, None, None])
            sheet.append(["用户", 1, 2, "总分"])
            sheet.append(["小鹿", 8, 6, 14])
            workbook.save(path)
            workbook.close()
            season = Season(
                "S1",
                date(2026, 6, 15),
                date(2026, 6, 30),
                date(2026, 7, 1),
                ("旧积分",),
            )

            first = load_legacy_scores(path, (season,))
            first["S1"]["小鹿"].points = 999
            with patch(
                "wechat_group_stats.online_points.load_workbook",
                side_effect=AssertionError("unchanged legacy workbook should come from cache"),
            ):
                second = load_legacy_scores(path, (season,))

        self.assertEqual(second["S1"]["小鹿"].points, 14)

    def test_legacy_scores_invalidate_cache_when_source_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "旧积分"
            sheet.append(["title", None, None, None])
            sheet.append(["用户", 1, 2, "总分"])
            sheet.append(["小鹿", 8, 6, 14])
            workbook.save(path)
            workbook.close()
            season = Season(
                "S1",
                date(2026, 6, 15),
                date(2026, 6, 30),
                date(2026, 7, 1),
                ("旧积分",),
            )
            self.assertEqual(load_legacy_scores(path, (season,))["S1"]["小鹿"].points, 14)

            workbook = load_workbook(path)
            workbook["旧积分"]["B3"] = 7
            workbook.save(path)
            workbook.close()

            refreshed = load_legacy_scores(path, (season,))

        self.assertEqual(refreshed["S1"]["小鹿"].points, 13)

    def test_cross_workbook_copy_registers_styles_merges_and_conditional_formatting(self) -> None:
        seasons = (
            Season(
                "S3",
                date(2026, 8, 3),
                date(2026, 9, 15),
                date(2026, 8, 31),
                (),
            ),
        )
        source_book = Workbook()
        source_book.remove(source_book.active)
        source = _replace_daily_sheet(
            source_book,
            "S3(8.31)",
            ["战网ID", "车01", "总分", "分数排名", "参与局数", "局数排名", "场均分"],
            [["小鹿#1234", 8, 8, 1, 1, 1, 8.0]],
            seasons,
        )
        target_book = Workbook()
        target_book.remove(target_book.active)

        copied = _copy_worksheet(source, target_book, "S3(8.31)")

        self.assertIn("A1:G1", {str(item) for item in copied.merged_cells.ranges})
        self.assertEqual(copied["A1"].fill.fgColor.rgb, source["A1"].fill.fgColor.rgb)
        self.assertEqual(
            {str(item.sqref) for item in copied.conditional_formatting},
            {str(item.sqref) for item in source.conditional_formatting},
        )
        with tempfile.TemporaryDirectory() as directory:
            target_book.save(Path(directory) / "copied.xlsx")
        source_book.close()
        target_book.close()

    def test_source_refresh_never_overwrites_generated_automatic_day(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy_path = root / "legacy.xlsx"
            output_path = root / "published.xlsx"
            legacy = Workbook()
            legacy.active.title = "S3(8.31)"
            legacy["S3(8.31)"]["A1"] = "旧临时格式"
            legacy.create_sheet("S3(8.3-8.30)")["A1"] = "历史过程数据"
            legacy.save(legacy_path)
            legacy.close()

            previous = Workbook()
            previous.active.title = "S3(8.31)"
            previous["S3(8.31)"]["A1"] = "我们的新格式"
            previous.save(output_path)
            previous.close()
            seasons = (
                Season(
                    "S3",
                    date(2026, 8, 3),
                    date(2026, 9, 15),
                    date(2026, 8, 31),
                    ("S3(8.3-8.30)",),
                ),
            )

            workbook, changed, _, legacy_groups = _prepare_persistent_workbook(
                output_path,
                legacy_path,
                seasons,
            )
            try:
                self.assertTrue(changed)
                self.assertEqual(workbook["S3(8.31)"]["A1"].value, "我们的新格式")
                self.assertEqual(workbook["S3(8.3-8.30)"]["A1"].value, "历史过程数据")
                self.assertNotIn("S3(8.31)", legacy_groups["S3"])
            finally:
                workbook.close()

    def test_reads_game_cells_before_total_column(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "旧积分"
            sheet.append(["title", None, None, None, None])
            sheet.append(["用户", 1, 2, "总分", "分数排名"])
            sheet.append(["小鹿", 8, 6, 14, 1])
            sheet.append(["空玩家", None, None, 0, None])
            workbook.save(path)
            workbook.close()
            season = Season(
                "S1",
                date(2026, 6, 15),
                date(2026, 6, 30),
                date(2026, 7, 1),
                ("旧积分",),
            )

            result = load_legacy_scores(path, (season,))

        self.assertEqual(result["S1"]["小鹿"].points, 14)
        self.assertEqual(result["S1"]["小鹿"].games, 2)
        self.assertEqual(result["S1"]["小鹿"].average_points, 14)
        self.assertEqual(result["S1"]["小鹿"].average_games, 2)
        self.assertNotIn("空玩家", result["S1"])

    def test_legacy_numeric_overlay_is_excluded_when_personal_score_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "旧积分"
            sheet.append(["title", None, None, None])
            sheet.append(["用户", 1, 2, "总分"])
            sheet.append(["小鹿", 8, 15, 23])
            workbook.save(path)
            workbook.close()
            season = Season(
                "S1",
                date(2026, 6, 15),
                date(2026, 6, 30),
                date(2026, 7, 1),
                ("旧积分",),
            )

            score = load_legacy_scores(path, (season,))["S1"]["小鹿"]

        self.assertEqual((score.points, score.games), (23, 2))
        self.assertEqual((score.average_points, score.average_games), (8, 1))


class LeaderboardTest(unittest.TestCase):
    def test_sorts_by_games_and_uses_competition_ranks(self) -> None:
        rows = leaderboard_rows(
            {
                "A#1": PointTotals(20, 10, 20, 10),
                "B#2": PointTotals(20, 12, 20, 12),
                "C#3": PointTotals(10, 12, 10, 12),
            }
        )

        self.assertEqual([row[1] for row in rows], ["B#2", "C#3", "A#1"])
        self.assertEqual([row[3] for row in rows], [1, 3, 1])
        self.assertEqual([row[5] for row in rows], [1, 1, 3])
        self.assertEqual(rows[0][6], 1.67)

    def test_game_adjustments_do_not_change_points_or_average_or_raw_totals(self) -> None:
        raw = {
            "A#1": PointTotals(80, 10, 80, 10),
            "B#2": PointTotals(72, 9, 72, 9),
        }
        adjustments = {"a#1": -10, "B#2": 10, "C#3": -2}
        adjusted = apply_game_adjustments(raw, adjustments)
        rows = leaderboard_rows(adjusted)

        self.assertEqual(raw["A#1"].games, 10)
        self.assertEqual(adjusted["A#1"], PointTotals(80, 0, 80, 10))
        self.assertEqual(adjusted["B#2"], PointTotals(72, 19, 72, 9))
        self.assertEqual(adjusted["C#3"], PointTotals(0, -2, 0, 0))
        self.assertEqual([row[1] for row in rows], ["B#2", "A#1", "C#3"])
        self.assertIsNone(rows[0][6])  # +10 cannot qualify 9 real games for an average.
        self.assertEqual(rows[1][6], 8.0)  # -10 does not remove the real-game average.
        self.assertEqual(apply_game_adjustments(raw, adjustments), adjusted)

    def test_total_column_hidden_survives_save_and_existing_sheet_refresh(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["title"])
        sheet.append(["战网ID", "总分", "参与局数"])
        sheet.append(["A#1", 80, 10])
        self.assertTrue(_hide_leaderboard_total_column(sheet))
        self.assertFalse(_hide_leaderboard_total_column(sheet))
        self.assertFalse(sheet.column_dimensions["C"].hidden)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hidden.xlsx"
            workbook.save(path)
            restored = load_workbook(path)
            try:
                self.assertTrue(restored.active.column_dimensions["B"].hidden)
                self.assertEqual(restored.active["B3"].value, 80)
            finally:
                restored.close()

    def test_daily_sheet_is_reused_for_leaderboard_totals(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "S3（8.31）"
        sheet.append(["战网ID/群昵称", 1, 2, "局数", "积分"])
        sheet.append(["小鹿#1234", 8, 6, 2, 14])

        self.assertEqual(
            _daily_sheet_totals(sheet),
            {"小鹿#1234": PointTotals(14, 2, 14, 2)},
        )

    def test_overlay_points_are_included_in_daily_and_leaderboard_average(self) -> None:
        normal = "2群-车01_09-01_20-30"
        overlay = "4群-车01_09-01_20-30"
        points_table = {
            "columns": ["群昵称", normal, overlay, "局数", "合计"],
            "rows": [
                {
                    "群昵称": "小鹿#1234",
                    "member_username": "wxid_deer",
                    normal: 8,
                    overlay: 15,
                    "局数": 2,
                    "合计": 23,
                }
            ],
        }
        rank_table = {
            "columns": ["群昵称", normal, overlay, "局数", "平均名次"],
            "rows": [
                {
                    "群昵称": "小鹿#1234",
                    "member_username": "wxid_deer",
                    normal: 1,
                    overlay: 5,
                    "局数": 2,
                    "平均名次": 1,
                }
            ],
        }

        headers, rows, overlay_indexes = daily_rows(
            points_table,
            rank_table=rank_table,
            ordinary_game_columns={normal},
        )
        leaderboard = leaderboard_rows(
            {"小鹿#1234": PointTotals(95, 11, 84, 11)}
        )

        self.assertEqual(headers[-5:], ["总分", "分数排名", "参与局数", "局数排名", "场均分"])
        self.assertEqual(headers[1:3], ["2群-车01-09/01-20:30", "4群-车01-09/01-20:30"])
        self.assertEqual(rows[0][1:3], [8, "4(15)"])
        self.assertEqual(rows[0][-5:], [23, 1, 2, 1, 6.0])
        self.assertEqual(overlay_indexes, {1})
        self.assertEqual(leaderboard[0][-1], 7.64)

        seasons = (
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()),
        )
        workbook = Workbook()
        sheet = _replace_daily_sheet(
            workbook, "S3(9.1)", headers, rows, seasons, overlay_indexes
        )
        self.assertEqual(sheet.column_dimensions["B"].width, 2)
        self.assertEqual(sheet.column_dimensions["C"].width, 5)
        self.assertEqual(sheet["B2"].alignment.textRotation, 90)
        self.assertEqual(sheet["C2"].alignment.textRotation, 90)
        self.assertEqual(sheet["A2"].alignment.textRotation, 0)
        self.assertEqual(sheet.row_dimensions[2].height, 40)
        self.assertEqual(sheet["B2"].alignment.vertical, "top")
        self.assertEqual(sheet["C2"].alignment.vertical, "top")
        self.assertEqual(_daily_sheet_totals(sheet), {"小鹿#1234": PointTotals(23, 2, 12, 2)})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "daily.xlsx"
            workbook.save(path)
            restored = load_workbook(path)
            try:
                daily = restored["S3(9.1)"]
                self.assertEqual([daily["B2"].value, daily["C2"].value], headers[1:3])
                self.assertEqual(daily.column_dimensions["B"].width, 2)
                self.assertEqual(daily.column_dimensions["C"].width, 5)
                self.assertEqual(daily["B2"].alignment.textRotation, 90)
                self.assertEqual(daily["B2"].alignment.vertical, "top")
                self.assertEqual(daily.row_dimensions[2].height, 40)
                self.assertEqual(_daily_sheet_totals(daily), {"小鹿#1234": PointTotals(23, 2, 12, 2)})
            finally:
                restored.close()

    def test_cached_daily_header_layout_updates_without_changing_values_or_widths(self) -> None:
        from openpyxl.styles import Alignment

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["title"])
        sheet.append(["战网ID", "2群-车01-09/01-20:30", "总分"])
        sheet.append(["甲#1", 8, 8])
        sheet.row_dimensions[2].height = 150
        sheet.column_dimensions["B"].width = 2
        sheet["B2"].alignment = Alignment(vertical="center", textRotation=90)
        values = list(sheet.values)

        self.assertTrue(_apply_daily_car_header_layout(sheet))
        self.assertFalse(_apply_daily_car_header_layout(sheet))
        self.assertEqual(sheet.row_dimensions[2].height, 40)
        self.assertEqual(sheet["B2"].alignment.vertical, "top")
        self.assertEqual(sheet.column_dimensions["B"].width, 2)
        self.assertEqual(list(sheet.values), values)

    def test_daily_sheet_readback_preserves_car_names_and_legacy_numbers(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["title"])
        sheet.append(["战网ID", "2群-车01_09-01_20-30", "4群-车01-09-01-20:30", 3, "总分"])
        sheet.append(["甲#1", 8, 7, 6, 21])
        headers, rows, _ = _daily_values_from_sheet(sheet)
        self.assertEqual(headers[1:4], ["2群-车01-09/01-20:30", "4群-车01-09/01-20:30", 3])
        self.assertEqual(rows[0][1:4], [8, 7, 6])

    def test_daily_sheet_totals_use_overlay_personal_score_in_average(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["战网ID", 1, 2, "总分", "分数排名", "参与局数", "局数排名", "场均分"])
        sheet.append(["小鹿#1234", 8, "8(15)", 23, 1, 2, 1, 8.0])

        self.assertEqual(
            _daily_sheet_totals(sheet),
            {"小鹿#1234": PointTotals(23, 2, 16, 2)},
        )

    def test_doubles_total_above_36_is_not_misread_as_weekend_overlay(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["【炉石萌友小酒馆】双打积分表S3（9月19日）"])
        sheet.append(
            ["战网ID", "3群-车01-09/19-20:00", "总分", "分数排名", "参与局数", "局数排名", "场均分"]
        )
        for battle_id, score in zip(
            (f"玩家{index}#{index}" for index in range(1, 9)),
            (8, 8, 6, 6, 4, 4, 2, 2),
            strict=True,
        ):
            sheet.append([battle_id, score, score, 1, 1, 1, score])

        totals = _daily_sheet_totals(sheet)

        self.assertEqual(totals["玩家1#1"], PointTotals(8, 1, 8, 1))
        self.assertEqual(totals["玩家8#8"], PointTotals(2, 1, 2, 1))

    def test_season_rebuild_includes_overlay_games_from_other_days_in_average(self) -> None:
        seasons = (
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()),
        )
        workbook = Workbook()
        ordinary = workbook.active
        ordinary.title = "S3(9.5)"
        ordinary.append(["title"])
        ordinary.append(
            ["战网ID", "2群-车01-09/05-20:00", "总分", "分数排名", "参与局数", "局数排名", "场均分"]
        )
        ordinary.append(["小鹿#1234", 8, 8, 1, 1, 1, 8.0])

        overlay = workbook.create_sheet("S3(9.6)")
        overlay.append(["title"])
        overlay.append(
            ["战网ID", "2群-车01-09/06-20:00", "总分", "分数排名", "参与局数", "局数排名", "场均分"]
        )
        overlay.append(["小鹿#1234", "8(15)", 15, 1, 1, 1, 15.0])

        totals = _season_daily_totals(workbook, seasons[0], seasons)

        self.assertEqual(totals, {"小鹿#1234": PointTotals(23, 2, 16, 2)})

    def test_manual_overlay_sheet_is_enriched_even_when_one_player_is_missing(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["title", None, None])
        sheet.append(["战网ID", 1, "总分"])
        sheet.append(["甲#1", 13, 13])
        sheet.append(["乙#2", 13, 13])
        sheet.append(["丙#3", 5, 5])
        record = {
            "甲1": (8, 13),
            "乙2": (5, 13),
            "丙3": (3, 5),
            "缺席4": (2, 5),
        }

        _, rows, overlay_indexes = _daily_values_from_sheet(sheet, [record])

        self.assertEqual(overlay_indexes, {0})
        self.assertEqual({row[0]: row[1] for row in rows}, {"甲#1": "8(13)", "乙#2": "5(13)", "丙#3": "3(5)"})

    def test_sheet_order_groups_each_season_newest_first(self) -> None:
        seasons = (
            Season("S1", date(2026, 6, 15), date(2026, 6, 30), date(2026, 7, 1), ()),
            Season("S2", date(2026, 7, 10), date(2026, 7, 30), date(2026, 7, 31), ()),
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()),
        )
        workbook = Workbook()
        workbook.active.title = "S1排行榜"
        for name in ["S3(8.31)", "S2排行榜", "S3排行榜", "S3(9.1)", "过程记录"]:
            workbook.create_sheet(name)

        _reorder_generated_sheets(workbook, seasons, {})

        self.assertEqual(
            workbook.sheetnames,
            ["S3排行榜", "S3(9.1)", "S3(8.31)", "S2排行榜", "S1排行榜", "过程记录"],
        )
        self.assertEqual(_sheet_day("S3(9.1)", seasons), date(2026, 9, 1))

    def test_sheet_name_parentheses_are_normalized_without_touching_cells(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "S3（8.31）"
        sheet["A1"] = "原数据"
        style = sheet["A1"]._style

        _normalize_sheet_names(workbook)

        self.assertEqual(workbook.sheetnames, ["S3(8.31)"])
        self.assertEqual(workbook["S3(8.31)"]["A1"].value, "原数据")
        self.assertEqual(workbook["S3(8.31)"]["A1"]._style, style)

    def test_daily_sheet_uses_base_fills_grid_and_two_character_game_columns(self) -> None:
        seasons = (
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()),
        )
        workbook = Workbook()
        workbook.remove(workbook.active)
        sheet = _replace_daily_sheet(
            workbook,
            "S3（8.31）",
            ["战网ID", "车01", "总分", "分数排名", "参与局数", "局数排名", "场均分"],
            [["小鹿#1234", 8, 8, 1, 1, 1, 8.0]],
            seasons,
        )

        self.assertEqual(
            [sheet.cell(3, column).fill.fgColor.rgb[-6:] for column in range(3, 8)],
            ["ED7D31", "9DC3E6", "FFE699", "FFE699", "FCFCFF"],
        )
        self.assertEqual(sheet.column_dimensions["B"].width, 2)
        self.assertEqual(sheet.column_dimensions["A"].width, 20)
        for column in range(2, 8):
            border = sheet.cell(3, column).border
            self.assertEqual(
                [border.left.style, border.right.style, border.top.style, border.bottom.style],
                ["thin", "thin", "thin", "thin"],
            )

    def test_overlay_game_column_uses_five_character_width(self) -> None:
        seasons = (
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()),
        )
        workbook = Workbook()
        workbook.remove(workbook.active)

        sheet = _replace_daily_sheet(
            workbook,
            "S3(8.31)",
            ["战网ID", "普通车", "叠加车", "总分", "分数排名", "参与局数", "局数排名", "场均分"],
            [["小鹿#1234", 8, "8(15)", 23, 1, 2, 1, 8.0]],
            seasons,
            {1},
        )

        self.assertEqual(sheet.column_dimensions["B"].width, 2)
        self.assertEqual(sheet.column_dimensions["C"].width, 5)

    def test_daily_summary_uses_updated_example_conditional_color_scales(self) -> None:
        seasons = (
            Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()),
        )
        workbook = Workbook()
        workbook.remove(workbook.active)
        sheet = _replace_daily_sheet(
            workbook,
            "S3（8.31）",
            ["战网ID", "车01", "总分", "分数排名", "参与局数", "局数排名", "场均分"],
            [["小鹿#1234", 8, 8, 1, 1, 1, 8.0]],
            seasons,
        )

        rules = {
            str(item.sqref): item.rules[0].colorScale
            for item in sheet.conditional_formatting
        }
        self.assertEqual(
            set(rules),
            {
                "C1:C1048576",
                "D1:D1048576",
                "E1:E1048576",
                "F1:F1048576",
                "G1:G1048576",
            },
        )
        self.assertEqual(
            [(item.type, item.val) for item in rules["C1:C1048576"].cfvo],
            [("min", None), ("percentile", 50.0), ("max", None)],
        )
        self.assertEqual(rules["C1:C1048576"].color[0].theme, 0)
        self.assertEqual(rules["C1:C1048576"].color[1].theme, 5)
        self.assertAlmostEqual(rules["C1:C1048576"].color[1].tint, 0.3999755851924192)
        self.assertEqual(rules["C1:C1048576"].color[2].theme, 5)
        self.assertEqual(rules["D1:D1048576"].color[0].theme, 5)
        self.assertEqual(rules["D1:D1048576"].color[2].theme, 0)
        self.assertEqual(rules["E1:E1048576"].color[1].theme, 8)
        self.assertEqual(rules["F1:F1048576"].color[0].theme, 8)
        self.assertEqual(rules["F1:F1048576"].color[2].theme, 0)
        self.assertEqual(rules["G1:G1048576"].color[0].rgb, "FFFCFCFF")
        self.assertEqual(rules["G1:G1048576"].color[1].rgb, "FF63BE7B")

    def test_summary_headers_use_requested_scale_endpoints(self) -> None:
        workbook = Workbook()
        sheet = _replace_sheet(
            workbook,
            "S3排行榜",
            "title",
            ["排名", "战网ID", "总分", "分数排名", "参与局数", "局数排名", "场均分"],
            [[1, "小鹿#1234", 8, 1, 1, 1, 8.0]],
            leaderboard=True,
        )

        self.assertEqual(sheet.column_dimensions["B"].width, 20)
        self.assertTrue(sheet.column_dimensions["C"].hidden)
        self.assertEqual(sheet["C2"].fill.fgColor.theme, 5)
        self.assertEqual(sheet["D2"].fill.fgColor.theme, 5)
        self.assertEqual(sheet["E2"].fill.fgColor.theme, 8)
        self.assertEqual(sheet["F2"].fill.fgColor.theme, 8)
        self.assertEqual(sheet["G2"].fill.fgColor.rgb, "FF63BE7B")


class GameAdjustmentsConfigTest(unittest.TestCase):
    seasons = (
        Season("S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()),
        Season("S4", date(2026, 10, 1), date(2026, 10, 31), date(2026, 10, 1), ()),
    )

    def test_signed_values_fullwidth_hash_and_season_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adjustments.csv"
            path.write_text(
                "ID,赛季,局数\nA＃123,s3,+10\na#123,S3,-3\nA#123,S4,-10\n,,\n",
                encoding="utf-8-sig",
            )
            result = load_game_adjustments(path, self.seasons)
        self.assertEqual(result, {"S3": {"A#123": 7}, "S4": {"A#123": -10}})

    def test_rejects_invalid_rows_with_line_number(self) -> None:
        for row in ("A,S3,+10", "A#1,S9,+10", "A#1,S3,1.5", ",,+10", "A#1,S3,"):
            with self.subTest(row=row), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "adjustments.csv"
                path.write_text("ID,赛季,局数\n" + row + "\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "第 2 行"):
                    load_game_adjustments(path, self.seasons)

    def test_empty_header_only_config_has_no_effect(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "adjustments.csv"
            path.write_text("ID,赛季,局数\n", encoding="utf-8-sig")
            self.assertEqual(load_game_adjustments(path, self.seasons), {})

    def test_local_publish_reloads_adjustments_without_new_messages_or_double_counting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "messages.db"
            connection = sqlite3.connect(database)
            connection.executescript(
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
            connection.close()
            texts = {
                "seasons.csv": (
                    "赛季,开始日期,结束日期,自动统计开始日期,历史积分工作表,封档\n"
                    "S3,2026-08-03,2026-09-15,2026-08-31,,否\n"
                ),
                "rooms.csv": "群名,简称,房间ID\n测试群,2,test@chatroom\n",
                "aliases.csv": "模板中ID,群昵称ID,战网ID\n",
                "history.csv": "历史ID,确认战网ID\n甲,A#1\n",
                "adjustments.csv": "ID,赛季,局数\nA#1,S3,+10\nB#2,S3,-10\n",
                "baseline.csv": (
                    "赛季,战网ID,积分,局数,场均积分合计,场均局数\n"
                    "S3,A#1,80,10,80,10\nS3,B#2,100,12,60,10\n"
                ),
                "online.json": json.dumps({
                    "url": "https://example.invalid/not-used-local-only",
                    "output": str(root / "output.xlsx"),
                }),
            }
            for name, content in texts.items():
                (root / name).write_text(content, encoding="utf-8-sig")
            legacy = Workbook()
            legacy.active.title = "原始过程表"
            legacy.active["A1"] = "保留内容"
            legacy.create_sheet("历史ID待确认")["A1"] = "旧版本的历史待确认表"
            legacy.save(root / "legacy.xlsx")
            legacy.close()
            args = parser().parse_args([
                "--date", "2026-09-01", "--local-only",
                "--database", str(database),
                "--seasons", str(root / "seasons.csv"),
                "--rooms", str(root / "rooms.csv"),
                "--aliases", str(root / "aliases.csv"),
                "--game-adjustments", str(root / "adjustments.csv"),
                "--historical-baseline", str(root / "baseline.csv"),
                "--history-confirmations", str(root / "history.csv"),
                "--legacy-workbook", str(root / "legacy.xlsx"),
                "--online-config", str(root / "online.json"),
            ])
            captured_performance = {}
            with contextlib.redirect_stdout(io.StringIO()):
                first = run(args, performance_result_callback=lambda season, values: (
                    captured_performance.update({season.name: values})
                ))
                second = run(args)
            self.assertEqual(captured_performance["S3"]["A#1"].games, 10)
            self.assertEqual(captured_performance["S3"]["B#2"].games, 12)
            self.assertFalse(captured_performance["S3"]["A#1"].complete)
            self.assertTrue(first["changed"])
            self.assertFalse(second["changed"])
            self.assertNotIn("历史ID待确认", first["sheets"])
            self.assertNotIn("历史ID待确认", second["sheets"])
            checked = load_workbook(root / "output.xlsx")
            try:
                ranking = checked["S3排行榜"]
                self.assertEqual(ranking["B4"].value, "A#1")
                self.assertEqual(ranking["E4"].value, 20)
                self.assertEqual(ranking["G4"].value, 8)
                self.assertEqual(ranking["E5"].value, 2)
                self.assertTrue(ranking.column_dimensions["C"].hidden)
                self.assertIn("S3(8.31)", checked.sheetnames)
                self.assertEqual(checked["S3(9.1)"].max_row, 2)
                self.assertFalse(checked["S3(9.1)"].column_dimensions["B"].hidden)
                self.assertEqual(checked["原始过程表"]["A1"].value, "保留内容")
                self.assertNotIn("历史ID待确认", checked.sheetnames)
                # Simulate an existing output from before the publish policy.
                checked.create_sheet("历史ID待确认")["A1"] = "旧输出残留"
                checked.save(root / "output.xlsx")
            finally:
                checked.close()
            with contextlib.redirect_stdout(io.StringIO()):
                cleaned = run(args)
            self.assertTrue(cleaned["changed"])
            self.assertNotIn("历史ID待确认", cleaned["sheets"])
            self.assertEqual((root / "history.csv").read_text(encoding="utf-8-sig"), texts["history.csv"])
            source = load_workbook(root / "legacy.xlsx", read_only=True)
            try:
                self.assertIn("历史ID待确认", source.sheetnames)
            finally:
                source.close()
            (root / "adjustments.csv").write_text("ID,赛季,局数\n", encoding="utf-8-sig")
            with contextlib.redirect_stdout(io.StringIO()):
                third = run(args)
            self.assertTrue(third["changed"])
            checked = load_workbook(root / "output.xlsx")
            try:
                self.assertEqual(checked["S3排行榜"]["B4"].value, "B#2")
                self.assertEqual(checked["S3排行榜"]["E4"].value, 12)
                self.assertEqual(checked["S3排行榜"]["G4"].value, 6)
            finally:
                checked.close()

    def test_verification_rejects_historical_pending_sheet_before_upload(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "publish.xlsx"
            workbook = Workbook()
            workbook.active.title = "S3排行榜"
            workbook.active["A1"] = "title"
            workbook.create_sheet("历史ID待确认")["A1"] = "不应上传"
            workbook.save(path)
            workbook.close()
            with self.assertRaisesRegex(RuntimeError, "不得包含"):
                _verify_workbook(path, ["S3排行榜"])

    def test_verification_rejects_formula_error_in_generated_sheet(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "publish.xlsx"
            workbook = Workbook()
            workbook.active.title = "S3排行榜"
            workbook.active["A1"] = "title"
            workbook.active["B2"] = "#REF!"
            workbook.save(path)
            workbook.close()
            with self.assertRaisesRegex(RuntimeError, "B2"):
                _verify_workbook(path, ["S3排行榜"])


if __name__ == "__main__":
    unittest.main()
