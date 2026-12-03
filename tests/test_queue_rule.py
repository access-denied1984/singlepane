#!/usr/bin/env python3
"""The queue rule: `next()` picks the entry that starts when a slot frees, by the `[queue]` settings of its project."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import queue_rule, queue_store  # noqa: E402
from singlepane.settings import workflow  # noqa: E402


def entry(kind, project="p", ref=1, added_at=100.0, state="queued"):
    return {"id": f"{kind}:{project}:{ref}", "kind": kind, "project": project, "ref": ref, "payload": {}, "state": state,
            "added_at": added_at, "attempts": 0, "run": None, "reserved_at": None, "token": None}


def facts(settings=None, machine_limit=5, project_limits=None, **more):
    return queue_rule.Facts(settings=settings or {}, machine_limit=machine_limit, project_limits=project_limits or {}, **more)


def settings(**own):
    return queue_rule.Settings(**{**queue_rule.DEFAULTS, **own})


def ids(entries):
    return [e["id"] for e in entries]


class Settings(unittest.TestCase):
    def test_the_defaults_are_the_old_priority_and_the_three_detected_kinds(self):
        got = workflow.build().queue
        self.assertEqual(got.rule, "kinds_then_order")
        self.assertEqual(tuple(got.kinds), ("pr_fix", "comment_reply", "colleague_review", "card", "epic"))
        self.assertEqual(got.tiebreak, "queue_order")
        self.assertEqual(got.intake, "on")
        self.assertEqual(set(got.sources), {"card", "epic", "pr_fix"})

    def test_a_layer_overrides_single_keys(self):
        got = workflow.build(project={"queue": {"kinds": ["card", "pr_fix"], "intake": "off"}}, project_name="p").queue
        self.assertEqual((tuple(got.kinds), got.intake, got.tiebreak), (("card", "pr_fix"), "off", "queue_order"))

    def test_bad_values_are_refused_with_their_key(self):
        for key, value in (("rule", "nope"), ("kinds", ["card", "card"]), ("kinds", []), ("kinds", ["card", "bogus"]),
                           ("kinds", "card"), ("tiebreak", "newest"), ("intake", True), ("intake", "maybe"),
                           ("sources", ["comment", "card"]), ("sources", []), ("sources", "card")):
            with self.subTest(key=key, value=value), self.assertRaises(workflow.WorkflowError) as caught:
                workflow.build(project={"queue": {key: value}}, project_name="p")
            self.assertIn(f"queue.{key}", str(caught.exception))

    def test_workflow_show_lists_the_queue_keys(self):
        self.assertTrue({"queue.rule", "queue.kinds", "queue.tiebreak", "queue.intake", "queue.sources"}
                        <= set(workflow.build().as_json()))

    def test_settings_come_from_the_document(self):
        got = queue_rule.settings_of(workflow.build(project={"queue": {"sources": ["card"], "tiebreak": "oldest"}},
                                                    project_name="p").queue)
        self.assertEqual((got.tiebreak, got.sources), ("oldest", frozenset({"card"})))


class Kinds(unittest.TestCase):
    def test_the_first_kind_of_the_list_goes_first_whatever_the_queue_order(self):
        queue = [entry("card", ref=1), entry("epic", ref="e"), entry("pr_fix", ref=7)]
        self.assertEqual(queue_rule.next(queue, [], facts({"p": settings()}))["id"], "pr_fix:p:7")

    def test_a_reordered_list_changes_the_pick(self):
        queue = [entry("pr_fix", ref=7), entry("card", ref=1)]
        first = settings(kinds=("card", "pr_fix"))
        self.assertEqual(queue_rule.next(queue, [], facts({"p": first}))["id"], "card:p:1")

    def test_a_kind_the_list_does_not_name_never_starts(self):
        queue = [entry("epic", ref="e")]
        self.assertIsNone(queue_rule.next(queue, [], facts({"p": settings(kinds=("card",))})))

    def test_only_queued_entries_are_taken(self):
        queue = [entry("pr_fix", ref=7, state="ignored"), entry("card", ref=1, state="done"), entry("epic", ref="e")]
        self.assertEqual(queue_rule.next(queue, [], facts({"p": settings()}))["id"], "epic:p:e")

    def test_an_empty_queue_gives_none(self):
        self.assertIsNone(queue_rule.next([], [], facts({"p": settings()})))

    def test_each_project_ranks_by_its_own_list(self):
        queue = [entry("pr_fix", project="a", ref=1), entry("card", project="b", ref=2)]
        both = {"a": settings(kinds=("card", "pr_fix")), "b": settings(kinds=("card", "pr_fix"))}
        self.assertEqual(queue_rule.next(queue, [], facts(both))["id"], "card:b:2")

    def test_an_unknown_rule_is_refused(self):
        with self.assertRaises(queue_rule.RuleError):
            queue_rule.next([entry("card")], [], facts({"p": settings()}, rule="nope"))


class Tiebreak(unittest.TestCase):
    QUEUE = [entry("card", ref=1, added_at=300.0), entry("card", ref=2, added_at=100.0), entry("card", ref=3, added_at=200.0)]

    def test_queue_order_takes_the_first_in_the_list(self):
        self.assertEqual(queue_rule.next(self.QUEUE, [], facts({"p": settings(tiebreak="queue_order")}))["id"], "card:p:1")

    def test_oldest_takes_the_earliest_added(self):
        self.assertEqual(queue_rule.next(self.QUEUE, [], facts({"p": settings(tiebreak="oldest")}))["id"], "card:p:2")

    def test_oldest_with_equal_times_keeps_the_queue_order(self):
        queue = [entry("card", ref=5, added_at=1.0), entry("card", ref=4, added_at=1.0)]
        self.assertEqual(queue_rule.next(queue, [], facts({"p": settings(tiebreak="oldest")}))["id"], "card:p:5")

    def test_the_kind_beats_the_tiebreak(self):
        queue = [entry("card", ref=1, added_at=1.0), entry("pr_fix", ref=9, added_at=999.0)]
        self.assertEqual(queue_rule.next(queue, [], facts({"p": settings(tiebreak="oldest")}))["id"], "pr_fix:p:9")


class Intake(unittest.TestCase):
    def test_intake_off_starts_nothing(self):
        self.assertIsNone(queue_rule.next([entry("card")], [], facts({"p": settings(intake="off")})))

    def test_another_project_with_intake_on_still_starts(self):
        queue = [entry("card", project="a"), entry("card", project="b")]
        got = queue_rule.next(queue, [], facts({"a": settings(intake="off"), "b": settings()}))
        self.assertEqual(got["id"], "card:b:1")

    def test_a_project_without_settings_uses_the_defaults(self):
        self.assertEqual(queue_rule.next([entry("card")], [], facts())["id"], "card:p:1")


class Sources(unittest.TestCase):
    def test_a_kind_outside_sources_is_not_accepted(self):
        only = settings(sources=frozenset({"card"}))
        self.assertTrue(queue_rule.accepts(only, "card"))
        self.assertFalse(queue_rule.accepts(only, "pr_fix"))
        self.assertFalse(queue_rule.accepts(only, "epic"))

    def test_the_default_sources_are_card_epic_and_pr_fix(self):
        got = settings()
        self.assertEqual({k for k in queue_rule.KIND_NAMES if queue_rule.accepts(got, k)}, {"card", "epic", "pr_fix"})

    def test_add_stores_an_accepted_kind_and_drops_the_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = queue_store.Store(Path(tmp) / "queue.json")
            only = settings(sources=frozenset({"card"}))
            self.assertIsNotNone(queue_rule.add(store, only, "card", "p", 1, now=1.0))
            self.assertIsNone(queue_rule.add(store, only, "pr_fix", "p", 2, now=1.0))
            self.assertEqual([e["id"] for e in store.entries()], ["card:p:1"])


class Limits(unittest.TestCase):
    def test_nothing_starts_at_the_machine_limit(self):
        running = [entry("card", ref=9, state="running")]
        self.assertIsNone(queue_rule.next([entry("card")], running, facts({"p": settings()}, machine_limit=1)))

    def test_outside_runs_count_against_the_machine_limit(self):
        self.assertIsNone(queue_rule.next([entry("card")], [], facts({"p": settings()}, machine_limit=2, outside=2)))
        self.assertIsNotNone(queue_rule.next([entry("card")], [], facts({"p": settings()}, machine_limit=2, outside=1)))

    def test_a_project_at_its_limit_leaves_the_others_starting(self):
        queue = [entry("pr_fix", project="a", ref=1), entry("card", project="b", ref=2)]
        running = [entry("card", project="a", ref=9, state="running")]
        got = queue_rule.next(queue, running, facts({}, project_limits={"a": 1, "b": None}))
        self.assertEqual(got["id"], "card:b:2")

    def test_project_outside_runs_count_against_the_project_limit(self):
        got = queue_rule.next([entry("card")], [], facts({}, project_limits={"p": 2}, project_outside={"p": 2}))
        self.assertIsNone(got)

    def test_a_project_below_its_limit_starts(self):
        running = [entry("card", ref=9, state="running")]
        self.assertIsNotNone(queue_rule.next([entry("card")], running, facts({}, project_limits={"p": 2})))


class Reserve(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = queue_store.Store(Path(self.tmp.name) / "queue.json")

    def test_the_picked_entry_is_reserved_through_the_store(self):
        self.store.add("card", "p", 1, now=1.0)
        self.store.add("pr_fix", "p", 7, now=2.0)
        got = queue_rule.reserve_next(self.store, facts({"p": settings()}), now=5.0)
        self.assertEqual((got["id"], got["state"]), ("pr_fix:p:7", "running"))
        self.assertIsNotNone(got["token"])
        self.assertEqual({e["id"]: e["state"] for e in self.store.entries()}, {"card:p:1": "queued", "pr_fix:p:7": "running"})

    def test_the_store_limits_are_applied_as_the_rule_s_facts(self):
        self.store.add("card", "p", 1, now=1.0)
        self.store.add("card", "p", 2, now=1.0)
        one = facts({"p": settings()}, machine_limit=1)
        self.assertIsNotNone(queue_rule.reserve_next(self.store, one, now=5.0))
        self.assertIsNone(queue_rule.reserve_next(self.store, one, now=6.0))

    def test_a_lost_race_falls_to_the_next_entry(self):
        self.store.add("card", "p", 1, now=1.0)
        self.store.add("card", "p", 2, now=2.0)
        real, taken = self.store.reserve, []

        def reserve(entry_id, **kwargs):
            if not taken:                       # another dispatcher takes the first entry between the read and the reserve
                taken.append(real(entry_id, **kwargs))
            return real(entry_id, **kwargs)
        self.store.reserve = reserve
        got = queue_rule.reserve_next(self.store, facts({"p": settings()}), now=5.0)
        self.assertEqual(got["id"], "card:p:2")

    def test_nothing_queued_reserves_nothing(self):
        self.assertIsNone(queue_rule.reserve_next(self.store, facts({"p": settings()}), now=5.0))
        self.assertEqual(self.store.entries(), [])


if __name__ == "__main__":
    unittest.main()
