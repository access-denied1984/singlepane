#!/usr/bin/env python3
"""The budget governor: which pool may take the next turn, and why not."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.governor import Limits, choose, verdict  # noqa: E402
from agent_harness.usage import Window  # noqa: E402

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

    def test_week_ahead_of_pace_closes(self):
        # 1 day of 7 elapsed: pace 14%, +10 buffer -> 24% allowed
        ok, reason = verdict(Window(0, None), week(30, 6), NOW, LIMITS)
        self.assertFalse(ok)
        self.assertIn("pace", reason)
        self.assertTrue(verdict(Window(0, None), week(20, 6), NOW, LIMITS)[0])

    def test_week_near_its_cap_closes_even_late_in_the_week(self):
        ok, reason = verdict(Window(0, None), week(98, 0.05), NOW, LIMITS)
        self.assertFalse(ok)
        self.assertIn("week", reason)

    def test_week_without_reset_time_uses_only_the_cap(self):
        self.assertTrue(verdict(Window(0, None), Window(50, None), NOW, LIMITS)[0])
        self.assertFalse(verdict(Window(0, None), Window(96, None), NOW, LIMITS)[0])


class Choose(unittest.TestCase):
    def test_takes_the_first_open_candidate_in_tier_order(self):
        usage = {"claude-work": (Window(90, None), week(10, 6)),
                 "claude-personal": (Window(5, None), week(10, 6)),
                 "codex": (Window(0, None), week(10, 6))}
        candidates = [("claude-work", "opus"), ("claude-personal", "opus"), ("codex", "sol")]
        self.assertEqual(choose(candidates, usage, NOW, LIMITS), ("claude-personal", "opus"))

    def test_prefers_another_family_when_asked(self):
        usage = {p: (Window(0, None), week(5, 6)) for p in ("claude-work", "codex")}
        candidates = [("claude-work", "opus"), ("codex", "sol")]
        self.assertEqual(choose(candidates, usage, NOW, LIMITS, avoid_client="claude",
                                clients={"claude-work": "claude", "codex": "codex"}), ("codex", "sol"))

    def test_falls_back_to_the_same_family_when_the_other_is_closed(self):
        usage = {"claude-work": (Window(0, None), week(5, 6)), "codex": (Window(0, None), week(99, 6))}
        candidates = [("claude-work", "opus"), ("codex", "sol")]
        self.assertEqual(choose(candidates, usage, NOW, LIMITS, avoid_client="claude",
                                clients={"claude-work": "claude", "codex": "codex"}), ("claude-work", "opus"))

    def test_none_when_every_pool_is_closed_or_unknown(self):
        usage = {"claude-work": (Window(99, None), week(5, 6))}
        self.assertIsNone(choose([("claude-work", "opus"), ("codex", "sol")], usage, NOW, LIMITS))


if __name__ == "__main__":
    unittest.main()
