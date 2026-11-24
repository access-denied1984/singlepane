#!/usr/bin/env python3
"""The budget governor: whether a pool is open, and why not."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.accounts.governor import Limits, verdict  # noqa: E402
from agent_harness.accounts.usage import Window  # noqa: E402

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
LIMITS = Limits(five_hour_max=85, weekly_max=95, weekly_buffer=10)


def week(used, days_left):
    return Window(used, NOW + timedelta(days=days_left))


class Verdict(unittest.TestCase):
    def test_open_pool(self):
        self.assertEqual(verdict(Window(10, None), week(30, 4), NOW, LIMITS), (True, "ok"))

    def test_five_hour_window_at_threshold_closes(self):
        ok, reason = verdict(Window(85, NOW + timedelta(hours=2)), week(10, 6), NOW, LIMITS)
        self.assertFalse(ok)
        self.assertIn("5h", reason)

    def test_week_ahead_of_pace_stays_open_until_its_cap(self):
        # 1 day of 7 elapsed: pace 14%, +10 buffer -> 24%. The pace only orders the pools (`pressure`), it never
        # shuts one: a pool that spends faster than an even pace still takes cards while the week has room.
        self.assertEqual(verdict(Window(0, None), week(30, 6), NOW, LIMITS), (True, "ok"))
        self.assertEqual(verdict(Window(0, None), week(94, 6), NOW, LIMITS), (True, "ok"))
        self.assertFalse(verdict(Window(0, None), week(95, 6), NOW, LIMITS)[0])

    def test_week_near_its_cap_closes_even_late_in_the_week(self):
        ok, reason = verdict(Window(0, None), week(98, 0.05), NOW, LIMITS)
        self.assertFalse(ok)
        self.assertIn("week", reason)

    def test_week_without_reset_time_uses_only_the_cap(self):
        self.assertTrue(verdict(Window(0, None), Window(50, None), NOW, LIMITS)[0])
        self.assertFalse(verdict(Window(0, None), Window(96, None), NOW, LIMITS)[0])



if __name__ == "__main__":
    unittest.main()
