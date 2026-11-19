#!/usr/bin/env python3
"""The owner channel `desktop`: a message that wants something from the owner becomes a corkboard pin (title, the
PR or card link, one pin per message text), pure info only goes to the log; another channel is `hermes send`."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import cli  # noqa: E402


def sent(channel, text):
    done = SimpleNamespace(returncode=0, stdout="", stderr="")
    with mock.patch.object(cli.subprocess, "run", return_value=done) as run, \
            mock.patch.object(cli.sys, "stderr") as log:
        cli.notifier(SimpleNamespace(owner_channel=channel))(text)
    return [c.args[0] for c in run.call_args_list], "".join(str(c.args[0]) for c in log.write.call_args_list)


class Desktop(unittest.TestCase):
    def test_a_pr_message_is_pinned_with_its_link(self):
        calls, _ = sent("desktop", "✅ ACME-1585 «Deliver»: PR открыт https://github.com/o/r/pull/487\nmerge — по команде.")
        argv = calls[0]
        self.assertEqual(argv[:3], ["hermes", "corkboard", "add"])
        self.assertEqual(argv[3], "✅ ACME-1585 «Deliver»: PR открыт https://github.com/o/r/pull/487 — merge — по команде.")
        self.assertEqual(argv[argv.index("--link") + 1], "https://github.com/o/r/pull/487")
        self.assertIn("--dedupe-key", argv)

    def test_the_same_message_keeps_one_pin(self):
        one, _ = sent("desktop", "⛔ ACME-1 «A»: push failed")
        two, _ = sent("desktop", "⛔ ACME-1 «A»: push failed")
        key = lambda argv: argv[argv.index("--dedupe-key") + 1]
        self.assertEqual(key(one[0]), key(two[0]))

    def test_pure_info_is_only_logged(self):
        for text in ("▶️ ACME-1 «A» запущена.", "ℹ️ PR #1 «A»: исправлено замечаний: 2"):
            with self.subTest(text=text):
                calls, log = sent("desktop", text)
                self.assertEqual(calls, [])
                self.assertIn(text, log)

    def test_another_channel_is_hermes_send(self):
        calls, _ = sent("telegram", "▶️ ACME-1 «A» запущена.")
        self.assertEqual(calls[0][:5], ["hermes", "send", "-q", "-t", "telegram"])


if __name__ == "__main__":
    unittest.main()
