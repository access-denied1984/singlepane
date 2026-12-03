#!/usr/bin/env python3
"""The owner's Stop / Stop all / Start buttons: Stop pauses new cards and Start brings back the mode that was in
force before, window included; Stop all also stops the board tasks (stopping.py)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.core import controls, modes, stopping  # noqa: E402
from singlepane.settings import config  # noqa: E402


class Switch(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.mode, self.controls = d / "mode.json", d / "controls.json"

    def press(self, button):
        with mock.patch.object(stopping, "stop_all", return_value=["t_1"]) as stop_all, \
                mock.patch.object(stopping, "resume", return_value=["t_1"]) as resume:
            cli.run_switch(button, config.Machine({}, {}, None, {}), self.mode, self.controls)
        return stop_all.called, resume.called

    def test_stop_then_start_brings_the_window_back(self):
        modes.save(self.mode, {"kind": "window", "start": "14:00", "end": "19:00", "every_min": 90, "max_active": 3})
        self.assertEqual(self.press("stop"), (False, False))
        self.assertEqual(modes.load(self.mode)["kind"], "pause")
        self.press("stop")   # a second Stop keeps what to come back to
        self.assertEqual(self.press("start"), (False, True))
        back = modes.load(self.mode)
        self.assertEqual((back["kind"], back["start"], back["every_min"], back["max_active"]), ("window", "14:00", 90, 3))

    def test_stop_all_also_stops_the_board_and_start_without_a_saved_mode_is_nonstop(self):
        modes.save(self.mode, {"kind": "pause", "max_active": 2})
        self.assertEqual(self.press("stop-all"), (True, False))
        self.press("start")
        self.assertEqual(modes.load(self.mode)["kind"], "nonstop")


if __name__ == "__main__":
    unittest.main()
