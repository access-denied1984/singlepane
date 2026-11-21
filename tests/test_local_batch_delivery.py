#!/usr/bin/env python3
"""The local delivery of a batch (batch_delivery.py) and the boundary of the live check (live_handoff.py).

A batch: tasks are merged one by one into the batch branch under `integration.lock` with a fence on the expected
head (`update-ref` with the old value), the status `in-batch` is written only after the Git readback, the check task
is taken last on the batch branch itself, the final tests and the scenario run on the batch head, then one merge into
the local target, the statuses of the members and the removal of the `Партия:` line. A stop midway is settled from Git
and the tracker without a second merge. The live step is handed to the main session only, bound to the SHA and the
lease; with no channel nothing is permitted.

Real Git repositories in a temporary directory; the tracker's batch port, the channel and the lease are fakes. No
game, no stand server, no real lease.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import batch_delivery, handoff, live_handoff, local_delivery  # noqa: E402
from test_kanban_run import ID, git  # noqa: E402

BRANCH = "batch/q-1"
EXECUTOR = "harness:acme-1"


class FakePort:
    """The tracker side of a batch as handoff.py promises it. Cards 1 and 2 are the batch's tasks, 3 is its check
    task (the last of the queue), 9 is a card of another batch, 10 holds the queue."""

    def __init__(self, git_reader=None):
        self.cards = {
            1: dict(task_id="B.1", title="First", status="in-progress", open=True, live=True, holder=EXECUTOR),
            2: dict(task_id="B.2", title="Second", status="in-progress", open=True, live=True, holder=EXECUTOR),
            3: dict(task_id="B.3", title="Check", status="in-progress", open=True, live=True, holder=EXECUTOR),
            9: dict(task_id="X.1", title="Foreign", status="in-progress", open=True, live=True, holder=EXECUTOR),
        }
        self.order = [1, 2, 3]
        self.branch = BRANCH
        self.writes = []                 # (number, status)
        self.dropped = 0
        self.fail = {}                   # status -> how many writes fail
        self.drop_fails = 0
        self.at_write = []               # what `git_reader` saw when a status was written
        self.git_reader = git_reader
        self.asked = []                  # (number, head) the owner was asked a word for
        self.words = {}                  # (number, head) -> the owner's word

    def batch(self, number):
        if number not in self.order or self.branch is None:
            return None
        members = tuple(handoff.Member(task_id=self.cards[n]["task_id"], number=n, title=self.cards[n]["title"],
                                       status=self.cards[n]["status"], open=self.cards[n]["open"],
                                       live=self.cards[n]["live"], holder=self.cards[n]["holder"])
                        for n in self.order)
        return handoff.BatchView(holder=10, branch=self.branch, members=members)

    def settle(self, number, status, executor):
        if self.fail.get(status):
            self.fail[status] -= 1
            raise handoff.SettlePending(f"#{number}: status {status} step failed, repeat the call")
        if self.git_reader:
            self.at_write.append((number, status, self.git_reader()))
        card = self.cards[number]
        if card["status"] != status:
            self.writes.append((number, status))
        card.update(status=status, holder=None, open=status not in ("merged", "verified-live"))

    def ask_word(self, number, head):
        if (number, head) not in self.asked:
            self.asked.append((number, head))

    def owner_word(self, number, head):
        return self.words.get((number, head)) if (number, head) in self.asked else None

    def drop_batch(self, holder):
        if self.drop_fails:
            self.drop_fails -= 1
            raise handoff.SettlePending("the body write failed")
        self.dropped += 1
        self.branch = None


class BatchCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-batch-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.origin = self.dir / "origin.git"
        git(self.dir, "init", "-q", "--bare", "-b", "master", str(self.origin))
        self.repo = self.dir / "repo"
        git(self.dir, "clone", "-q", str(self.origin), str(self.repo))
        (self.repo / ".git" / "info" / "exclude").write_text("/.worktrees\n")
        for name, text in (("x.py", "x = 1\n"), ("y.py", "y = 1\n"), ("README.md", "doc\n")):
            (self.repo / name).write_text(text)
        (self.repo / "server").mkdir()
        (self.repo / "server" / "app.py").write_text("app = 1\n")
        git(self.repo, "add", "-A")
        git(self.repo, *ID, "commit", "-q", "-m", "base")
        git(self.repo, "push", "-q", "origin", "master")
        git(self.repo, "branch", BRANCH, "master")
        self.origin_refs = git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)")
        self.port = FakePort(lambda: git(self.repo, "rev-parse", f"refs/heads/{BRANCH}"))
        self.identity = "anon <anon@localhost>"
        self.tests_run = []

    # ---- helpers

    def task(self, name, number, path="x.py", text="x = 2\n", ref=None):
        """A task worktree cut from the batch head, one commit with the task's trailer."""
        tree = self.repo / ".worktrees" / name
        git(self.repo, "worktree", "add", "-q", "-b", f"task/{name}", str(tree), BRANCH)
        card = self.port.cards[number]
        (tree / path).write_text(text)
        git(tree, "add", path)
        git(tree, *ID, "commit", "-q", "-m", f"feat: {name}\n\nTask: {ref or card['task_id'] + ' #' + str(number)}")
        return tree

    def integrate(self, tree, number, **kw):
        kw.setdefault("executor", EXECUTOR)
        return batch_delivery.integrate_member(self.repo, self.port, number, tree, branch=BRANCH,
                                               identity=self.identity, utc=True, wait=0.3, **kw)

    def ref(self, name=BRANCH):
        return git(self.repo, "rev-parse", f"refs/heads/{name}")

    def merges(self, name):
        return git(self.repo, "rev-list", "--merges", "--first-parent", name).splitlines()

    def both_in_batch(self):
        self.integrate(self.task("one", 1), 1)
        self.integrate(self.task("two", 2, path="y.py", text="y = 2\n"), 2)

    def checker(self):
        return batch_delivery.open_checker(self.repo, self.port, 3, self.repo / ".worktrees" / "check", branch=BRANCH)

    def deliver(self, tree, **kw):
        kw.setdefault("run_tests", lambda path: self.tests_run.append(str(path)) or True)
        return batch_delivery.deliver(self.repo, self.port, 3, branch=BRANCH, target="master", worktree=tree,
                                      executor=EXECUTOR, identity=self.identity, utc=True, wait=0.3, **kw)

    def evidence(self, sha, **kw):
        return live_handoff.Evidence(sha=sha, passed=kw.pop("passed", True),
                                     cleanup_complete=kw.pop("cleanup_complete", True))

    def status(self, number):
        return self.port.cards[number]["status"]


class IntegrateMember(BatchCase):
    def test_a_task_is_merged_into_the_batch_branch_only_and_in_batch_follows_the_readback(self):
        tree = self.task("one", 1)
        head, master = git(tree, "rev-parse", "HEAD"), self.ref("master")
        old = self.ref()
        merge = self.integrate(tree, 1)
        self.assertEqual(self.ref(), merge)
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^1"), old)
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^2"), head)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", merge), "Merge B.1 #1: First")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%an <%ae>", merge), self.identity)
        self.assertEqual(self.ref("master"), master)
        self.assertEqual(self.status(1), "in-batch")
        # the status was written when Git already showed the merge on the branch
        self.assertEqual(self.port.at_write, [(1, "in-batch", merge)])
        self.assertEqual(git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)"), self.origin_refs)

    def test_a_task_of_another_batch_is_refused_and_nothing_moves(self):
        tree = self.task("foreign", 9)
        before = self.ref()
        with self.assertRaises(batch_delivery.Foreign):
            self.integrate(tree, 9)
        self.assertEqual((self.ref(), self.port.writes), (before, []))

    def test_a_batch_line_that_names_another_branch_is_a_foreign_batch(self):
        tree = self.task("one", 1)
        self.port.branch = "batch/other-2"
        before = self.ref()
        with self.assertRaises(batch_delivery.Foreign):
            self.integrate(tree, 1)
        self.assertEqual((self.ref(), self.port.writes), (before, []))

    def test_the_check_task_is_not_merged_as_a_task(self):
        tree = self.task("check", 3)
        with self.assertRaises(batch_delivery.Foreign):
            self.integrate(tree, 3)

    def test_the_ref_that_is_not_the_expected_head_is_a_conflict_and_nothing_changes(self):
        tree = self.task("one", 1)
        stale = self.ref()
        self.integrate(self.task("two", 2, path="y.py", text="y = 2\n"), 2)
        moved = self.ref()
        with self.assertRaises(batch_delivery.RefMoved):
            self.integrate(tree, 1, expected=stale)
        self.assertEqual(self.ref(), moved)
        self.assertEqual(self.status(1), "in-progress")

    def test_the_ref_fence_holds_when_the_branch_moves_between_the_check_and_the_update(self):
        tree = self.task("one", 1)
        other = self.task("two", 2, path="y.py", text="y = 2\n")
        real = subprocess.run

        def racing(args, *a, **kw):
            if isinstance(args, list) and "commit-tree" in args and not getattr(racing, "done", False):
                racing.done = True       # a second integration lands exactly here
                git(self.repo, "update-ref", f"refs/heads/{BRANCH}", git(other, "rev-parse", "HEAD"))
            return real(args, *a, **kw)

        from unittest import mock
        with mock.patch.object(batch_delivery.subprocess, "run", racing):
            with self.assertRaises(batch_delivery.RefMoved):
                self.integrate(tree, 1)
        self.assertEqual(self.ref(), git(other, "rev-parse", "HEAD"))
        self.assertEqual(self.status(1), "in-progress")

    def test_a_branch_that_went_ahead_of_the_task_must_be_merged_into_it_first(self):
        tree = self.task("one", 1)
        self.integrate(self.task("two", 2, path="y.py", text="y = 2\n"), 2)
        before = self.ref()
        with self.assertRaises(batch_delivery.Stale):
            self.integrate(tree, 1)
        self.assertEqual((self.ref(), self.status(1)), (before, "in-progress"))
        git(tree, *ID, "merge", "-q", "-m", "Merge the batch\n\nTask: B.1 #1", BRANCH)
        merge = self.integrate(tree, 1)
        self.assertEqual(self.ref(), merge)

    def test_a_dirty_task_worktree_is_not_merged(self):
        tree = self.task("one", 1)
        (tree / "x.py").write_text("dirty\n")
        with self.assertRaises(batch_delivery.Refused):
            self.integrate(tree, 1)

    def test_a_commit_without_the_tasks_trailer_is_not_merged(self):
        tree = self.task("one", 1, ref="B.2 #2")
        before = self.ref()
        with self.assertRaises(batch_delivery.Refused):
            self.integrate(tree, 1)
        self.assertEqual(self.ref(), before)

    def test_the_batch_cannot_change_while_the_checker_worktree_is_open(self):
        self.both_in_batch()
        tree = self.task("late", 1, path="x.py", text="x = 3\n")
        self.checker()
        before = self.ref()
        with self.assertRaises(batch_delivery.CheckerOpen):
            self.integrate(tree, 1)
        self.assertEqual(self.ref(), before)

    def test_a_taken_lock_makes_the_integration_wait_and_change_nothing(self):
        tree = self.task("one", 1)
        common = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        before = self.ref()
        with local_delivery.exclusive(common / "integration.lock", 1):
            with self.assertRaises(batch_delivery.Waiting):
                self.integrate(tree, 1)
        self.assertEqual((self.ref(), self.status(1)), (before, "in-progress"))

    def test_a_failed_status_write_is_finished_by_the_repeat_without_a_second_merge(self):
        tree = self.task("one", 1)
        self.port.fail["in-batch"] = 1
        with self.assertRaises(batch_delivery.StatusPending) as stopped:
            self.integrate(tree, 1)
        merge = self.ref()
        self.assertEqual(stopped.exception.merge, merge)
        self.assertEqual(self.status(1), "in-progress")        # neither finished nor freed by a guess
        again = self.integrate(tree, 1)
        self.assertEqual((again, self.ref()), (merge, merge))
        self.assertEqual(len(self.merges(BRANCH)), 1)
        self.assertEqual(self.status(1), "in-batch")

    def test_a_repeat_after_a_complete_integration_changes_nothing(self):
        tree = self.task("one", 1)
        merge = self.integrate(tree, 1)
        self.assertEqual(self.integrate(tree, 1), merge)
        self.assertEqual(len(self.merges(BRANCH)), 1)
        self.assertEqual(self.port.writes, [(1, "in-batch")])


class Checker(BatchCase):
    def test_the_checker_is_not_taken_before_the_others_are_in_batch(self):
        self.integrate(self.task("one", 1), 1)
        with self.assertRaises(batch_delivery.NotReady) as stopped:
            self.checker()
        self.assertIn("B.2", str(stopped.exception))
        self.assertFalse((self.repo / ".worktrees" / "check").exists())

    def test_the_checker_is_taken_on_the_batch_branch_itself_once_the_others_are_ready(self):
        self.both_in_batch()
        tree = self.checker()
        self.assertEqual(git(tree, "branch", "--show-current"), BRANCH)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), self.ref())

    def test_a_closed_member_does_not_hold_the_checker(self):
        self.integrate(self.task("one", 1), 1)
        self.port.cards[2].update(status="merged", open=False)
        self.checker()

    def test_only_the_last_card_of_the_queue_is_the_checker(self):
        self.both_in_batch()
        with self.assertRaises(batch_delivery.Foreign):
            batch_delivery.open_checker(self.repo, self.port, 2, self.repo / ".worktrees" / "c2", branch=BRANCH)

    def test_a_second_checker_worktree_is_refused_by_git_and_leaves_one(self):
        self.both_in_batch()
        self.checker()
        with self.assertRaises(batch_delivery.CheckerOpen):
            batch_delivery.open_checker(self.repo, self.port, 3, self.repo / ".worktrees" / "c2", branch=BRANCH)


class Evidence(BatchCase):
    def commit_on_batch(self, tree, path, text):
        (tree / path).write_text(text)
        git(tree, "add", path)
        git(tree, *ID, "commit", "-q", "-m", f"fix: {path}\n\nTask: B.3 #3")

    def test_an_evidence_of_the_same_head_is_valid(self):
        head = self.ref()
        self.assertTrue(batch_delivery.evidence_valid(self.repo, self.evidence(head), head))

    def test_an_unfinished_or_failed_evidence_is_never_valid(self):
        head = self.ref()
        self.assertFalse(batch_delivery.evidence_valid(self.repo, self.evidence(head, passed=False), head))
        self.assertFalse(batch_delivery.evidence_valid(self.repo, self.evidence(head, cleanup_complete=False), head))
        self.assertFalse(batch_delivery.evidence_valid(self.repo, None, head))

    def test_a_later_commit_outside_the_delivery_paths_keeps_it_and_one_inside_voids_it(self):
        self.both_in_batch()
        tree = self.checker()
        seen = self.ref()
        self.commit_on_batch(tree, "x.py", "x = 5\n")
        self.assertTrue(batch_delivery.evidence_valid(self.repo, self.evidence(seen), self.ref()))
        self.commit_on_batch(tree, "server/app.py", "app = 2\n")
        self.assertFalse(batch_delivery.evidence_valid(self.repo, self.evidence(seen), self.ref()))

    def test_a_commit_that_changes_a_delivery_file_by_markdown_only_does_not_void_it(self):
        self.both_in_batch()
        tree = self.checker()
        seen = self.ref()
        self.commit_on_batch(tree, "README.md", "doc 2\n")
        self.assertTrue(batch_delivery.evidence_valid(self.repo, self.evidence(seen), self.ref()))

    def test_an_evidence_of_a_sha_that_is_not_an_ancestor_is_void(self):
        self.both_in_batch()
        git(self.repo, "checkout", "-q", "-b", "side", "master")
        (self.repo / "y.py").write_text("y = 77\n")
        git(self.repo, "add", "y.py")
        git(self.repo, *ID, "commit", "-q", "-m", "side")
        other = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "master")
        self.assertFalse(batch_delivery.evidence_valid(self.repo, self.evidence(other), self.ref()))

    def test_delivery_paths_follow_the_runbook_table(self):
        touched = batch_delivery.delivery_of
        self.assertEqual(touched(["addon/a.lua", "node/lib/addon-exclude.txt"]), {"addon"})
        self.assertEqual(touched(["server/a.ts", "web/x", "stand/server-agent/agent.py", "stand/observability/y"]),
                         {"server"})
        self.assertEqual(touched(["server/README.md", "docs/x.py", "stand/server-agent/other.py"]), set())
        self.assertEqual(touched(["unlocker/u.c", "package.json"]), {"addon", "server"})


class Deliver(BatchCase):
    def all_live_none(self):
        for card in self.port.cards.values():
            card["live"] = False

    def test_a_plain_batch_is_tested_merged_into_master_and_every_member_is_merged(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        head = self.ref()
        result = self.deliver(tree)
        self.assertEqual(result.phase, "MERGED")
        self.assertEqual(self.tests_run, [str(tree)])
        merge = self.merges("master")[0]
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^2"), head)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", merge), "Merge B.3 #3: Check")
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["merged"] * 3)
        self.assertEqual(self.port.dropped, 1)
        self.assertEqual(git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)"), self.origin_refs)

    def test_the_batch_line_goes_after_every_status_and_a_status_follows_the_merge(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        self.port.at_write.clear()
        order = []
        real_drop, real_settle = self.port.drop_batch, self.port.settle
        self.port.drop_batch = lambda holder: (order.append("drop"), real_drop(holder))
        self.port.settle = lambda n, s, e: (order.append((n, s)), real_settle(n, s, e))
        self.deliver(tree)
        self.assertEqual(order, [(1, "merged"), (2, "merged"), (3, "merged"), "drop"])

    def test_failing_final_tests_merge_nothing_and_write_nothing(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        master = self.ref("master")
        with self.assertRaises(batch_delivery.TestsFailed):
            self.deliver(tree, run_tests=lambda path: False)
        self.assertEqual((self.ref("master"), self.port.dropped), (master, 0))
        self.assertEqual([self.status(n) for n in (1, 2)], ["in-batch"] * 2)

    def test_the_checker_is_last_and_a_member_not_in_batch_stops_the_delivery(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        self.port.cards[2].update(status="in-progress")      # a member came back to work after the checker opened
        with self.assertRaises(batch_delivery.NotReady):
            self.deliver(tree)
        self.assertEqual(self.tests_run, [])

    def test_a_worktree_that_is_not_the_batch_branch_is_refused(self):
        self.all_live_none()
        self.both_in_batch()
        git(self.repo, "worktree", "add", "-q", "-b", "task/elsewhere", str(self.repo / ".worktrees" / "e"), "master")
        with self.assertRaises(batch_delivery.Foreign):
            self.deliver(self.repo / ".worktrees" / "e")
        self.assertEqual(self.tests_run, [])

    def test_a_head_that_changed_while_the_tests_ran_is_not_merged(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        master = self.ref("master")

        def moving(path):
            (Path(path) / "x.py").write_text("x = 9\n")
            git(path, "add", "x.py")
            git(path, *ID, "commit", "-q", "-m", "fix\n\nTask: B.3 #3")
            return True

        with self.assertRaises(batch_delivery.Stale):
            self.deliver(tree, run_tests=moving)
        self.assertEqual((self.ref("master"), self.port.dropped), (master, 0))

    def test_the_ref_that_moves_after_the_tests_is_a_fence_and_nothing_is_merged(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        master = self.ref("master")
        git(self.repo, "branch", "side", "master")

        def tests(path):
            git(self.repo, "update-ref", f"refs/heads/{BRANCH}", git(self.repo, "rev-parse", "side"))
            return True

        with self.assertRaises(batch_delivery.Stale):
            self.deliver(tree, run_tests=tests)
        self.assertEqual(self.ref("master"), master)

    def test_a_dirty_main_tree_or_one_off_the_target_waits_and_merges_nothing(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        (self.repo / "stray.txt").write_text("x")
        with self.assertRaises(batch_delivery.Waiting):
            self.deliver(tree)
        (self.repo / "stray.txt").unlink()
        git(self.repo, "checkout", "-q", "-b", "elsewhere")
        with self.assertRaises(batch_delivery.Waiting):
            self.deliver(tree)
        git(self.repo, "checkout", "-q", "master")
        self.assertEqual(self.merges("master"), [])

    def test_a_conflict_with_master_is_aborted_and_master_is_untouched(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        (self.repo / "x.py").write_text("x = 100\n")
        git(self.repo, "add", "x.py")
        git(self.repo, *ID, "commit", "-q", "-m", "master moved")
        master = self.ref("master")
        with self.assertRaises(batch_delivery.Conflict) as stopped:
            self.deliver(tree)
        self.assertIn("x.py", str(stopped.exception))
        self.assertEqual((self.ref("master"), git(self.repo, "status", "--porcelain")), (master, ""))

    def test_a_stop_in_the_middle_of_the_statuses_is_finished_without_a_second_merge(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        self.port.fail["merged"] = 0
        calls = {"n": 0}
        real = self.port.settle

        def flaky(number, status, executor):
            calls["n"] += 1
            if calls["n"] == 2:
                raise handoff.SettlePending("the second write failed")
            return real(number, status, executor)

        self.port.settle = flaky
        with self.assertRaises(batch_delivery.StatusPending):
            self.deliver(tree)
        merges = self.merges("master")
        self.assertEqual(len(merges), 1)
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["merged", "in-batch", "in-progress"])
        self.assertEqual(self.port.dropped, 0)          # the batch line stays until every status is written
        self.port.settle = real
        result = self.deliver(tree)
        self.assertEqual(result.phase, "MERGED")
        self.assertEqual(self.merges("master"), merges)
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["merged"] * 3)
        self.assertEqual(self.port.dropped, 1)
        self.assertEqual(self.tests_run, [str(tree)])    # the recovery does not test or merge again

    def test_a_failed_removal_of_the_batch_line_is_repeated_alone(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        self.port.drop_fails = 1
        with self.assertRaises(batch_delivery.StatusPending):
            self.deliver(tree)
        merges = self.merges("master")
        self.deliver(tree)
        self.assertEqual((self.merges("master"), self.port.dropped), (merges, 1))

    def test_a_delivery_that_touches_the_delivery_paths_needs_a_live_check_of_the_current_head(self):
        self.integrate(self.task("one", 1, path="server/app.py", text="app = 2\n"), 1)
        self.integrate(self.task("two", 2, path="y.py", text="y = 2\n"), 2)
        tree = self.checker()
        head = self.ref()
        for evidence in (None, self.evidence(head, passed=False), self.evidence(head, cleanup_complete=False),
                         self.evidence(git(self.repo, "rev-parse", "master"))):
            with self.assertRaises(batch_delivery.EvidenceMissing):
                self.deliver(tree, evidence=evidence)
        self.assertEqual((self.merges("master"), self.tests_run), ([], []))      # not even the tests: nothing to follow
        result = self.deliver(tree, evidence=self.evidence(head))
        self.assertEqual((result.phase, result.mode), ("MERGED", "before"))
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["verified-live"] * 3)

    def test_a_stale_live_check_is_not_used_after_the_head_changed_in_a_delivery_path(self):
        self.integrate(self.task("one", 1, path="server/app.py", text="app = 2\n"), 1)
        self.integrate(self.task("two", 2, path="y.py", text="y = 2\n"), 2)
        tree = self.checker()
        seen = self.ref()
        (tree / "server" / "app.py").write_text("app = 3\n")
        git(tree, "add", "server/app.py")
        git(tree, *ID, "commit", "-q", "-m", "fix\n\nTask: B.3 #3")
        with self.assertRaises(batch_delivery.EvidenceMissing):
            self.deliver(tree, evidence=self.evidence(seen))
        self.assertEqual(self.merges("master"), [])
        self.deliver(tree, evidence=self.evidence(self.ref()))
        self.assertEqual(len(self.merges("master")), 1)

    def test_a_batch_outside_the_delivery_paths_waits_for_the_owner_word_before_the_merge(self):
        self.both_in_batch()
        tree = self.checker()
        head, master = self.ref(), self.ref("master")
        result = self.deliver(tree)
        self.assertEqual((result.phase, result.mode), ("PAUSED", "after"))
        self.assertEqual((self.ref("master"), self.status(3)), (master, "awaiting-merge"))
        self.assertEqual((self.port.dropped, self.port.asked), (0, [(3, head)]))     # the owner is asked for this head
        self.assertEqual(self.deliver(tree).phase, "PAUSED")             # still waiting, still nothing merged
        self.assertEqual((self.merges("master"), self.port.asked), ([], [(3, head)]))   # and asked once

    def test_a_flag_is_no_owner_word_only_the_trackers_word_for_this_head_is(self):
        self.both_in_batch()
        tree = self.checker()
        with self.assertRaises(TypeError):
            self.deliver(tree, owner_word=True)
        head = self.ref()
        self.deliver(tree)
        self.port.words[(3, "0" * 40)] = "Слово владельца: влей"      # a word for another head
        self.assertEqual(self.deliver(tree).phase, "PAUSED")
        self.assertEqual(self.merges("master"), [])
        self.port.words[(3, head)] = "Слово владельца: влей"
        self.assertEqual(self.deliver(tree).phase, "LIVE_PENDING")

    def test_a_word_for_the_old_head_does_not_merge_a_head_that_changed(self):
        self.both_in_batch()
        tree = self.checker()
        old = self.ref()
        self.deliver(tree)
        self.port.words[(3, old)] = "Слово владельца: влей"
        (tree / "x.py").write_text("x = 8\n")
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "-m", "fix\n\nTask: B.3 #3")
        self.assertEqual(self.deliver(tree).phase, "PAUSED")
        self.assertEqual(self.merges("master"), [])
        self.assertEqual(self.port.asked, [(3, old), (3, self.ref())])

    def merged_after_the_word(self):
        self.both_in_batch()
        tree = self.checker()
        self.deliver(tree)
        self.port.words[(3, self.ref())] = "Слово владельца: влей"
        self.assertEqual(self.deliver(tree).phase, "LIVE_PENDING")
        return self.merges("master")[0]

    def test_after_the_owner_word_it_merges_then_awaits_the_live_check_then_verifies_it(self):
        merged = self.merged_after_the_word()
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["awaiting-live-check"] * 3)
        self.assertEqual(self.port.dropped, 1)
        for evidence in (None, self.evidence(merged, passed=False), self.evidence(merged, cleanup_complete=False),
                         self.evidence(git(self.repo, "rev-parse", "master^1"))):
            with self.assertRaises(batch_delivery.EvidenceMissing):
                batch_delivery.finish_live(self.repo, self.port, 3, branch=BRANCH, executor=EXECUTOR, evidence=evidence)
        self.assertEqual(self.status(3), "awaiting-live-check")
        batch_delivery.finish_live(self.repo, self.port, 3, branch=BRANCH, executor=EXECUTOR,
                                   evidence=self.evidence(merged))
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["verified-live"] * 3)

    def test_a_target_that_moved_in_a_delivery_path_after_the_check_voids_it(self):
        merged = self.merged_after_the_word()
        (self.repo / "server" / "app.py").write_text("app = 99\n")
        git(self.repo, "add", "server/app.py")
        git(self.repo, *ID, "commit", "-q", "-m", "someone else's server change")
        with self.assertRaises(batch_delivery.EvidenceMissing):
            batch_delivery.finish_live(self.repo, self.port, 3, branch=BRANCH, executor=EXECUTOR,
                                       evidence=self.evidence(merged))
        self.assertEqual(self.status(3), "awaiting-live-check")

    def test_a_target_that_moved_outside_the_delivery_paths_keeps_the_check(self):
        merged = self.merged_after_the_word()
        (self.repo / "README.md").write_text("doc 2\n")
        git(self.repo, "add", "README.md")
        git(self.repo, *ID, "commit", "-q", "-m", "docs")
        batch_delivery.finish_live(self.repo, self.port, 3, branch=BRANCH, executor=EXECUTOR,
                                   evidence=self.evidence(merged))
        self.assertEqual(self.status(3), "verified-live")

    def test_finishing_the_live_check_twice_writes_nothing_the_second_time(self):
        merged = self.merged_after_the_word()
        for _ in range(2):
            batch_delivery.finish_live(self.repo, self.port, 3, branch=BRANCH, executor=EXECUTOR,
                                       evidence=self.evidence(merged))
        self.assertEqual(self.port.writes.count((3, "verified-live")), 1)

    def test_classification_follows_the_runbook_table(self):
        member = lambda live: handoff.Member("A.1", 1, "t", "in-batch", True, live, None)       # noqa: E731
        self.assertEqual(batch_delivery.classify([member(False)], set()), "plain")
        self.assertEqual(batch_delivery.classify([member(False)], {"server"}), "plain")
        self.assertEqual(batch_delivery.classify([member(True)], {"server"}), "before")
        self.assertEqual(batch_delivery.classify([member(True), member(False)], set()), "after")


class Handoff(BatchCase):
    """The live step goes to the main session only, bound to a SHA and a lease; no channel, no permission."""

    NOW = 1_000_000.0
    SESSION = "hermes:main-1"

    def prepared(self):
        self.both_in_batch()
        head = self.ref()
        steps = [live_handoff.Step("lease", "lease", "lease.py acquire <request>", "farm_container:ct1", "ids printed"),
                 live_handoff.Step("game", "game", "play the scenario", "farm_container:ct1", "state matches"),
                 live_handoff.Step("read", "read", "lease.py status", "farm_container:ct1", "no open lease")]
        return live_handoff.prepare(self.repo, branch=BRANCH, holder=self.SESSION, steps=steps,
                                    store=self.dir / "live"), head

    def lease(self, **kw):
        base = dict(id="L1", holder=self.SESSION, expires_at=self.NOW + 600, released=False)
        base.update(kw)
        return live_handoff.Lease(**base)

    def allow(self, handoff_, step="game", channel=None, **kw):
        """The gate with a stand-in channel installed (the real one does not exist: `_channel` is `NO_CHANNEL`)."""
        from unittest import mock
        kw.setdefault("session", self.SESSION)
        kw.setdefault("lease", self.lease())
        with mock.patch.object(live_handoff, "_channel", Channel() if channel is None else channel):
            return live_handoff.authorize(handoff_, step=step, repo=self.repo, now=self.NOW, **kw)

    def test_the_handoff_is_bound_to_the_head_and_names_the_commands_and_the_resource(self):
        prepared, head = self.prepared()
        self.assertEqual((prepared.sha, prepared.branch, prepared.holder), (head, BRANCH, self.SESSION))
        again = live_handoff.load(self.dir / "live", BRANCH)
        self.assertEqual(again, prepared)
        self.assertEqual(again.steps[1].command, "play the scenario")

    def test_a_valid_step_of_the_main_session_with_a_channel_and_a_live_lease_is_permitted(self):
        prepared, _ = self.prepared()
        self.assertTrue(self.allow(prepared))

    def test_with_no_channel_nothing_is_permitted_by_default(self):
        prepared, _ = self.prepared()
        for step in ("lease", "game", "read"):
            with self.assertRaises(live_handoff.Denied) as denied:
                live_handoff.authorize(prepared, step=step, session=self.SESSION, repo=self.repo, now=self.NOW,
                                       lease=self.lease())
            self.assertIn("channel", str(denied.exception))
        with self.assertRaises(live_handoff.Denied):
            self.allow(prepared, channel=live_handoff.NO_CHANNEL)

    def test_a_caller_cannot_bring_its_own_channel_or_its_own_label_of_who_it_is(self):
        prepared, _ = self.prepared()
        with self.assertRaises(TypeError):
            live_handoff.authorize(prepared, step="game", session=self.SESSION, repo=self.repo, now=self.NOW,
                                   lease=self.lease(), channel=Channel())
        with self.assertRaises(TypeError):
            live_handoff.authorize(prepared, step="game", actor="main-session", repo=self.repo, now=self.NOW,
                                   lease=self.lease())

    def test_nothing_of_the_harness_but_the_gate_itself_asks_for_a_live_effect(self):
        root = Path(__file__).resolve().parent.parent / "agent_harness"
        users = [p.name for p in root.glob("*.py") if p.name != "live_handoff.py"
                 and re.search(r"^\s*(from\s+\S*live_handoff|import\s+\S*live_handoff|from\s+\.\s+import\s+.*live_handoff)",
                               p.read_text(), re.M)]
        self.assertEqual(users, [])
    def test_a_background_session_is_denied_the_game_the_stand_server_and_the_lease(self):
        prepared, _ = self.prepared()
        for session in ("background", "worker", "", None, "hermes:other"):
            for step in ("lease", "game", "read"):
                with self.assertRaises(live_handoff.Denied) as denied:
                    self.allow(prepared, step=step, session=session)
                self.assertIn("main session", str(denied.exception))

    def test_a_step_that_is_not_in_the_prepared_scenario_is_denied(self):
        prepared, _ = self.prepared()
        with self.assertRaises(live_handoff.Denied):
            self.allow(prepared, step="rm-everything")

    def test_a_moved_head_denies_the_step(self):
        prepared, _ = self.prepared()
        tree = self.checker()
        (tree / "x.py").write_text("x = 7\n")
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "-m", "fix\n\nTask: B.3 #3")
        with self.assertRaises(live_handoff.Denied) as denied:
            self.allow(prepared)
        self.assertIn("head", str(denied.exception))

    def test_an_expired_lease_denies_the_game_but_the_lease_step_itself_needs_none(self):
        prepared, _ = self.prepared()
        for lease in (self.lease(expires_at=self.NOW - 1), self.lease(expires_at=self.NOW), self.lease(released=True),
                      self.lease(holder="hermes:other"), None):
            with self.assertRaises(live_handoff.Denied) as denied:
                self.allow(prepared, step="game", lease=lease)
            self.assertIn("lease", str(denied.exception))
        self.assertTrue(self.allow(prepared, step="lease", lease=None))
        self.assertTrue(self.allow(prepared, step="read", lease=None))

    def test_a_step_on_the_sessions_own_grant_copy_needs_no_lease_as_the_runbook_says(self):
        self.both_in_batch()
        steps = [live_handoff.Step("own", "game", "play it", "grant:12", "state matches"),
                 live_handoff.Step("farm", "game", "play it", "farm_container:ct1", "state matches"),
                 live_handoff.Step("odd", "game", "play it", "prod_server:main", "state matches")]
        prepared = live_handoff.prepare(self.repo, branch=BRANCH, holder=self.SESSION, steps=steps,
                                        store=self.dir / "live")
        self.assertTrue(self.allow(prepared, step="own", lease=None))
        with self.assertRaises(live_handoff.Denied):
            self.allow(prepared, step="farm", lease=None)
        self.assertTrue(self.allow(prepared, step="farm"))
        with self.assertRaises(live_handoff.Denied) as denied:           # a resource kind nobody named: deny by default
            self.allow(prepared, step="odd")
        self.assertIn("resource", str(denied.exception))

    def test_a_step_with_an_effect_nobody_named_cannot_be_prepared(self):
        with self.assertRaises(ValueError):
            live_handoff.prepare(self.repo, branch=BRANCH, holder=self.SESSION, store=self.dir / "live",
                                 steps=[live_handoff.Step("x", "format-disk", "rm", "grant:1", "")])

    def test_a_channel_that_says_no_denies_even_a_valid_step(self):
        prepared, _ = self.prepared()
        with self.assertRaises(live_handoff.Denied):
            self.allow(prepared, channel=Channel(allowed=False))

    def test_a_result_of_a_moved_head_or_with_unfinished_cleanup_is_not_an_evidence(self):
        prepared, head = self.prepared()
        good = live_handoff.record_result(prepared, self.repo, sha=head, passed=True, cleanup_complete=True)
        self.assertEqual(good, live_handoff.Evidence(sha=head, passed=True, cleanup_complete=True))
        with self.assertRaises(live_handoff.Denied):
            live_handoff.record_result(prepared, self.repo, sha=head, passed=True, cleanup_complete=False)
        with self.assertRaises(live_handoff.Denied):
            live_handoff.record_result(prepared, self.repo, sha=git(self.repo, "rev-parse", "master"), passed=True,
                                       cleanup_complete=True)

    def test_a_failed_scenario_is_recorded_as_failed_not_as_missing(self):
        prepared, head = self.prepared()
        evidence = live_handoff.record_result(prepared, self.repo, sha=head, passed=False, cleanup_complete=True)
        self.assertFalse(evidence.passed)
        self.assertFalse(batch_delivery.evidence_valid(self.repo, evidence, head))

    def test_the_module_never_runs_a_command_of_the_scenario(self):
        prepared, _ = self.prepared()
        from unittest import mock
        real, seen = subprocess.run, []

        def spy(args, *a, **kw):
            seen.append(args)
            return real(args, *a, **kw)

        with mock.patch.object(live_handoff.subprocess, "run", spy):
            self.assertTrue(self.allow(prepared))
            self.assertTrue(self.allow(prepared, step="lease", lease=None))
        self.assertTrue(seen and all(args[0] == "git" and "rev-parse" in args for args in seen), seen)


class Channel:
    """The channel that permits effects; a stand-in: the real one does not exist yet."""

    def __init__(self, allowed=True):
        self.allowed = allowed

    def permits(self, handoff_, step):
        return self.allowed


class Boundary(unittest.TestCase):
    def test_production_acme_stays_a_preview(self):
        from agent_harness import config
        project = config.Project(name="acme", repo="/x", key="acme", target="master", delivery="preview")
        with self.assertRaises(batch_delivery.Refused):
            batch_delivery.require_local(project)
        batch_delivery.require_local(config.Project(name="t", repo="/x", key="t", target="master", delivery="local"))

    def test_the_batch_modules_never_touch_the_remote_or_the_lease_tool(self):
        for name in ("batch_delivery.py", "live_handoff.py"):
            text = (Path(__file__).resolve().parent.parent / "agent_harness" / name).read_text()
            for word in ("push", "fetch", "lease.py\"", "gh(", "ssh", "pct "):
                self.assertNotIn(f"git(repo, \"{word}", text)
            self.assertNotIn("\"push\"", text)
            self.assertNotIn("\"fetch\"", text)


if __name__ == "__main__":
    unittest.main()
