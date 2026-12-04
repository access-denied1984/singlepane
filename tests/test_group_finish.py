#!/usr/bin/env python3
"""The members of a delivery group finish with the group's one merge (local_delivery.settle_group): each member's
status goes through its own run's journal and is read back, a stop in the middle resumes from Git and the tracker with
no second merge or check, and a merge that waits for its live step finishes the members only after the step passed.
`doctor` names the live runs that are on the old batch path.

Real Git repositories in a temporary directory; the Hermes board and the tracker's port are the fakes of
test_batch_strategy.py.
"""
import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import doctor, kanban_run, local_delivery  # noqa: E402
import test_batch_strategy as strategy  # noqa: E402
from test_kanban_run import git  # noqa: E402
from test_local_delivery import FakeTracker  # noqa: E402


class StatusTracker(FakeTracker):
    """A tracker whose cards show a status: the journal reads it before and after its writes."""

    def status(self, number):
        return self.port.status[number]


class FinishCase(strategy.BatchCase):
    def setUp(self):
        super().setUp()
        self.tracker = StatusTracker(self.port)
        self.project = dataclasses.replace(self.project, statuses={"merged": "merged", "started": "in-progress"})

    def merges(self):
        return git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines()

    def journal_events(self, number):
        return [h["event"] for h in self.run_of(number).get("history") or []]


class MembersFinish(FinishCase):
    def test_the_members_runs_finish_with_the_group_merge(self):
        self.members_in()
        self.checker()
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual([self.run_of(n)["phase"] for n in (7, 8, 9)], ["MERGED"] * 3)
        self.assertEqual(self.statuses(), ["merged"] * 3)

    def test_a_member_status_goes_through_its_own_run_journal(self):
        self.members_in()
        self.checker()
        self.sweep()
        for number in (7, 8):
            run = self.run_of(number)
            self.assertEqual(run["last_written_status"], "merged")
            self.assertIsNone(run.get("status_write"))
            self.assertIn("merged", self.journal_events(number))

    def test_a_member_without_a_configured_status_is_still_settled_and_its_run_finishes(self):
        self.project = dataclasses.replace(self.project, statuses={})
        self.members_in()
        self.checker()
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual([self.run_of(n)["phase"] for n in (7, 8)], ["MERGED"] * 2)
        self.assertEqual(self.statuses(), ["merged"] * 3)

    def test_a_member_run_of_another_group_is_left_alone(self):
        self.members_in()
        other = self.run_of(7)
        other.update(id="acme-77", number=77, batch={"branch": "batch/other-2", "checker": False})
        kanban_run.save(self.state_dir, other)
        self.checker()
        self.sweep()
        self.assertEqual(self.run_of(77)["phase"], "IN_BATCH")


class Restart(FinishCase):
    def test_a_restart_after_the_merge_before_the_statuses_writes_only_the_missing_ones(self):
        self.members_in()
        s = self.checker()
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        [merge] = self.merges()
        # the state as a stop right after the merge left it: the merge is in Git, member 8 and the head lack their end
        lost = self.run_of(9)
        for key in ("merged", "merged_head", "verified", "verify", "last_written_status"):
            lost.pop(key, None)
        lost["phase"] = "RUNNING"
        kanban_run.save(self.state_dir, lost)
        member = self.run_of(8)
        for key in ("merged", "merged_head", "last_written_status"):
            member.pop(key, None)
        member["phase"] = "IN_BATCH"
        kanban_run.save(self.state_dir, member)
        self.port.status[8] = "in-progress"
        self.port.cards[8].update(open=True, settled=False)
        self.port.writes.clear()
        (Path(s["worktree"]) / "ok.flag").unlink()                  # a second check would fail
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(self.port.writes, [(8, "merged")])
        self.assertEqual(self.merges(), [merge])
        self.assertEqual([self.run_of(n)["phase"] for n in (7, 8, 9)], ["MERGED"] * 3)

    def test_a_status_write_that_stops_midway_resumes_where_it_stopped(self):
        self.members_in()
        self.checker()
        self.port.settle_fails[8] = 1
        self.assertEqual(self.sweep(), {"acme-9": "STATUS_PENDING"})
        [merge] = self.merges()
        self.assertEqual([self.run_of(n)["phase"] for n in (7, 8)], ["MERGED", "IN_BATCH"])
        self.assertEqual(self.statuses(), ["merged", "in-progress", "in-progress"])
        self.assertIsNotNone(self.run_of(8).get("status_write"))      # the interrupted write is journaled
        self.port.writes.clear()
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(self.port.writes, [(8, "merged"), (9, "merged")])
        self.assertEqual(self.merges(), [merge])
        self.assertEqual([self.run_of(n)["phase"] for n in (7, 8, 9)], ["MERGED"] * 3)
        self.assertIsNone(self.run_of(8).get("status_write"))

    def test_a_status_that_does_not_read_back_stops_the_call_and_is_repeated(self):
        self.members_in()
        self.checker()
        real = self.port.settle
        lost = []

        def settle(number, status, executor, hold=False):
            if number == 8 and not lost:       # the write returns but the card still shows it open
                lost.append(number)
                return None
            return real(number, status, executor, hold)
        with mock.patch.object(self.port, "settle", settle):
            self.assertEqual(self.sweep(), {"acme-9": "STATUS_PENDING"})
            self.assertEqual(self.run_of(8)["phase"], "IN_BATCH")
            self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(len(self.merges()), 1)
        self.assertEqual(self.run_of(8)["phase"], "MERGED")


class AwaitingTheStep(FinishCase):
    def setUp(self):
        super().setUp()
        self.port.live_lines = True       # the epic has a live step: no delivery path changed, so it follows the merge

    def test_a_merge_that_awaits_its_live_step_finishes_the_members_after_the_step_passes(self):
        self.members_in()
        s = self.checker()
        self.answer = "go"
        head = self.ref()
        self.sweep()
        self.assertEqual(len(self.merges()), 1)                       # merged with the owner's Yes; the step follows
        self.assertEqual([self.run_of(n)["phase"] for n in (7, 8)], ["IN_BATCH"] * 2)
        self.assertEqual(self.statuses(), ["in-progress"] * 3)
        self.sweep()
        self.assertEqual([self.run_of(n)["phase"] for n in (7, 8)], ["IN_BATCH"] * 2)
        self.step.says(head, "after")
        self.sweep()
        self.assertEqual([self.run_of(n)["phase"] for n in (7, 8, 9)], ["MERGED"] * 3)
        self.assertEqual(self.statuses(), ["merged"] * 3)
        self.assertEqual(len(self.merges()), 1)


class OldBatchPath(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="harness-doctor-"))
        self.addCleanup(__import__("shutil").rmtree, self.root, ignore_errors=True)
        git(self.root, "init", "-q", "-b", "master")
        self.state_dir = kanban_run.state_dir_of(self.root)
        kanban_run.runs_dir(self.state_dir).mkdir(parents=True)
        self.project = SimpleNamespace(name="a", repo=self.root)

    def run_file(self, name, **fields):
        (kanban_run.runs_dir(self.state_dir) / f"{name}.json").write_text(json.dumps({"id": name, **fields}))

    def test_a_live_run_on_the_old_batch_path_is_listed(self):
        self.run_file("a-9", phase="RUNNING", batch={"branch": "batch/q-1", "checker": True}, old_batch_path=True)
        ok, detail = doctor.old_batch_runs([self.project])()
        self.assertFalse(ok)
        self.assertIn("a-9", detail)
        self.assertIn("batch/q-1", detail)

    def test_nothing_is_said_without_a_live_old_batch_run(self):
        self.run_file("a-7", phase="IN_BATCH", batch={"branch": "batch/q-1", "checker": False})
        self.run_file("a-8", phase="MERGED", batch={"branch": "batch/q-1", "checker": True}, old_batch_path=True)
        self.run_file("a-9", phase="RUNNING", batch={"branch": "batch/q-1", "checker": True})
        self.assertEqual(doctor.old_batch_runs([self.project])(), (True, ""))

    def test_a_project_without_runs_is_silent(self):
        other = SimpleNamespace(name="b", repo=Path(tempfile.mkdtemp(prefix="harness-doctor-")))
        self.addCleanup(__import__("shutil").rmtree, other.repo, ignore_errors=True)
        self.assertEqual(doctor.old_batch_runs([other])(), (True, ""))

    def test_the_check_is_a_warning_of_the_doctor(self):
        project = SimpleNamespace(name="a", repo=self.root, delivery="local")
        machine = SimpleNamespace(pools={}, owner_channel="telegram", projects={"a": project})
        self.assertIn(("old batch path", False), [(name, blocking) for name, blocking, _ in doctor.checks(machine)])

    def test_the_old_path_marks_its_run(self):
        run = {"id": "a-9", "phase": "RUNNING", "number": 9, "batch": {"branch": "b", "checker": True}}
        local_delivery.mark_old_path(self.state_dir, run)
        self.assertTrue(json.loads((kanban_run.runs_dir(self.state_dir) / "a-9.json").read_text())["old_batch_path"])


if __name__ == "__main__":
    unittest.main()
