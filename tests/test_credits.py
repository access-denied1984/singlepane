#!/usr/bin/env python3
"""Paid credits past the plan limit: the `credits` setting of a pool, the verdict, `status` and the pool choice."""
import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from singlepane import cli  # noqa: E402
from singlepane.accounts import assign, usage  # noqa: E402
from singlepane.accounts.governor import Limits, pool_verdict  # noqa: E402
from singlepane.core import alarms  # noqa: E402
from singlepane.settings import config  # noqa: E402
from singlepane.settings.config import Pool  # noqa: E402
from test_usage import LIVE_PAST_PLAN, CodexRateLimits  # noqa: E402

NOW = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)
LIMITS = Limits()
CLOSED_DENY = "plan limit used, resets 07:45 UTC; credits not allowed"

_fake = CodexRateLimits("fake_codex")
_dirs = []


def fake(reply_):
    path = _fake.fake_codex(reply_)
    _dirs.append(Path(path).parent)
    return path


def tearDownModule():
    for folder in _dirs:
        shutil.rmtree(folder, ignore_errors=True)


def reply(**changes):
    return {**LIVE_PAST_PLAN, "rateLimits": {**LIVE_PAST_PLAN["rateLimits"], **changes}}


def read(reply_, policy):
    return usage.read_pool(Pool("codex", "codex", fake(reply_), credits=policy), NOW)


class Verdict(unittest.TestCase):
    def test_deny_closes_a_pool_past_its_plan_limit_until_the_used_window_resets(self):
        self.assertEqual(pool_verdict(read(LIVE_PAST_PLAN, "deny"), NOW, LIMITS), (False, CLOSED_DENY))

    def test_allow_keeps_it_open_on_credits(self):
        self.assertEqual(pool_verdict(read(LIVE_PAST_PLAN, "allow"), NOW, LIMITS), (True, "on credits"))

    def test_spend_control_closes_under_both_values(self):
        for policy in ("deny", "allow"):
            ok, why = pool_verdict(read(reply(spendControlReached=True), policy), NOW, LIMITS)
            self.assertFalse(ok, policy)
            self.assertIn("spend control", why)

    def test_allow_without_credits_left_closes(self):
        ok, why = pool_verdict(read(reply(credits={"hasCredits": False}), "allow"), NOW, LIMITS)
        self.assertFalse(ok)
        self.assertIn("no credits left", why)

    def test_reached_type_alone_counts_as_past_the_plan(self):
        flat = {k: v for k, v in LIVE_PAST_PLAN.items() if k != "ordinaryUsageAllowed"}
        for policy, expected in (("deny", False), ("allow", True)):
            self.assertEqual(pool_verdict(read(flat, policy), NOW, LIMITS)[0], expected)

    def test_two_exhausted_windows_with_one_reset_unknown_wait_for_the_unknown_one(self):
        known = {"usedPercent": 100, "resetsAt": 1796370300}
        unknown = {"usedPercent": 100, "resetsAt": None}
        for primary, secondary in ((unknown, known), (known, unknown)):
            rate = reply(primary=primary, secondary=secondary)
            self.assertEqual(pool_verdict(read(rate, "deny"), NOW, LIMITS),
                             (False, "plan limit used, reset time unknown; credits not allowed"))

    def test_a_plain_pair_of_windows_is_judged_by_the_windows(self):
        self.assertEqual(pool_verdict((usage.Window(10, None), usage.Window(20, None)), NOW, LIMITS), (True, "ok"))


class Status(unittest.TestCase):
    def machine(self, reply_, policy):
        return config.Machine({"codex": Pool("codex", "codex", fake(reply_), credits=policy)}, {}, LIMITS)

    def rows(self, reply_, policy):
        with mock.patch.object(alarms, "report") as alarm:
            rows = cli.pool_status(self.machine(reply_, policy), NOW)
        alarm.assert_not_called()
        return rows

    def test_deny_shows_windows_reset_times_and_the_closed_reason_without_an_alarm(self):
        row, = self.rows(LIVE_PAST_PLAN, "deny")
        self.assertEqual((row["open"], row["reason"], row["five_hour"], row["week"]), (False, CLOSED_DENY, 100, 58))
        self.assertEqual(row["five_hour_resets"], "2026-12-04T07:45:00+00:00")
        self.assertEqual(row["week_resets"], "2026-12-09T18:00:00+00:00")

    def test_allow_shows_open_on_credits(self):
        row, = self.rows(LIVE_PAST_PLAN, "allow")
        self.assertEqual((row["open"], row["reason"], row["five_hour"]), (True, "on credits", 100))

    def test_the_table_says_it_in_plain_words(self):
        for policy, text in (("deny", f"closed: {CLOSED_DENY}"), ("allow", "open on credits")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.print_table(self.rows(LIVE_PAST_PLAN, policy))
            self.assertIn(text, out.getvalue())

    def test_a_reply_without_rate_limits_stays_unreadable(self):
        row, = cli.pool_status(self.machine({"rateLimits": None}, "allow"), NOW)
        self.assertFalse(row["open"])
        self.assertIn("unreadable", row["reason"])


class Choice(unittest.TestCase):
    def test_a_pool_past_its_plan_is_chosen_only_when_it_allows_credits(self):
        pools = {"codex": Pool("codex", "codex", "codex", profile="p")}
        self.assertEqual(assign.pick_one(pools, {"codex": read(LIVE_PAST_PLAN, "allow")}, NOW, LIMITS), "p")
        with self.assertRaises(assign.AssignError) as caught:
            assign.pick_one(pools, {"codex": read(LIVE_PAST_PLAN, "deny")}, NOW, LIMITS)
        self.assertIn(CLOSED_DENY, str(caught.exception))


class Setting(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-credits-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def load(self, text, shared=None):
        path = self.dir / "machine.toml"
        path.write_text(text)
        if shared is not None:
            (self.dir / "harness.toml").write_text(shared)
        return config.load(shared=self.dir / "harness.toml" if shared is not None else None, path=path)

    def test_shipped_default_is_deny(self):
        self.assertEqual(self.load('[pools.a]\nclient = "codex"\n').pools["a"].credits, "deny")

    def test_machine_value_applies_to_every_pool_and_a_pool_overrides_it(self):
        machine = self.load('[limits]\ncredits = "allow"\n[pools.a]\nclient = "codex"\n'
                            '[pools.b]\nclient = "codex"\ncredits = "deny"\n')
        self.assertEqual((machine.pools["a"].credits, machine.pools["b"].credits), ("allow", "deny"))

    def test_the_shared_file_sits_below_the_machine_file(self):
        machine = self.load('[pools.a]\nclient = "codex"\ncredits = "deny"\n',
                            shared='[pools.a]\nclient = "codex"\ncredits = "allow"\n'
                                   '[pools.b]\nclient = "codex"\ncredits = "allow"\n')
        self.assertEqual((machine.pools["a"].credits, machine.pools["b"].credits), ("deny", "allow"))

    def test_an_unknown_value_stops_the_load(self):
        for text in ('[pools.a]\nclient = "codex"\ncredits = "sometimes"\n',
                     '[limits]\ncredits = "yes"\n[pools.a]\nclient = "codex"\n'):
            with self.subTest(text=text), self.assertRaises(config.ConfigError) as caught:
                self.load(text)
            self.assertIn("credits", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
