from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from wechat_group_stats import captain_points, online_points
from wechat_group_stats.rooms import RoomRow


class PublishLoggingTest(unittest.TestCase):
    def test_default_cli_output_omits_json_but_keeps_captain_anomalies(self) -> None:
        for module in (online_points, captain_points):
            with self.subTest(module=module.__name__):
                result = {"date": "2026-09-01", "output": "example.xlsx", "anomalies": []}
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch("sys.argv", ["publish"]),
                    patch.object(module, "run", return_value=result),
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    module.main()
                self.assertNotIn('"date"', stdout.getvalue())
                self.assertNotIn('"anomalies"', stdout.getvalue())
                if module is captain_points:
                    self.assertIn("管理核查异常", stdout.getvalue())

    def test_json_output_is_still_available_when_explicitly_requested(self) -> None:
        for module in (online_points, captain_points):
            with self.subTest(module=module.__name__):
                result = {"date": "2026-09-01", "anomalies": []}
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch("sys.argv", ["publish", "--json"]),
                    patch.object(module, "run", return_value=result),
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    module.main()
                self.assertEqual(json.loads(stdout.getvalue().splitlines()[0]), result)

    def test_unified_summary_displays_the_actual_captain_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config" / "online.json"
            config.parent.mkdir()
            config.write_text(json.dumps({
                "url": "https://example.invalid/points",
                "output": str(root / "points.xlsx"),
                "captain_url": "https://example.invalid/captains",
                "captain_output": "online/captains.xlsx",
            }), encoding="utf-8")
            seasons = (
                online_points.Season(
                    "S3", date(2026, 8, 3), date(2026, 9, 15), date(2026, 8, 31), ()
                ),
            )
            for local_only in (False, True):
                with self.subTest(local_only=local_only):
                    arguments = [
                        "--date", "2026-09-01", "--with-captain-summary",
                        "--online-config", str(config),
                    ]
                    if local_only:
                        arguments.append("--local-only")
                    args = online_points.parser().parse_args(arguments)
                    stdout = io.StringIO()
                    with (
                        patch.object(online_points, "load_seasons", return_value=seasons),
                        patch.object(online_points, "load_game_adjustments", return_value={}),
                        patch.object(online_points, "load_room_table", return_value=(RoomRow("测试群", "2", "test@chatroom"),)),
                        patch.object(online_points, "_prepare_persistent_workbook", side_effect=RuntimeError("stop after summary")),
                        contextlib.redirect_stdout(stdout),
                        self.assertRaisesRegex(RuntimeError, "stop after summary"),
                    ):
                        online_points.run(args)
                    text = stdout.getvalue()
                    self.assertEqual(text.count("Online points publisher"), 1)
                    self.assertIn("积分本地", text)
                    self.assertIn("车夫本地", text)
                    self.assertIn(str(captain_points._load_config(config)[1]), text)
                    self.assertIn("全部车次（含待确认车）", text)
                    if local_only:
                        self.assertEqual(text.count("跳过（LocalOnly）"), 2)
                    else:
                        self.assertIn("https://example.invalid/points", text)
                        self.assertIn("https://example.invalid/captains", text)


if __name__ == "__main__":
    unittest.main()
