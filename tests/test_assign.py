#!/usr/bin/env python3
"""Who writes and who reviews a card: the open pools under the least pressure, the reviewer of another family."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.accounts import assign  # noqa: E402
from singlepane.settings.config import Pool  # noqa: E402
from singlepane.accounts.governor import Limits, pressure  # noqa: E402
from singlepane.accounts.usage import Window  # noqa: E402

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
LIMITS = Limits(five_hour_max=85, weekly_max=95, weekly_buffer=10)
POOLS = {"claude-personal": Pool("claude-personal", "claude", "claude", profile="p-profile"),
         "claude-work": Pool("claude-work", "claude", "claude", profile="w-profile"),
         "codex": Pool("codex", "codex", "codex", profile="c-profile")}


def week(used, days_left=6):
    return Window(used, NOW + timedelta(days=days_left))


def idle(five=0, wk=5):
    return (Window(five, NOW + timedelta(hours=4)), week(wk))


def pick(usage, **kwargs):
    return assign.pick_pair(POOLS, usage, NOW, LIMITS, **kwargs)


class PoolRules(unittest.TestCase):
    """`settings/roles.py` `pool_rule` of the reviewer: `other_account` puts the pair on different pools (another
    family first, `review.other_account` says what happens when none is open); `least_busy` lets each be the least
    busy open pool whatever the other's."""
    def usage(self):
        return {"claude-personal": idle(five=10), "claude-work": idle(five=1, wk=1), "codex": idle(five=60)}

    def test_the_default_rule_keeps_the_reviewer_of_another_family(self):
        self.assertEqual(pick(self.usage(), worker="p-profile"), ("p-profile", "c-profile"))

    def test_a_least_busy_reviewer_takes_the_least_busy_pool_whatever_its_family(self):
        self.assertEqual(pick(self.usage(), worker="p-profile", reviewer_rule="least_busy"), ("p-profile", "w-profile"))

    def test_a_least_busy_pair_may_share_a_family_or_a_pool(self):
        self.assertEqual(pick(self.usage(), reviewer="c-profile", reviewer_rule="least_busy"), ("w-profile", "c-profile"))
        self.assertEqual(pick(self.usage(), reviewer_rule="least_busy"), ("w-profile", "w-profile"))

    def test_a_named_reviewer_still_gets_a_writer_of_another_family_by_default(self):
        self.assertEqual(pick(self.usage(), reviewer="w-profile"), ("c-profile", "w-profile"))

    def test_an_unknown_rule_is_refused(self):
        with self.assertRaises(assign.AssignError):
            pick(self.usage(), reviewer_rule="whoever")


class Pressure(unittest.TestCase):
    def test_a_window_about_to_reset_counts_as_nearly_empty(self):
        busy_but_resetting = (Window(60, NOW + timedelta(minutes=30)), Window(1, None))
        fresh_but_long = (Window(20, NOW + timedelta(hours=4, minutes=30)), Window(1, None))
        self.assertLess(pressure(*busy_but_resetting, NOW, LIMITS), pressure(*fresh_but_long, NOW, LIMITS))

    def test_a_week_close_to_its_pace_weighs_more_than_a_light_five_hour_window(self):
        week_heavy = (Window(0, None), week(20))          # the even pace allows 24% now
        window_light = (Window(30, NOW + timedelta(hours=4)), week(2))
        self.assertGreater(pressure(*week_heavy, NOW, LIMITS), pressure(*window_light, NOW, LIMITS))


class Pick(unittest.TestCase):
    def test_the_writer_is_the_least_busy_pool_and_the_reviewer_the_least_busy_of_another_family(self):
        usage = {"claude-personal": idle(five=16), "claude-work": idle(five=74), "codex": idle(five=51)}
        self.assertEqual(pick(usage), ("p-profile", "c-profile"))

    def test_codex_writes_when_it_is_the_least_busy_and_a_claude_reviews(self):
        usage = {"claude-personal": idle(five=60), "claude-work": idle(five=30), "codex": idle(five=5)}
        self.assertEqual(pick(usage), ("c-profile", "w-profile"))

    def test_ties_keep_the_pool_order(self):
        usage = {"claude-personal": idle(), "claude-work": idle(), "codex": idle()}
        self.assertEqual(pick(usage)[0], "p-profile")

    def test_a_closed_pool_is_never_chosen(self):
        usage = {"claude-personal": idle(five=90), "claude-work": idle(five=40), "codex": idle(five=10)}
        self.assertEqual(pick(usage), ("c-profile", "w-profile"))

    def test_the_reviewer_is_another_pool_of_the_same_family_when_the_other_family_is_closed(self):
        usage = {"claude-personal": idle(five=10), "claude-work": idle(five=20), "codex": idle(wk=99)}
        self.assertEqual(pick(usage), ("p-profile", "w-profile"))

    def test_the_reviewer_is_never_the_writers_pool_when_another_account_is_required(self):
        usage = {"claude-personal": idle(five=10), "claude-work": idle(five=95), "codex": idle(wk=99)}
        with self.assertRaises(assign.AssignError):
            pick(usage, other_account="require")

    def test_no_open_pool_is_an_error_naming_the_reasons(self):
        usage = {"claude-personal": idle(five=90), "claude-work": idle(five=95), "codex": idle(wk=99)}
        with self.assertRaises(assign.AssignError) as raised:
            pick(usage)
        self.assertIn("claude-work", str(raised.exception))

    def test_an_unreadable_pool_is_skipped(self):
        usage = {"claude-work": idle(five=40), "codex": idle(five=10)}   # claude-personal could not be read
        self.assertEqual(pick(usage), ("c-profile", "w-profile"))

    def test_a_pool_without_a_profile_is_not_a_candidate(self):
        pools = {**POOLS, "codex": Pool("codex", "codex", "codex")}
        usage = {"claude-personal": idle(five=50), "claude-work": idle(five=10), "codex": idle()}
        self.assertEqual(assign.pick_pair(pools, usage, NOW, LIMITS), ("w-profile", "p-profile"))

    def test_a_named_worker_is_kept_and_the_reviewer_is_chosen_around_it(self):
        usage = {"claude-personal": idle(five=10), "claude-work": idle(five=20), "codex": idle(five=30)}
        self.assertEqual(pick(usage, worker="w-profile"), ("w-profile", "c-profile"))

    def test_a_named_reviewer_is_kept_and_the_worker_is_chosen_around_it(self):
        usage = {"claude-personal": idle(five=10), "claude-work": idle(five=20), "codex": idle(five=30)}
        self.assertEqual(pick(usage, reviewer="p-profile"), ("c-profile", "p-profile"))

    def test_both_named_need_no_usage(self):
        self.assertEqual(pick({}, worker="x", reviewer="y"), ("x", "y"))

    def test_a_named_profile_that_is_no_pool_is_an_error(self):
        usage = {"claude-personal": idle(), "claude-work": idle(), "codex": idle()}
        with self.assertRaises(assign.AssignError):
            pick(usage, worker="nope")


class OtherAccount(unittest.TestCase):
    """`review.other_account`: another pool for the reviewer is a preference ("prefer") or a rule ("require")."""

    ONLY_WRITER = {"claude-personal": idle(five=10), "claude-work": idle(five=95), "codex": idle(wk=99)}
    TWO_OPEN = {"claude-personal": idle(five=10), "claude-work": idle(five=20), "codex": idle(wk=99)}
    WRITER_GATED = {"claude-personal": idle(five=95), "claude-work": idle(five=95), "codex": idle(wk=99)}

    def test_the_default_is_prefer(self):
        self.assertEqual(assign.OTHER_ACCOUNT_DEFAULT, "prefer")
        self.assertEqual(pick(self.ONLY_WRITER), ("p-profile", "p-profile"))

    def test_prefer_takes_another_open_pool_when_there_is_one(self):
        self.assertEqual(pick(self.TWO_OPEN, other_account="prefer"), ("p-profile", "w-profile"))

    def test_prefer_falls_back_to_the_writers_pool_when_it_is_the_only_open_one(self):
        self.assertEqual(pick(self.ONLY_WRITER, other_account="prefer"), ("p-profile", "p-profile"))

    def test_prefer_falls_back_for_a_named_worker_too(self):
        self.assertEqual(pick(self.ONLY_WRITER, worker="p-profile"), ("p-profile", "p-profile"))

    def test_prefer_falls_back_for_a_named_reviewer_too(self):
        self.assertEqual(pick(self.ONLY_WRITER, reviewer="p-profile"), ("p-profile", "p-profile"))

    def test_prefer_never_picks_a_writers_pool_closed_by_the_gate(self):
        with self.assertRaises(assign.AssignError):
            pick(self.WRITER_GATED, other_account="prefer", worker="p-profile")
        with self.assertRaises(assign.AssignError):
            pick(self.WRITER_GATED, other_account="prefer", reviewer="p-profile")

    def test_prefer_with_no_open_pool_is_still_an_error(self):
        with self.assertRaises(assign.AssignError):
            pick(self.WRITER_GATED, other_account="prefer")

    def test_require_takes_another_open_pool_when_there_is_one(self):
        self.assertEqual(pick(self.TWO_OPEN, other_account="require"), ("p-profile", "w-profile"))

    def test_require_refuses_when_only_the_writers_pool_is_open(self):
        with self.assertRaises(assign.AssignError) as raised:
            pick(self.ONLY_WRITER, other_account="require")
        self.assertIn("no open pool for the reviewer besides claude-personal", str(raised.exception))

    def test_another_value_is_rejected(self):
        with self.assertRaises(ValueError) as raised:
            pick(self.TWO_OPEN, other_account="sometimes")
        self.assertIn("review.other_account", str(raised.exception))
        self.assertIn("sometimes", str(raised.exception))


class ByNameOnly(unittest.TestCase):
    def setUp(self):
        self.pools = {**POOLS, "local": Pool("local", "local", "hermes", profile="l-profile", by_name_only=True)}
        self.usage = {"claude-personal": idle(five=40), "claude-work": idle(five=50),
                      "codex": idle(five=60), "local": idle()}

    def test_skipped_for_both_automatic_roles(self):
        self.assertEqual(assign.pick_pair(self.pools, self.usage, NOW, LIMITS), ("p-profile", "c-profile"))

    def test_skipped_as_reviewer_of_named_worker(self):
        self.assertEqual(assign.pick_pair(self.pools, self.usage, NOW, LIMITS, worker="w-profile"),
                         ("w-profile", "c-profile"))

    def test_named_worker_is_kept(self):
        self.assertEqual(assign.pick_pair(self.pools, self.usage, NOW, LIMITS, worker="l-profile"),
                         ("l-profile", "p-profile"))

    def test_named_reviewer_is_kept(self):
        self.assertEqual(assign.pick_pair(self.pools, self.usage, NOW, LIMITS, reviewer="l-profile"),
                         ("p-profile", "l-profile"))

    def test_skipped_for_qa_even_when_other_pool_was_taken(self):
        self.assertEqual(assign.pick_qa(self.pools, {"local": idle(), "codex": idle(wk=50)}, NOW, LIMITS,
                                        taken={"c-profile"}), "c-profile")

    def test_no_automatic_candidate_when_only_named_pool_is_open(self):
        with self.assertRaises(assign.AssignError):
            assign.pick_pair(self.pools, {"local": idle()}, NOW, LIMITS)
        with self.assertRaises(assign.AssignError):
            assign.pick_qa(self.pools, {"local": idle()}, NOW, LIMITS)


class PickQa(unittest.TestCase):
    """The QA is a role, not an account: the least busy open pool, one that wrote or reviewed nothing of the work first."""

    def choose(self, usage, taken=()):
        return assign.pick_qa(POOLS, usage, NOW, LIMITS, taken=taken)

    def test_the_least_busy_open_pool(self):
        usage = {"claude-personal": idle(wk=20), "claude-work": idle(wk=5), "codex": idle(wk=10)}
        self.assertEqual(self.choose(usage), "w-profile")

    def test_a_pool_that_wrote_or_reviewed_the_work_is_passed_over_while_another_is_open(self):
        usage = {"claude-personal": idle(wk=20), "claude-work": idle(wk=5), "codex": idle(wk=10)}
        self.assertEqual(self.choose(usage, taken={"w-profile"}), "c-profile")

    def test_when_every_open_pool_is_taken_the_least_busy_of_them_tests_in_a_session_of_its_own(self):
        usage = {"claude-personal": idle(wk=20), "claude-work": idle(wk=5), "codex": idle(wk=10)}
        self.assertEqual(self.choose(usage, taken={"p-profile", "w-profile", "c-profile"}), "w-profile")

    def test_a_pool_that_cannot_be_read_is_not_chosen_and_none_open_is_an_error(self):
        self.assertEqual(self.choose({"codex": idle(wk=10)}), "c-profile")
        with self.assertRaises(assign.AssignError):
            self.choose({})



if __name__ == "__main__":
    unittest.main()
