"""The queue filler: what `slot.free` / `queue.changed` do. It reserves the entry `queue_rule.next` picks, starts the
run through the launcher of its kind and gives the slot back to the next pick, until nothing may start."""
import tempfile
import threading
import unittest
from pathlib import Path

from singlepane.core import queue_dispatch, queue_rule, queue_store


def settings(**own):
    return queue_rule.Settings(**{**queue_rule.DEFAULTS, **own})


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = queue_store.Store(Path(self.tmp.name) / "queue.json")
        self.started = []

    def add(self, kind, project, ref, at=1.0):
        self.store.add(kind, project, ref, {"n": ref}, now=at)

    def filler(self, own=None, machine=5, limits=None, launch=None):
        facts = queue_rule.Facts(settings=own or {}, machine_limit=machine, project_limits=limits or {})
        return queue_dispatch.Filler(self.store, facts, launch or self.launch, clock=lambda: 10.0)

    def launch(self, entry):
        self.started.append(entry["id"])
        return f"run-{entry['ref']}"

    def states(self):
        return {e["id"]: e["state"] for e in self.store.entries()}


class Order(Case):
    def test_the_kinds_decide_across_projects_and_each_start_frees_the_next_pick(self):
        self.add("card", "a", 1)
        self.add("pr_fix", "b", 2)
        self.add("epic", "a", "e#3")
        self.filler().fill()
        self.assertEqual(self.started, ["pr_fix:b:2", "card:a:1", "epic:a:e#3"])
        self.assertEqual(set(self.states().values()), {"done"})

    def test_a_project_s_own_kinds_reverse_the_order(self):
        self.add("card", "a", 1)
        self.add("pr_fix", "a", 2)
        self.filler({"a": settings(kinds=("card", "epic", "pr_fix"))}).fill()
        self.assertEqual(self.started, ["card:a:1", "pr_fix:a:2"])

    def test_a_kind_the_list_leaves_out_is_not_started_though_its_sibling_is(self):
        self.add("epic", "a", "e#1")
        self.add("card", "a", 2)
        self.filler({"a": settings(kinds=("card",))}).fill()
        self.assertEqual(self.started, ["card:a:2"])
        self.assertEqual(self.states()["epic:a:e#1"], "queued")

    def test_tiebreak_oldest_and_queue_order(self):
        for own, first in ((settings(tiebreak="queue_order"), "card:a:1"), (settings(tiebreak="oldest"), "card:a:2")):
            self.setUp()
            self.add("card", "a", 1, at=5.0)
            self.add("card", "a", 2, at=1.0)
            self.filler({"a": own}, machine=1).fill()
            self.assertEqual(self.started, [first])


class Limits(Case):
    def test_the_machine_limit_stops_the_filling(self):
        for number in (1, 2, 3):
            self.add("card", "a", number)
        got = self.filler(machine=2).fill()
        self.assertEqual(len(got), 2)
        self.assertEqual(self.states()["card:a:3"], "queued")

    def test_a_project_at_its_limit_leaves_the_others_starting(self):
        self.add("pr_fix", "a", 1)
        self.add("pr_fix", "a", 2)
        self.add("card", "b", 3)
        self.filler(limits={"a": 1, "b": None}).fill()
        self.assertEqual(self.started, ["pr_fix:a:1", "card:b:3"])

    def test_intake_off_starts_nothing_for_that_project(self):
        self.add("card", "a", 1)
        self.add("card", "b", 2)
        self.filler({"a": settings(intake="off")}).fill()
        self.assertEqual(self.started, ["card:b:2"])

    def test_a_second_filler_over_the_same_store_cannot_start_a_started_entry_again(self):
        self.add("card", "a", 1)
        self.filler().fill()
        self.filler().fill()
        self.assertEqual(self.started, ["card:a:1"])


class Outcomes(Case):
    def test_a_launch_that_fails_gives_its_slot_to_the_next_entry(self):
        self.add("card", "a", 1)
        self.add("card", "a", 2)

        def launch(entry):
            if entry["ref"] == 1:
                raise queue_dispatch.LaunchFailed("blockers do not merge")
            return self.launch(entry)
        self.filler(machine=1, launch=launch).fill()
        self.assertEqual(self.started, ["card:a:2"])
        self.assertEqual(self.states(), {"card:a:1": "failed", "card:a:2": "done"})

    def test_a_card_that_already_has_a_run_takes_no_slot(self):
        self.add("epic", "a", "e#1")
        self.add("card", "a", 2)

        def launch(entry):
            if entry["kind"] == "epic":
                raise queue_dispatch.AlreadyStarted()
            return self.launch(entry)
        self.filler(machine=1, launch=launch, own={"a": settings(kinds=("epic", "card"))}).fill()
        self.assertEqual(self.started, ["card:a:2"])

    def test_an_error_the_launcher_does_not_name_stops_every_later_start_and_is_raised(self):
        self.add("card", "a", 1)
        self.add("card", "b", 2)

        def launch(entry):
            raise RuntimeError("boom")
        filler = self.filler(launch=launch)
        with self.assertRaises(RuntimeError):
            filler.fill()
        self.assertEqual(self.states()["card:a:1"], "failed")
        filler.launch = self.launch
        self.assertEqual(filler.fill(), [])
        self.assertEqual(self.started, [])

    def test_the_run_is_attached_to_the_reservation_before_it_is_done(self):
        self.add("card", "a", 1)
        seen = []
        real = self.store.finish
        self.store.finish = lambda entry_id, **kw: seen.append([e["run"] for e in self.store.entries()]) or real(entry_id, **kw)
        self.filler().fill()
        self.assertEqual(seen, [["run-1"]])

    def test_two_threads_filling_start_each_entry_once(self):
        for number in range(6):
            self.add("card", "a", number)
        filler = self.filler(machine=10)
        threads = [threading.Thread(target=filler.fill) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(set(self.started)), len(self.started))
        self.assertEqual(len(self.started), 6)


class Expiry(Case):
    def test_a_reservation_that_never_ended_gives_its_slot_back_after_the_expiry(self):
        self.add("card", "a", 1)
        reserved = self.store.reserve("card:a:1", now=100.0, machine_limit=1, project_limit=None)
        queue_dispatch.expire(self.store, 100.0 + queue_dispatch.RESERVATION_EXPIRY - 1)
        self.assertEqual(self.states(), {"card:a:1": "running"})
        queue_dispatch.expire(self.store, 100.0 + queue_dispatch.RESERVATION_EXPIRY + 1)
        self.assertEqual(self.states(), {"card:a:1": "queued"})
        self.assertIsNotNone(reserved)


if __name__ == "__main__":
    unittest.main()
