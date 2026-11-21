#!/usr/bin/env python3
"""A batch inside the local delivery strategy (`delivery = "local"`): the ordinary start and sweep deliver the eligible
members of a batch into the batch branch, the check task is last, on the batch branch itself, and shows WAITING while
a live check or the owner's word is missing; a stop after the merge is settled from Git without a second merge.

Real Git repositories in a temporary directory; the Hermes board and the tracker's port are fakes. Everything goes
through `kanban_run.start` and `kanban_run.sweep` (what `harness kanban start` and `sweep` call): nothing here calls
`batch_delivery` itself.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import handoff, kanban_run  # noqa: E402
from test_kanban_run import ID, git  # noqa: E402
from test_local_delivery import FakeHandoff, FakeTracker, LocalCase  # noqa: E402

BRANCH = "batch/q-1"
NAMES = {7: ("B.1", "First"), 8: ("B.2", "Second"), 9: ("B.3", "Check")}


class BatchHandoff(FakeHandoff):
    """The tracker's port with a batch of cards 7 and 8 and the check card 9, as the adapter promises it: a member's
    `look` has no live step of its own (its live check is the check card's), a batch view says whether a card has one."""

    def __init__(self):
        super().__init__()
        self.cards = {n: dict(title=title, reference=f"{task_id} #{n}", open=True, live=False, holder=None,
                              takeable=True, settled=False) for n, (task_id, title) in NAMES.items()}
        self.status = {n: "ready" for n in NAMES}
        self.branch = BRANCH
        self.live_lines = False          # the cards' own live-check lines
        self.dropped, self.asked, self.words, self.settle_fails = 0, [], {}, {}
        self.writes = []

    def claim(self, number, executor):
        super().claim(number, executor)
        self.status[number] = "in-progress"

    def batch(self, number):
        if self.branch is None:
            return None
        return handoff.BatchView(7, self.branch, tuple(
            handoff.Member(NAMES[n][0], n, NAMES[n][1], self.status[n], self.cards[n]["open"], self.live_lines,
                           self.cards[n]["holder"]) for n in NAMES))

    def settle(self, number, status, executor, hold=False):
        if self.settle_fails.get(number):
            self.settle_fails[number] -= 1
            raise handoff.SettlePending(f"#{number}: the status write failed")
        if self.status[number] != status:
            self.writes.append((number, status))
        closed = status in ("merged", "verified-live")
        self.status[number] = status
        self.cards[number].update(holder=executor if hold else None, open=not closed, settled=closed)

    def ask_word(self, number, head):
        if (number, head) not in self.asked:
            self.asked.append((number, head))

    def owner_word(self, number, head):
        return self.words.get((number, head)) if (number, head) in self.asked else None

    def drop_batch(self, holder):
        self.dropped += 1
        self.branch = None


class BatchCase(LocalCase):
    def setUp(self):
        super().setUp()
        self.port = BatchHandoff()
        self.tracker = FakeTracker(self.port)
        git(self.repo, "branch", BRANCH, "master")

    def ref(self, name=BRANCH):
        return git(self.repo, "rev-parse", f"refs/heads/{name}")

    def run_of(self, number):
        return kanban_run.load(self.state_dir, f"acme-{number}")

    def work(self, number, path="x.py", text="x = 2\n"):
        """The member's worker: one commit with the card's trailer, the board task done. No `ok.flag`: a member runs no
        check of its own."""
        s = self.start(number)
        tree = Path(s["worktree"])
        (tree / path).write_text(text)
        git(tree, "add", path)
        git(tree, *ID, "commit", "-q", "-m", f"feat: card {number}\n\nTask: {self.port.cards[number]['reference']}")
        self.board_set(s["tasks"][-1], "done")
        return s

    def sweep(self):
        return kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                self.sent.append, open_pr=self.no_pr)

    def members_in(self):
        self.work(7)
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH"})
        self.work(8, "y.py", "y = 2\n")
        self.assertEqual(self.sweep(), {"acme-8": "IN_BATCH"})

    def checker(self):
        """The check task's run, its worker done: the check file stands in the worktree (the project check)."""
        s = self.start(9)
        (Path(s["worktree"]) / "ok.flag").write_text("")
        self.board_set(s["tasks"][-1], "done")
        return s

    def statuses(self):
        return [self.port.status[n] for n in (7, 8, 9)]


class Members(BatchCase):
    def test_a_member_starts_from_the_batch_head_not_from_master(self):
        s = self.start(7)
        self.assertEqual(s["batch"], {"branch": BRANCH, "checker": False})
        self.assertEqual(git(s["worktree"], "rev-parse", "HEAD"), self.ref())
        self.assertEqual(self.port.claims, [(7, "harness:acme-7")])

    def test_a_member_is_merged_into_the_batch_branch_by_the_sweep_with_no_check_of_its_own(self):
        master, remote = self.ref("master"), self.refs(self.origin)
        s = self.work(7)
        head = git(s["worktree"], "rev-parse", "HEAD")
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH"})
        merge = self.ref()
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^2"), head)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", merge), "Merge B.1 #7: First")
        self.assertEqual((self.ref("master"), self.refs(self.origin)), (master, remote))
        self.assertEqual(self.port.status[7], "in-batch")
        self.assertEqual(self.run_of(7)["merged"], merge)
        self.assertEqual(self.port.finished, [])          # the single-card finish is not the batch's

    def test_a_sweep_again_changes_nothing(self):
        self.work(7)
        self.sweep()
        merge = self.ref()
        self.assertEqual(self.sweep(), {})
        self.assertEqual((self.ref(), self.port.writes), (merge, [(7, "in-batch")]))

    def test_a_failed_status_write_is_finished_by_the_next_sweep_without_a_second_merge(self):
        self.port.settle_fails[7] = 1
        self.work(7)
        self.assertEqual(self.sweep(), {"acme-7": "STATUS_PENDING"})
        merge = self.ref()
        self.assertEqual(self.port.status[7], "in-progress")      # neither free nor finished by a guess
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH"})
        self.assertEqual((self.ref(), len(git(self.repo, "rev-list", "--merges", BRANCH).splitlines())), (merge, 1))
        self.assertEqual(self.port.status[7], "in-batch")

    def test_a_batch_that_went_ahead_goes_back_to_the_worker_as_a_merge_into_its_branch(self):
        self.work(7)
        s8 = self.work(8, "y.py", "y = 2\n")
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH", "acme-8": "VERIFY_FIX"})   # 8 was cut before 7 landed
        self.assertIn(BRANCH, json.loads(self.log.read_text().splitlines()[-1])[self.last_body_index()])
        tree = Path(s8["worktree"])
        git(tree, *ID, "merge", "-q", "-m", f"Merge the batch\n\nTask: {self.port.cards[8]['reference']}", BRANCH)
        self.board_set(self.run_of(8)["tasks"][-1], "done")
        self.assertEqual(self.sweep(), {"acme-8": "IN_BATCH"})
        self.assertEqual(self.port.status[8], "in-batch")

    def last_body_index(self):
        return json.loads(self.log.read_text().splitlines()[-1]).index("--body") + 1

    def test_a_card_of_no_batch_is_still_delivered_as_before_and_a_live_card_still_refused(self):
        self.port.branch = None
        self.port.cards[7].update(live=True)
        with self.assertRaisesRegex(kanban_run.KanbanError, "live"):
            self.start(7)

    def test_a_batch_whose_branch_does_not_exist_is_not_started(self):
        git(self.repo, "branch", "-D", BRANCH)
        with self.assertRaisesRegex(kanban_run.KanbanError, "batch"):
            self.start(7)
        self.assertEqual(self.port.claims, [])
        self.assertFalse((self.repo / ".worktrees" / "acme-7").exists())


class Checker(BatchCase):
    def test_the_check_task_is_not_started_before_the_others_are_in_the_batch(self):
        self.work(7)
        self.sweep()
        with self.assertRaisesRegex(kanban_run.KanbanError, "B.2"):
            self.start(9)
        self.assertEqual(self.port.claims, [(7, "harness:acme-7")])         # nothing claimed, nothing made
        self.assertFalse((self.repo / ".worktrees" / "acme-9").exists())

    def test_the_check_task_works_on_the_batch_branch_itself(self):
        self.members_in()
        s = self.start(9)
        self.assertEqual((s["branch"], s["batch"]), (BRANCH, {"branch": BRANCH, "checker": True}))
        self.assertEqual(git(s["worktree"], "branch", "--show-current"), BRANCH)

    def test_a_failed_start_of_the_check_task_never_deletes_the_batch_branch(self):
        self.members_in()
        head = self.ref()
        self.project = self.project.__class__(**{**self.project.__dict__, "prepare": "false"})
        with self.assertRaises(kanban_run.KanbanError):
            self.start(9)
        self.assertEqual(self.ref(), head)

    def test_a_batch_without_live_steps_is_tested_and_merged_into_master_and_every_status_follows(self):
        self.members_in()
        self.checker()
        head = self.ref()
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        merge = git(self.repo, "rev-list", "--merges", "--first-parent", "-1", "master")
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^2"), head)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", merge), "Merge B.3 #9: Check")
        self.assertEqual(self.statuses(), ["merged"] * 3)
        self.assertEqual(self.port.dropped, 1)
        self.assertEqual(self.run_of(9)["merged"], merge)
        self.assert_remote_untouched()

    def test_a_crash_after_the_batch_line_went_is_settled_from_git_without_a_second_merge_or_check(self):
        self.members_in()
        s = self.checker()
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        merges = git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines()
        lost = self.run_of(9)                       # the state as it was before the merge was recorded
        for key in ("merged", "merged_head", "verified", "verify"):
            lost.pop(key, None)
        lost["phase"] = "RUNNING"
        kanban_run.save(self.state_dir, lost)
        (Path(s["worktree"]) / "ok.flag").unlink()           # a second check would fail
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(self.run_of(9)["phase"], "MERGED")
        self.assertEqual(git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines(), merges)
        self.assertEqual(self.statuses(), ["merged"] * 3)

    def test_a_failing_final_check_goes_back_to_the_worker_and_merges_nothing(self):
        self.members_in()
        s = self.checker()
        (Path(s["worktree"]) / "ok.flag").unlink()
        master = self.ref("master")
        self.assertEqual(self.sweep(), {"acme-9": "VERIFY_FIX"})
        self.assertEqual((self.ref("master"), self.statuses()), (master, ["in-batch", "in-batch", "in-progress"]))

class Live(BatchCase):
    """A batch with live steps: the live check cannot be brought by anything the harness trusts, so it never merges
    before it and never marks the live check done."""

    def setUp(self):
        super().setUp()
        self.port.live_lines = True

    def touch_server(self):
        """A delivery path changed in the batch: the live check belongs before the merge."""
        (self.repo / "server").mkdir(exist_ok=True)
        (self.repo / "server" / "app.py").write_text("app = 1\n")
        git(self.repo, "add", "server/app.py")
        git(self.repo, *ID, "commit", "-q", "-m", "server")
        git(self.repo, "branch", "-f", BRANCH, "master")

    def test_a_live_check_before_the_merge_shows_waiting_and_merges_nothing(self):
        self.touch_server()
        self.work(7, "server/app.py", "app = 2\n")
        self.sweep()
        self.work(8, "y.py", "y = 2\n")
        self.sweep()
        self.checker()
        master = self.ref("master")
        self.assertEqual(self.sweep(), {})
        s = self.run_of(9)
        self.assertEqual(s["phase"], "RUNNING")
        self.assertIn("live", s["waiting"])
        self.assertEqual((self.ref("master"), self.statuses()), (master, ["in-batch", "in-batch", "in-progress"]))
        told = len(self.sent)
        self.assertEqual(self.sweep(), {})                   # the owner hears it once
        self.assertEqual(len(self.sent), told)
        self.assertEqual(self.port.dropped, 0)

    def test_a_batch_outside_the_delivery_paths_waits_for_the_owner_word_then_merges_and_awaits_the_live_check(self):
        self.members_in()
        self.checker()
        head = self.ref()
        master = self.ref("master")
        self.assertEqual(self.sweep(), {})
        s = self.run_of(9)
        self.assertEqual((s["phase"], self.ref("master"), self.port.status[9]), ("RUNNING", master, "awaiting-merge"))
        self.assertIn("слов", s["waiting"])
        self.assertEqual(self.port.asked, [(9, head)])
        self.assertEqual(self.sweep(), {})
        self.assertEqual(self.port.asked, [(9, head)])       # asked once
        self.port.words[(9, head)] = "Слово владельца: влей"
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(self.statuses(), ["awaiting-live-check"] * 3)
        self.assertNotIn("verified-live", [status for _, status in self.port.writes])
        self.assertEqual(self.run_of(9)["live_pending"], True)
        self.assertTrue(any("Живая проверка ещё не выполнена" in text for text in self.sent))

    def test_a_status_that_fails_midway_after_the_checkers_merge_is_finished_without_a_second_merge_or_check(self):
        self.port.live_lines = False
        self.members_in()
        self.checker()
        self.port.settle_fails[8] = 1
        self.assertEqual(self.sweep(), {"acme-9": "STATUS_PENDING"})
        merges = git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines()
        self.assertEqual(len(merges), 1)
        self.assertEqual(self.statuses(), ["merged", "in-batch", "in-progress"])
        self.assertEqual(self.port.dropped, 0)
        (Path(self.run_of(9)["worktree"]) / "ok.flag").unlink()          # a second check would fail
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines(), merges)
        self.assertEqual(self.statuses(), ["merged"] * 3)
        self.assertEqual(self.port.dropped, 1)


if __name__ == "__main__":
    unittest.main()
