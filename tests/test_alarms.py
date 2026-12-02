#!/usr/bin/env python3
"""Failures reach the owner, not only a log: a failure goes to the owner channel as a ⛔ message; when that channel
itself fails, the desktop notification and the alarm log take it, so nothing fails silently."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import alarms  # noqa: E402
from singlepane import cli  # noqa: E402


class Report(unittest.TestCase):
    def setUp(self):
        self.sent = []
        alarms.sink = self.sent.append

    def tearDown(self):
        alarms.sink = None

    def test_a_failure_goes_to_the_owner_as_a_stop_sign(self):
        alarms.report("stack sync of acme-cc stopped: no worker")
        self.assertEqual(self.sent, ["⛔ harness: stack sync of acme-cc stopped: no worker"])

    def test_without_a_sink_it_still_reaches_stderr(self):
        alarms.sink = None
        with mock.patch("sys.stderr") as err:
            alarms.report("x failed")
        self.assertIn("x failed", "".join(c.args[0] for c in err.write.call_args_list))


class ChannelDown(unittest.TestCase):
    def test_a_message_the_channel_refuses_goes_to_the_desktop_and_the_alarm_log(self):
        log = Path(tempfile.mkdtemp()) / "alarms.log"
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            if argv[0] == "hermes":
                return subprocess.CompletedProcess(argv, 1, "", "'corkboard' is not a hermes command")
            return subprocess.CompletedProcess(argv, 0, "", "")
        machine = SimpleNamespace(owner_channel="desktop")
        with mock.patch.object(cli.subprocess, "run", run), mock.patch.object(alarms, "LOG", log):
            cli.notifier(machine)("⛔ PR #491 not opened: push refused")
        self.assertEqual(calls[1][:2], ["notify-send", "--urgency=critical"])
        self.assertIn("PR #491 not opened", calls[1][-1])
        self.assertIn("PR #491 not opened", log.read_text())
        self.assertIn("is not a hermes command", log.read_text())


class Sites(unittest.TestCase):
    """The places that used to print a failure to stderr now report it."""

    def setUp(self):
        self.sent = []
        alarms.sink = self.sent.append

    def tearDown(self):
        alarms.sink = None

    def test_a_card_the_tracker_refuses_to_move_is_reported(self):
        from singlepane.core import kanban_run
        tracker = SimpleNamespace(set_status=mock.Mock(side_effect=RuntimeError("HTTP 500")))
        project = SimpleNamespace(statuses={"pr_open": "pr-review"}, tracker="forgejo")
        kanban_run.move(project, tracker, {"ref": "ACME-7", "number": 7}, "pr_open")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("card 7 not moved to pr-review", self.sent[0])

    def test_an_approval_question_that_cannot_be_pinned_is_reported(self):
        from singlepane.core import approvals
        fallback = mock.Mock()
        with mock.patch.object(approvals.subprocess, "run",
                               lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "boom")), \
                mock.patch.object(alarms, "fallback", fallback):
            approvals.corkboard_pin(["hermes", "corkboard", "add", "Merge PR #1?"])
        self.assertIn("boom", self.sent[0])
        fallback.assert_called_once_with("approval question not pinned: Merge PR #1?", "boom")


if __name__ == "__main__":
    unittest.main()
