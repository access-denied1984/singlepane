#!/usr/bin/env python3
"""The budget governor: which pool may take the next turn, and why not."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.governor import Limits, choose, opens_at, verdict  # noqa: E402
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
    def test_ties_keep_the_tier_order(self):
        usage = {"claude-work": (Window(90, None), week(10, 6)),
                 "claude-personal": (Window(0, None), week(10, 6)),
                 "codex": (Window(0, None), week(10, 6))}
        candidates = [("claude-work", "opus"), ("claude-personal", "opus"), ("codex", "sol")]
        self.assertEqual(choose(candidates, usage, NOW, LIMITS), ("claude-personal", "opus"))

    def test_the_less_used_pool_goes_first_whatever_the_order(self):
        usage = {"claude-work": (Window(50, NOW + timedelta(hours=4)), week(5, 6)),
                 "claude-personal": (Window(10, NOW + timedelta(hours=4)), week(5, 6))}
        candidates = [("claude-work", "opus"), ("claude-personal", "opus")]
        self.assertEqual(choose(candidates, usage, NOW, LIMITS), ("claude-personal", "opus"))

    def test_a_window_about_to_reset_counts_as_nearly_empty(self):
        # its remainder burns at the reset anyway: use it first
        usage = {"claude-work": (Window(20, NOW + timedelta(hours=4, minutes=30)), Window(1, None)),
                 "claude-personal": (Window(60, NOW + timedelta(minutes=30)), Window(1, None))}
        candidates = [("claude-work", "opus"), ("claude-personal", "opus")]
        self.assertEqual(choose(candidates, usage, NOW, LIMITS), ("claude-personal", "opus"))

    def test_a_week_close_to_its_pace_weighs_more_than_a_light_five_hour_window(self):
        usage = {"claude-work": (Window(0, None), week(20, 6)),          # pace allows 24% now
                 "claude-personal": (Window(30, NOW + timedelta(hours=4)), week(2, 6))}
        candidates = [("claude-work", "opus"), ("claude-personal", "opus")]
        self.assertEqual(choose(candidates, usage, NOW, LIMITS), ("claude-personal", "opus"))

    def test_prefers_another_family_when_asked(self):
        usage = {"claude-work": (Window(0, None), week(5, 6)), "codex": (Window(40, None), week(15, 6))}
        candidates = [("claude-work", "opus"), ("codex", "sol")]   # another client first, even if busier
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


class OpensAt(unittest.TestCase):
    def test_open_pool_has_no_time(self):
        self.assertIsNone(opens_at(Window(10, None), week(30, 4), NOW, LIMITS))

    def test_five_hour_window_opens_at_its_reset(self):
        reset = NOW + timedelta(hours=2)
        self.assertEqual(opens_at(Window(90, reset), week(10, 6), NOW, LIMITS), reset)

    def test_week_ahead_of_pace_opens_when_the_pace_catches_up(self):
        # week started 1 day ago; 30% used is allowed at elapsed 20% (+10 buffer): 1.4 days into the week
        self.assertEqual(opens_at(Window(10, None), week(30, 6), NOW, LIMITS), NOW + timedelta(days=0.4))

    def test_both_closed_waits_for_the_later(self):
        self.assertEqual(opens_at(Window(90, NOW + timedelta(hours=2)), week(96, 3), NOW, LIMITS),
                         NOW + timedelta(days=3))

    def test_unknown_reset_is_none(self):
        self.assertIsNone(opens_at(Window(90, None), week(10, 6), NOW, LIMITS))
