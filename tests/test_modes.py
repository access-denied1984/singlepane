#!/usr/bin/env python3
"""Work modes: when `harness tick` may start new cards (nonstop, a daily window, a pause), switched by the owner."""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.core import modes  # noqa: E402

TZ = timezone(timedelta(hours=1))


def at(hour, minute=0, day=19):
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ)


WINDOW = {"kind": "window", "start": "14:00", "end": "19:00", "every_min": 90, "max_active": 2}


class Allowed(unittest.TestCase):
    def test_nonstop_fills_every_free_slot(self):
        self.assertEqual(modes.allowed({"kind": "nonstop", "max_active": 3}, at(3), active=1, last_start=None)[0], 2)

    def test_a_pause_starts_nothing(self):
        count, why = modes.allowed({"kind": "pause", "max_active": 2}, at(15), active=0, last_start=None)
        self.assertEqual(count, 0)
        self.assertIn("пауза", why)

    def test_a_window_starts_one_card_inside_it_and_none_outside(self):
        self.assertEqual(modes.allowed(WINDOW, at(14, 5), active=0, last_start=None)[0], 1)
        self.assertEqual(modes.allowed(WINDOW, at(13, 59), active=0, last_start=None)[0], 0)
        self.assertEqual(modes.allowed(WINDOW, at(19, 0), active=0, last_start=None)[0], 0)

    def test_a_window_waits_the_interval_since_the_last_start(self):
        count, why = modes.allowed(WINDOW, at(15, 0), active=0, last_start=at(14, 0))
        self.assertEqual(count, 0)
        self.assertIn("15:30", why)
        self.assertEqual(modes.allowed(WINDOW, at(15, 30), active=0, last_start=at(14, 0))[0], 1)

    def test_a_window_still_respects_the_active_limit(self):
        self.assertEqual(modes.allowed(WINDOW, at(16), active=2, last_start=at(14))[0], 0)


class Expiry(unittest.TestCase):
    def test_a_mode_for_today_falls_back_to_the_default_after_midnight(self):
        today = modes.build("nonstop", max_active=2, today=True, now=at(10), default=WINDOW)
        self.assertEqual(modes.effective(today, at(23, 59))["kind"], "nonstop")
        self.assertEqual(modes.effective(today, at(0, 1, day=20)), WINDOW)

    def test_a_mode_without_today_stays(self):
        mode = modes.build("pause", max_active=2, today=False, now=at(10), default=WINDOW)
        self.assertEqual(modes.effective(mode, at(9, day=25))["kind"], "pause")


class Build(unittest.TestCase):
    def test_a_window_needs_its_times_and_a_sane_interval(self):
        with self.assertRaises(modes.ModeError):
            modes.build("window", max_active=2, start="19:00", end="14:00", every_min=90, now=at(10))
        with self.assertRaises(modes.ModeError):
            modes.build("window", max_active=2, start="14:00", end="19:00", every_min=0, now=at(10))
        with self.assertRaises(modes.ModeError):
            modes.build("sometimes", max_active=2, now=at(10))

    def test_the_active_limit_is_between_one_and_four(self):
        with self.assertRaises(modes.ModeError):
            modes.build("nonstop", max_active=0, now=at(10))
        with self.assertRaises(modes.ModeError):
            modes.build("nonstop", max_active=5, now=at(10))


class Store(unittest.TestCase):
    def test_the_mode_and_the_last_start_survive_between_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mode.json"
            self.assertEqual(modes.load(path)["kind"], "nonstop")          # no file: the default
            modes.save(path, modes.build("pause", max_active=1, now=at(10)))
            modes.started(path, at(14, 5))
            stored = modes.load(path)
            self.assertEqual((stored["kind"], stored["max_active"]), ("pause", 1))
            self.assertEqual(modes.last_start(stored), at(14, 5))

    def test_switching_the_mode_keeps_the_last_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mode.json"
            modes.started(path, at(14, 5))
            modes.save(path, modes.build("nonstop", max_active=2, now=at(15)))
            self.assertEqual(modes.last_start(modes.load(path)), at(14, 5))


class Describe(unittest.TestCase):
    def test_one_russian_line_says_the_mode_and_what_runs(self):
        line = modes.describe(WINDOW, at(15), active=1, last_start=at(14))
        self.assertIn("14:00–19:00", line)
        self.assertIn("90", line)
        self.assertIn("1 из 2", line)
        self.assertIn("15:30", line)

    def test_full_slots_are_said_once(self):
        line = modes.describe({"kind": "nonstop", "max_active": 2}, at(15), active=2, last_start=at(14))
        self.assertEqual(line.count("в работе"), 1)

    def test_a_pause_is_said_once(self):
        line = modes.describe({"kind": "pause", "max_active": 2}, at(15), active=1, last_start=at(14))
        self.assertEqual(line.count("пауза"), 1)


if __name__ == "__main__":
    unittest.main()
