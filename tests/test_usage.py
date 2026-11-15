#!/usr/bin/env python3
"""Reading subscription limits: Claude Code `/usage` text and the Codex app-server JSON-RPC reply."""
import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import usage  # noqa: E402

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)


class ClaudeUsageText(unittest.TestCase):
    def test_session_and_week_with_resets(self):
        text = ("You are currently using your subscription to power your Claude Code usage\n\n"
                "Current session: 6% used · resets Nov 15, 4:39pm (UTC)\n"
                "Current week (all models): 98% used · resets Nov 15, 2:59pm (UTC)\n"
                "Current week (Fable): 0% used · resets Nov 15, 3pm (UTC)\n")
        five, week = usage.parse_claude_usage(text, NOW)
        self.assertEqual(five.used_pct, 6)
        self.assertEqual(five.resets_at, datetime(2026, 11, 15, 16, 39, tzinfo=timezone.utc))
        self.assertEqual(week.used_pct, 98)
        self.assertEqual(week.resets_at, datetime(2026, 11, 15, 14, 59, tzinfo=timezone.utc))

    def test_window_without_reset_and_hour_without_minutes(self):
        text = ("Current session: 0% used\n"
                "Current week (all models): 51% used · resets Nov 21, 9pm (UTC)\n")
        five, week = usage.parse_claude_usage(text, NOW)
        self.assertEqual((five.used_pct, five.resets_at), (0, None))
        self.assertEqual(week.resets_at, datetime(2026, 11, 21, 21, 0, tzinfo=timezone.utc))

    def test_reset_in_january_seen_in_december_is_next_year(self):
        december = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        _, week = usage.parse_claude_usage(
            "Current session: 1% used\nCurrent week (all models): 5% used · resets Jan 2, 9am (UTC)\n", december)
        self.assertEqual(week.resets_at, datetime(2027, 1, 2, 9, 0, tzinfo=timezone.utc))

    def test_missing_line_or_foreign_zone_is_an_error(self):
        with self.assertRaises(usage.UsageError):
            usage.parse_claude_usage("Current session: 1% used\n", NOW)
        with self.assertRaises(usage.UsageError):
            usage.parse_claude_usage("Current session: 1% used · resets Nov 15, 4pm (CET)\n"
                                     "Current week (all models): 2% used\n", NOW)


class CodexRateLimits(unittest.TestCase):
    def fake_codex(self, reply):
        """An executable that answers `app-server` like Codex: initialize, then account/rateLimits/read."""
        folder = Path(tempfile.mkdtemp(prefix="fake-codex-"))
        self.addCleanup(lambda: [p.unlink() for p in folder.iterdir()] and folder.rmdir())
        script = folder / "codex"
        script.write_text(f"""#!{sys.executable}
import json, sys
assert sys.argv[1:] == ["app-server"], sys.argv
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({{"method": "remoteControl/status/changed", "params": {{}}}}), flush=True)
        print(json.dumps({{"id": msg["id"], "result": {{}}}}), flush=True)
    elif msg.get("method") == "account/rateLimits/read":
        print(json.dumps({{"id": msg["id"], "result": {json.dumps(reply)}}}), flush=True)
        break
""")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        return str(script)

    def test_reads_primary_and_secondary_windows(self):
        binary = self.fake_codex({"rateLimits": {
            "primary": {"usedPercent": 38, "windowDurationMins": 300, "resetsAt": 1794594174},
            "secondary": {"usedPercent": 93, "windowDurationMins": 10080, "resetsAt": 1794741600}}})
        five, week = usage.codex_usage(binary)
        self.assertEqual((five.used_pct, week.used_pct), (38, 93))
        self.assertEqual(week.resets_at, datetime.fromtimestamp(1794741600, timezone.utc))

    def test_reply_without_limits_is_an_error(self):
        with self.assertRaises(usage.UsageError):
            usage.codex_usage(self.fake_codex({"rateLimits": None}))


if __name__ == "__main__":
    unittest.main()
