#!/usr/bin/env python3
"""The queue store: typed entries, the kind registry, the atomic reservation of a slot, ignore, expiry and retries."""
import multiprocessing
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import queue_store  # noqa: E402

LIMITS = dict(machine_limit=2, project_limit=None)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = queue_store.Store(Path(self.tmp.name) / "queue.json")

    def token(self, entry_id):
        return next(e["token"] for e in self.store.entries() if e["id"] == entry_id)

    def add(self, number=1, project="p", kind="card", store=None):
        return (store or self.store).add(kind, project, number, now=100.0)


class Entries(Base):
    def test_an_entry_has_the_documented_fields(self):
        entry = self.store.add("card", "p", 7, payload={"title": "x"}, now=100.0)
        self.assertEqual(entry, {"id": "card:p:7", "kind": "card", "project": "p", "ref": 7, "payload": {"title": "x"},
                                 "state": "queued", "added_at": 100.0, "attempts": 0, "run": None, "reserved_at": None, "token": None})
        self.assertEqual(self.store.entries(), [entry])

    def test_the_registry_knows_card_epic_and_pr_fix(self):
        self.assertTrue({"card", "epic", "pr_fix"} <= set(queue_store.KINDS))

    def test_a_new_kind_needs_only_a_registry_entry(self):
        queue_store.KINDS["review"] = queue_store.Kind(lambda ref: isinstance(ref, str) and bool(ref))
        self.addCleanup(queue_store.KINDS.pop, "review")
        self.assertEqual(self.store.add("review", "p", "abc", now=1.0)["id"], "review:p:abc")

    def test_an_unregistered_kind_or_a_bad_ref_is_refused(self):
        with self.assertRaises(queue_store.QueueError):
            self.store.add("nope", "p", 1, now=1.0)
        with self.assertRaises(queue_store.QueueError):
            self.store.add("card", "p", "seven", now=1.0)
        with self.assertRaises(queue_store.QueueError):
            self.store.add("card", "", 7, now=1.0)
        self.assertEqual(self.store.entries(), [])

    def test_the_same_entry_is_added_once(self):
        first = self.add(1)
        self.assertIsNotNone(first)
        self.assertIsNone(self.add(1))
        self.assertEqual(len(self.store.entries()), 1)

    def test_two_writers_adding_one_entry_leave_one(self):
        other = queue_store.Store(self.store.path)
        results = []
        gate = threading.Barrier(2)

        def go(store):
            gate.wait()
            results.append(self.add(1, store=store))
        threads = [threading.Thread(target=go, args=(s,)) for s in (self.store, other)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(r is None for r in results), [False, True])
        self.assertEqual(len(self.store.entries()), 1)

    def test_a_broken_file_is_an_error_not_an_empty_queue(self):
        self.store.path.write_text("{not json")
        with self.assertRaises(queue_store.QueueError):
            self.store.entries()


class Drop(Base):
    def test_a_queued_ignored_or_failed_entry_leaves_and_the_others_stay(self):
        for number in (1, 2, 3, 4):
            self.add(number)
        self.store.ignore("card:p:2")
        reserved = self.store.reserve("card:p:3", now=1.0, **LIMITS)
        self.store.finish("card:p:3", ok=False, token=reserved["token"])
        self.assertEqual(self.store.drop("card:p:1")["id"], "card:p:1")
        self.assertEqual(self.store.drop("card:p:2")["id"], "card:p:2")
        self.assertEqual(self.store.drop("card:p:3")["id"], "card:p:3")
        self.assertEqual([e["id"] for e in self.store.entries()], ["card:p:4"])

    def test_a_missing_entry_is_nothing_to_drop(self):
        self.assertIsNone(self.store.drop("card:p:1"))

    def test_a_reservation_and_a_done_entry_stay(self):
        self.add(1)
        self.add(2)
        self.store.reserve("card:p:1", now=1.0, **LIMITS)
        reserved = self.store.reserve("card:p:2", now=1.0, **LIMITS)
        self.store.finish("card:p:2", ok=True, token=reserved["token"])
        self.assertEqual((self.store.drop("card:p:1"), self.store.drop("card:p:2")), (None, None))
        self.assertEqual(len(self.store.entries()), 2)


class Ignore(Base):
    def test_ignore_and_unignore(self):
        self.add(1)
        self.assertEqual(self.store.ignore("card:p:1")["state"], "ignored")
        self.assertEqual(self.store.unignore("card:p:1")["state"], "queued")

    def test_an_ignored_entry_is_not_reserved(self):
        self.add(1)
        self.store.ignore("card:p:1")
        self.assertIsNone(self.store.reserve("card:p:1", now=1.0, **LIMITS))

    def test_a_running_entry_cannot_be_ignored_nor_an_unignored_one_unignored(self):
        self.add(1)
        self.store.reserve("card:p:1", now=1.0, **LIMITS)
        with self.assertRaises(queue_store.QueueError):
            self.store.ignore("card:p:1")
        self.add(2)
        with self.assertRaises(queue_store.QueueError):
            self.store.unignore("card:p:2")

    def test_an_ignored_entry_is_still_a_duplicate(self):
        self.add(1)
        self.store.ignore("card:p:1")
        self.assertIsNone(self.add(1))

    def test_an_unknown_id_is_an_error(self):
        with self.assertRaises(queue_store.QueueError):
            self.store.ignore("card:p:9")


class Reservation(Base):
    def test_a_reservation_takes_the_entry_and_counts_the_attempt(self):
        self.add(1)
        entry = self.store.reserve("card:p:1", now=200.0, **LIMITS)
        self.assertEqual((entry["state"], entry["attempts"], entry["reserved_at"], entry["run"]), ("running", 1, 200.0, None))
        self.assertTrue(entry["token"])

    def test_two_dispatchers_and_one_free_slot_start_one_entry(self):
        dispatchers = [queue_store.Store(self.store.path) for _ in range(2)]
        for round_ in range(40):
            self.add(2 * round_)
            self.add(2 * round_ + 1)
            got = []
            gate = threading.Barrier(2)

            def go(store, entry_id):
                gate.wait()
                got.append(store.reserve(entry_id, now=1.0, machine_limit=1, project_limit=None))
            threads = [threading.Thread(target=go, args=(s, f"card:p:{2 * round_ + i}")) for i, s in enumerate(dispatchers)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            self.assertEqual(len([g for g in got if g]), 1, f"round {round_}")
            running = [e for e in self.store.entries() if e["state"] == "running"]
            self.store.finish(running[0]["id"], ok=True, token=running[0]["token"])
            self.store.ignore(next(e["id"] for e in self.store.entries() if e["state"] == "queued"))

    def test_two_dispatchers_and_one_entry_start_it_once(self):
        self.add(1)
        dispatchers = [queue_store.Store(self.store.path) for _ in range(2)]
        got = []
        gate = threading.Barrier(2)

        def go(store):
            gate.wait()
            got.append(store.reserve("card:p:1", now=1.0, **LIMITS))
        threads = [threading.Thread(target=go, args=(s,)) for s in dispatchers]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len([g for g in got if g]), 1)

    def test_the_machine_limit_counts_runs_outside_the_store(self):
        self.add(1)
        self.assertIsNone(self.store.reserve("card:p:1", now=1.0, machine_limit=2, project_limit=None, outside=2))
        self.assertIsNotNone(self.store.reserve("card:p:1", now=1.0, machine_limit=2, project_limit=None, outside=1))

    def test_the_project_limit_counts_only_its_project(self):
        self.add(1, "a")
        self.add(2, "a")
        self.add(3, "b")
        self.assertIsNotNone(self.store.reserve("card:a:1", now=1.0, machine_limit=4, project_limit=1))
        self.assertIsNone(self.store.reserve("card:a:2", now=1.0, machine_limit=4, project_limit=1))
        self.assertIsNotNone(self.store.reserve("card:b:3", now=1.0, machine_limit=4, project_limit=1))

    def test_the_project_limit_counts_runs_outside_the_store(self):
        self.add(1)
        self.assertIsNone(self.store.reserve("card:p:1", now=1.0, machine_limit=4, project_limit=1, project_outside=1))

    def test_a_started_entry_keeps_its_run_and_finishes(self):
        self.add(1)
        self.store.reserve("card:p:1", now=1.0, **LIMITS)
        self.assertEqual(self.store.start("card:p:1", lambda token: "run-9", token=self.token("card:p:1"))["run"], "run-9")
        self.assertEqual(self.store.finish("card:p:1", ok=True, token=self.token("card:p:1"))["state"], "done")

    def test_a_repeated_start_with_the_same_token_launches_once(self):
        self.add(1)
        token = self.store.reserve("card:p:1", now=1.0, **LIMITS)["token"]
        calls = []

        def launch(t):
            calls.append(t)
            return f"run-{len(calls)}"
        self.store.start("card:p:1", launch, token=token)
        entry = self.store.start("card:p:1", launch, token=token)
        self.assertEqual((calls, entry["run"]), ([token], "run-1"))

    def test_a_failed_run_is_failed(self):
        self.add(1)
        self.store.reserve("card:p:1", now=1.0, **LIMITS)
        self.assertEqual(self.store.finish("card:p:1", ok=False, token=self.token("card:p:1"))["state"], "failed")


def dispatcher(path, runs_dir, entry_id, gate):
    """One dispatcher process: reserve, then start: the run file named by the reservation token is created inside `start`."""
    store = queue_store.Store(path)
    gate.wait()
    entry = store.reserve(entry_id, now=1.0, machine_limit=1, project_limit=None)
    if entry:
        def launch(token):
            (Path(runs_dir) / token).write_text(entry_id)
            return token
        store.start(entry_id, launch, token=entry["token"])


class Dispatchers(Base):
    def test_two_dispatcher_processes_and_one_free_slot_start_one_run(self):
        runs = Path(self.tmp.name) / "runs"
        runs.mkdir()
        ctx = multiprocessing.get_context("fork")
        for round_ in range(15):
            self.add(2 * round_)
            self.add(2 * round_ + 1)
            gate = ctx.Barrier(2)
            procs = [ctx.Process(target=dispatcher, args=(self.store.path, runs, f"card:p:{2 * round_ + i}", gate))
                     for i in range(2)]
            [p.start() for p in procs]
            [p.join() for p in procs]
            self.assertEqual([p.exitcode for p in procs], [0, 0])
            self.assertEqual(len(list(runs.iterdir())), round_ + 1, f"round {round_}")
            running = [e for e in self.store.entries() if e["state"] == "running"]
            self.assertEqual(len(running), 1)
            self.store.finish(running[0]["id"], ok=True, token=running[0]["token"])
            self.store.ignore(next(e["id"] for e in self.store.entries() if e["state"] == "queued"))


class StaleOwner(Base):
    def reconcile(self, now, exists):
        return self.store.reconcile(now=now, run_exists=exists, expiry=600, max_retries=0)

    def test_a_reservation_whose_run_was_created_but_not_attached_is_kept(self):
        self.add(1)
        token = self.store.reserve("card:p:1", now=1000.0, **LIMITS)["token"]
        self.reconcile(5000.0, exists=lambda t, run: t == token)
        entry = self.store.entries()[0]
        self.assertEqual((entry["state"], entry["token"]), ("running", token))
        self.assertIsNone(self.store.reserve("card:p:1", now=5001.0, **LIMITS))

    def test_a_late_start_cannot_create_a_run_for_a_released_or_retaken_reservation(self):
        self.add(1)
        made = []

        def launch(token):
            made.append(token)
            return "run-" + token
        old = self.store.reserve("card:p:1", now=1000.0, **LIMITS)["token"]
        self.reconcile(2000.0, exists=lambda t, run: False)
        with self.assertRaises(queue_store.QueueError):
            self.store.start("card:p:1", launch, token=old)
        new = self.store.reserve("card:p:1", now=2001.0, **LIMITS)["token"]
        self.assertNotEqual(old, new)
        with self.assertRaises(queue_store.QueueError):
            self.store.start("card:p:1", launch, token=old)
        with self.assertRaises(queue_store.QueueError):
            self.store.finish("card:p:1", ok=True, token=old)
        self.assertEqual(made, [])
        self.assertEqual(self.store.start("card:p:1", launch, token=new)["run"], "run-" + new)
        self.assertEqual(made, [new])

    def test_start_and_finish_refuse_a_missing_token_and_a_failed_launch_leaves_no_run(self):
        self.add(1)
        token = self.store.reserve("card:p:1", now=1000.0, **LIMITS)["token"]
        with self.assertRaises(queue_store.QueueError):
            self.store.start("card:p:1", lambda t: "run", token=None)
        with self.assertRaises(queue_store.QueueError):
            self.store.finish("card:p:1", ok=True, token=None)
        with self.assertRaises(TypeError):
            self.store.finish("card:p:1", ok=True)

        def broken(t):
            raise OSError("no run")
        with self.assertRaises(OSError):
            self.store.start("card:p:1", broken, token=token)
        entry = self.store.entries()[0]
        self.assertEqual((entry["state"], entry["run"]), ("running", None))


class Reconcile(Base):
    def reconcile(self, now, exists=lambda token, run: False, expiry=600, retries=0):
        return self.store.reconcile(now=now, run_exists=exists, expiry=expiry, max_retries=retries)

    def test_a_reservation_of_a_crashed_start_is_released_after_the_expiry(self):
        self.add(1)
        self.store.reserve("card:p:1", now=1000.0, **LIMITS)
        self.reconcile(1599.0)
        self.assertEqual(self.store.entries()[0]["state"], "running")
        self.reconcile(1601.0)
        entry = self.store.entries()[0]
        self.assertEqual((entry["state"], entry["attempts"], entry["reserved_at"], entry["run"]), ("queued", 0, None, None))

    def test_a_reservation_whose_run_exists_is_kept(self):
        self.add(1)
        self.store.reserve("card:p:1", now=1000.0, **LIMITS)
        self.store.start("card:p:1", lambda token: "run-1", token=self.token("card:p:1"))
        self.reconcile(9999.0, exists=lambda token, run: run == "run-1")
        self.assertEqual(self.store.entries()[0]["state"], "running")

    def test_a_started_run_that_vanished_is_released_after_the_expiry(self):
        self.add(1)
        self.store.reserve("card:p:1", now=1000.0, **LIMITS)
        self.store.start("card:p:1", lambda token: "run-1", token=self.token("card:p:1"))
        self.reconcile(1601.0)
        self.assertEqual(self.store.entries()[0]["state"], "queued")

    def test_a_released_slot_can_be_reserved_again(self):
        self.add(1)
        self.store.reserve("card:p:1", now=1000.0, machine_limit=1, project_limit=None)
        self.reconcile(1601.0)
        self.assertIsNotNone(self.store.reserve("card:p:1", now=1602.0, machine_limit=1, project_limit=None))

    def test_a_failed_entry_stays_with_no_retries(self):
        self.add(1)
        self.store.reserve("card:p:1", now=1.0, **LIMITS)
        self.store.finish("card:p:1", ok=False, token=self.token("card:p:1"))
        self.reconcile(5000.0)
        self.assertEqual(self.store.entries()[0]["state"], "failed")

    def test_a_failed_entry_is_retried_max_retries_times_then_stays(self):
        self.add(1)
        states = []
        for round_ in range(3):
            self.store.reserve("card:p:1", now=1.0 + round_, **LIMITS)
            self.store.finish("card:p:1", ok=False, token=self.token("card:p:1"))
            self.reconcile(5000.0 + round_, retries=2)
            states.append(self.store.entries()[0]["state"])
        self.assertEqual(states, ["queued", "queued", "failed"])

    def test_a_manual_retry_requeues_a_failed_entry_only(self):
        self.add(1)
        with self.assertRaises(queue_store.QueueError):
            self.store.retry("card:p:1")
        self.store.reserve("card:p:1", now=1.0, **LIMITS)
        self.store.finish("card:p:1", ok=False, token=self.token("card:p:1"))
        self.assertEqual(self.store.retry("card:p:1")["state"], "queued")

    def test_done_and_ignored_entries_are_left_alone(self):
        self.add(1)
        self.add(2)
        self.store.reserve("card:p:1", now=1.0, **LIMITS)
        self.store.finish("card:p:1", ok=True, token=self.token("card:p:1"))
        self.store.ignore("card:p:2")
        self.reconcile(99999.0, retries=5)
        self.assertEqual([e["state"] for e in self.store.entries()], ["done", "ignored"])


if __name__ == "__main__":
    unittest.main()
