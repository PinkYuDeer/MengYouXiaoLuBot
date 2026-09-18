from __future__ import annotations

import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOOK_ROOT = ROOT / "lib" / "wechat-rt-hook"


class RealtimeHookSafetyTests(unittest.TestCase):
    def test_default_config_omits_nonessential_sync_hook(self) -> None:
        config = json.loads((HOOK_ROOT / "config" / "versions.json").read_text(encoding="utf-8"))
        version = config["versions"][config["defaultVersion"]]
        self.assertFalse(version["syncSink"]["enabled"])

    def test_agent_fails_closed_when_an_entry_is_already_instrumented(self) -> None:
        source = (HOOK_ROOT / "agent" / "wechat_rt_agent.js").read_text(encoding="utf-8")
        self.assertIn("error: 'hook-collision'", source)
        self.assertIn("state.verification = 'already-instrumented'", source)
        self.assertNotIn("identity verified, attaching anyway", source)

    def test_start_script_enforces_one_receiver_without_killing_another(self) -> None:
        source = (HOOK_ROOT / "start_receiver.sh").read_text(encoding="utf-8")
        self.assertIn("flock -n 9", source)
        self.assertIn('receiver.pid', source)
        self.assertNotIn("pkill -f", source)

    def test_start_script_can_run_in_foreground_under_systemd(self) -> None:
        source = (HOOK_ROOT / "start_receiver.sh").read_text(encoding="utf-8")
        self.assertIn('"${FOREGROUND:-0}" = "1"', source)
        self.assertIn('exec "$PY" -m receiver', source)

    def test_manifest_matches_every_listed_file(self) -> None:
        import hashlib

        for line in (HOOK_ROOT / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines():
            expected, relative = line.split(maxsplit=1)
            actual = hashlib.sha256((HOOK_ROOT / relative).read_bytes()).hexdigest()
            self.assertEqual(actual, expected, relative)


if __name__ == "__main__":
    unittest.main()
