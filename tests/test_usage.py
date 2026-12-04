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
from singlepane.accounts import usage  # noqa: E402
from singlepane.settings.config import Pool  # noqa: E402

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)
SUB = "You are currently using your subscription to power your Claude Code usage\n\n"

# the reply a Codex account gives past its plan window: both windows filled in, credits still drawing
LIVE_PAST_PLAN = {"ordinaryUsageAllowed": False, "rateLimits": {
    "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1796370300},
    "secondary": {"usedPercent": 58, "windowDurationMins": 10080, "resetsAt": 1796839200},
    "rateLimitReachedType": "primary", "spendControlReached": False, "credits": {"hasCredits": True}}}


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
        text = (SUB + "Current session: 0% used\n"
                "Current week (all models): 51% used · resets Nov 21, 9pm (UTC)\n")
        five, week = usage.parse_claude_usage(text, NOW)
        self.assertEqual((five.used_pct, five.resets_at), (0, None))
        self.assertEqual(week.resets_at, datetime(2026, 11, 21, 21, 0, tzinfo=timezone.utc))

    def test_reset_in_january_seen_in_december_is_next_year(self):
        december = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        _, week = usage.parse_claude_usage(
            SUB + "Current session: 1% used\nCurrent week (all models): 5% used · resets Jan 2, 9am (UTC)\n", december)
        self.assertEqual(week.resets_at, datetime(2027, 1, 2, 9, 0, tzinfo=timezone.utc))

    def test_missing_line_or_foreign_zone_is_an_error(self):
        with self.assertRaises(usage.UsageError):
            usage.parse_claude_usage(SUB + "Current session: 1% used\n", NOW)
        with self.assertRaises(usage.UsageError):
            usage.parse_claude_usage(SUB + "Current session: 1% used · resets Nov 15, 4pm (CET)\n"
                                     "Current week (all models): 2% used\n", NOW)


    def test_anything_but_the_subscription_closes_the_pool(self):
        # extra usage or API billing costs money: the harness never runs on it
        for head in ("", "You are currently using extra usage to power your Claude Code usage\n\n"):
            with self.subTest(head=head), self.assertRaises(usage.UsageError) as caught:
                usage.parse_claude_usage(head + "Current session: 1% used\nCurrent week (all models): 2% used\n", NOW)
            self.assertIn("subscription", str(caught.exception))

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
        print(json.dumps({{"id": msg["id"], "result": json.loads({json.dumps(json.dumps(reply))})}}), flush=True)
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

    def test_past_the_plan_limit_the_windows_and_the_credit_state_are_returned(self):
        five, week = windows = usage.codex_usage(self.fake_codex(LIVE_PAST_PLAN))
        self.assertEqual((five.used_pct, week.used_pct), (100, 58))
        self.assertEqual(five.resets_at, datetime.fromtimestamp(1796370300, timezone.utc))
        self.assertEqual(week.resets_at, datetime.fromtimestamp(1796839200, timezone.utc))
        self.assertEqual(windows.credits, usage.Credits(ordinary_allowed=False, reached_type="primary",
                                                       spend_control_reached=False, has_credits=True))

    def test_a_reply_inside_the_plan_has_no_out_of_plan_state(self):
        windows = usage.codex_usage(self.fake_codex({"ordinaryUsageAllowed": True, "rateLimits": {
            "primary": {"usedPercent": 3, "resetsAt": None}, "secondary": {"usedPercent": 4, "resetsAt": None},
            "rateLimitReachedType": None, "spendControlReached": False, "credits": {"hasCredits": True}}}))
        self.assertFalse(windows.credits.out_of_plan)

    def test_read_pool_carries_the_pools_credits_setting(self):
        for value in ("deny", "allow"):
            pool = Pool("codex", "codex", self.fake_codex(LIVE_PAST_PLAN), credits=value)
            self.assertEqual(usage.read_pool(pool, NOW).policy, value)

    def test_reply_without_limits_is_an_error(self):
        with self.assertRaises(usage.UsageError):
            usage.codex_usage(self.fake_codex({"rateLimits": None}))


if __name__ == "__main__":
    unittest.main()
