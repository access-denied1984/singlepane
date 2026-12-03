#!/usr/bin/env python3
"""The library under the batch strategy (batch_delivery.py), tested on its own: the merge of a task into the batch
branch under `integration.lock` with a fence on the head, the check task taken last on the branch itself, the final
tests, the merge into the target, the statuses read back and a stop after the merge finished from Git without a second
merge. The live check is the harness step `qa` (qa_role.py): before the merge where the table says so, after the
owner's Yes (`approvals.gate`) otherwise; a result counts only for the head it was made on. The strategy that calls it (start, sweep, planner) is tested in test_batch_strategy.py.

Real Git repositories in a temporary directory; the tracker's batch port is a fake. No game, no stand server, no lease.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import batch_delivery, qa_role, handoff, local_delivery  # noqa: E402
from test_kanban_run import ID, git  # noqa: E402

BRANCH = "batch/q-1"
EXECUTOR = "harness:acme-1"
# the project's table of deliveries (projects/<name>.toml `deliveries`); the core knows none by name
TABLE = {"addon": ("addon/", "node/lib/addon-exclude.txt", "unlocker/"),
         "server": ("server/", "web/", "package.json", "stand/server-agent/agent.py", "stand/observability/")}


class FakeCheck:
    """The step `qa` as the library sees it: `(head, stage) -> Verdict | None` (None: the QA is still at it).
    `answers[(head, stage)]` is what the QA returned; `raises` is raised once by the next call."""

    def __init__(self):
        self.calls, self.answers, self.raises = [], {}, []

    def __call__(self, head, stage):
        self.calls.append((head, stage))
        if self.raises:
            raise self.raises.pop(0)
        return self.answers.get((head, stage))

    def says(self, head, stage, outcome="pass", evidence="screens 1-3", sha=None):
        self.answers[(head, stage)] = qa_role.Verdict(sha or head, stage, outcome, evidence)


class FakeGate:
    """`approvals.gate` bound to a head: `go`, `wait` or `stop`."""

    def __init__(self):
        self.asked, self.answer = [], "wait"

    def __call__(self, head):
        self.asked.append(head)
        return self.answer


class FakePort:
    """The tracker side of a batch as handoff.py promises it. Cards 1 and 2 are the batch's tasks, 3 is its check
    task (the last of the batch), 9 is a card of another batch, 10 is the epic."""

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
        self.fail = {}                   # status -> how many writes fail
        self.at_write = []               # what `git_reader` saw when a status was written
        self.git_reader = git_reader

    @property
    def dropped(self):
        """1 once every member is closed: the epic is closed by its subtasks and the batch is gone."""
        return int(all(not self.cards[n]["open"] for n in self.order))

    def batch(self, number):
        if number not in self.order or self.branch is None or self.dropped:
            return None
        members = tuple(handoff.Member(task_id=self.cards[n]["task_id"], number=n, title=self.cards[n]["title"],
                                       open=self.cards[n]["open"], live=self.cards[n]["live"],
                                       holder=self.cards[n]["holder"])
                        for n in self.order)
        return handoff.BatchView(epic=10, branch=self.branch, members=members, live=False)

    def settle(self, number, status, executor, hold=False):
        if self.fail.get(status):
            self.fail[status] -= 1
            raise handoff.SettlePending(f"#{number}: status {status} step failed, repeat the call")
        if self.git_reader:
            self.at_write.append((number, status, self.git_reader()))
        card = self.cards[number]
        if card["status"] != status:
            self.writes.append((number, status))
        card.update(status=status, holder=executor if hold else None, open=status != "merged")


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
        self.check, self.gate = FakeCheck(), FakeGate()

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
        return batch_delivery.integrate_member(self.repo, self.port, number, tree, branch=BRANCH, target="master",
                                               identity=self.identity, utc=True, wait=0.3, **kw)

    def ref(self, name=BRANCH):
        return git(self.repo, "rev-parse", f"refs/heads/{name}")

    def merges(self, name):
        return git(self.repo, "rev-list", "--merges", "--first-parent", name).splitlines()

    def both_in_batch(self):
        self.integrate(self.task("one", 1), 1)
        self.integrate(self.task("two", 2, path="y.py", text="y = 2\n"), 2)

    def checker(self):
        return batch_delivery.open_checker(self.repo, self.port, 3, self.repo / ".worktrees" / "qa", branch=BRANCH,
                                           target="master")

    def deliver(self, tree, **kw):
        kw.setdefault("run_tests", lambda path: self.tests_run.append(str(path)) or True)
        kw.setdefault("qa", self.check)
        kw.setdefault("gate", self.gate)
        kw.setdefault("deliveries", TABLE)
        return batch_delivery.deliver(self.repo, self.port, 3, branch=BRANCH, target="master", worktree=tree,
                                      executor=EXECUTOR, identity=self.identity, utc=True, wait=0.3, **kw)

    def status(self, number):
        return self.port.cards[number]["status"]


class RetirementCheckpoint(BatchCase):
    def test_pending_and_failed_do_not_release_the_edge_and_pass_is_bound_to_the_batch_head(self):
        from singlepane.core import checkpoint, kanban_run

        self.both_in_batch()
        tree = self.repo / ".worktrees" / "two"
        state_dir = batch_delivery.common_dir(self.repo) / "harness"
        project = SimpleNamespace(repo=self.repo, key="acme", stand={"adapter": "allocation_server", "url": "https://allocation.test"})
        scenario = "Восстановить данные до удаления."
        port = SimpleNamespace(checkpoint=lambda number: scenario)
        run = {"id": "acme-2", "ref": "ACME-2", "title": "Proof", "phase": "RUNNING", "number": 2,
               "worktree": str(tree), "batch": {"branch": BRANCH, "checker": False}}
        head = self.ref()

        def ask(project, state_dir, s, tracker, qa, *, workspace, **kwargs):
            self.assertEqual(git(workspace, "rev-parse", "HEAD"), head)

            def step(sha, stage):
                s["qa"] = {"sha": sha, "stage": stage, "allocation": "a-1", "task": "t_qa"}
                return self.check(sha, stage)

            return step

        def run_qa():
            with patch.object(local_delivery, "step_of", side_effect=ask):
                return local_delivery.member_checkpoint(project, state_dir, run, None, port, lambda text: None,
                                                        scenario, None)

        self.assertEqual(run_qa(), "RUNNING")
        self.check.says(head, checkpoint.STAGE, outcome="fail")
        self.assertEqual(run_qa(), "RUNNING")
        self.assertNotIn("checkpoint_proof", run)
        self.check.says(head, checkpoint.STAGE)
        self.assertIsNone(run_qa())
        kanban_run.save(state_dir, run)
        metadata = {"sha": head, "verdict": "pass", "stage": checkpoint.STAGE,
                    "allocationId": "a-1", "evidence": ["restored"]}
        accepted = checkpoint.reader(project, read_board=lambda task: {
            "task": {"id": task, "status": "done"}, "runs": [{"outcome": "completed", "metadata": metadata}]})
        self.assertTrue(accepted(2, BRANCH, scenario))
        self.assertFalse(accepted(2, BRANCH, scenario + " Изменение."))
        metadata["verdict"] = "fail"
        self.assertFalse(accepted(2, BRANCH, scenario))
        metadata["verdict"] = "pass"
        git(self.repo, "branch", "-f", BRANCH, f"{head}^1")
        self.assertFalse(accepted(2, BRANCH, scenario))

    def test_retirement_cannot_integrate_on_top_of_an_unproved_batch_change(self):
        from singlepane.core import checkpoint
        self.port.order = [1, 2, 9, 3]
        self.integrate(self.task("first", 1), 1)
        base = self.ref()
        candidate = self.task("retirement", 2, path="y.py", text="y = 2\n")
        head = git(candidate, "rev-parse", "HEAD")
        review = {"runs": [{"profile": "reviewer", "outcome": "completed", "metadata": {
            "retirement": {"base": base, "head": head, "replacementUnchanged": True}}}]}
        self.assertTrue(checkpoint.retirement_review(review, "reviewer", base, head))
        self.assertFalse(checkpoint.retirement_review(review, "worker", base, head))
        self.assertFalse(checkpoint.retirement_review(review, "reviewer", base, "changed head"))
        advanced = self.integrate(self.task("unrelated", 9, path="README.md", text="next\n"), 9)
        state_dir = batch_delivery.common_dir(self.repo) / "harness"
        project = SimpleNamespace(repo=self.repo, key="acme", commit_author=self.identity, utc=True)
        run = {"id": "acme-2", "ref": "ACME-2", "title": "Retirement", "phase": "RUNNING", "number": 2,
               "worktree": str(candidate), "target": "master", "retirement_base": base,
               "retirement_reviewed_head": head, "batch": {"branch": BRANCH, "checker": False}}
        with (patch.object(local_delivery.handoff, "build", return_value=self.port),
              patch.object(self.port, "checkpoint_dependencies", return_value=(1,), create=True),
              patch.object(self.port, "checkpoint_blockers", return_value=(), create=True)):
            self.assertEqual(local_delivery.deliver_batch(project, state_dir, run, None, lambda _: None, head),
                             "WAITING_OWNER")
        self.assertEqual(self.ref(), advanced)
        self.assertNotIn("y = 2", git(self.repo, "show", f"{BRANCH}:y.py"))

    def test_cleanup_pending_does_not_settle_cards_or_repeat_the_merge(self):
        self.both_in_batch()
        tree = self.checker()
        head = self.ref()
        self.gate.answer = "go"
        self.check.says(head, "after")
        calls = []

        def finalize(sha):
            calls.append(sha)
            if len(calls) == 1:
                raise qa_role.AllocationOpen("closing")

        with self.assertRaisesRegex(batch_delivery.CheckPending, "closing"):
            self.deliver(tree, finalize=finalize)
        merged = self.ref("master")
        self.assertTrue(self.merges("master"))
        self.assertEqual(self.port.writes, [])
        self.assertEqual(self.deliver(tree, finalize=finalize).phase, "MERGED")
        self.assertEqual(self.ref("master"), merged)
        self.assertEqual(calls, [head, head])


class IntegrateMember(BatchCase):
    def test_a_task_is_merged_into_the_batch_branch_only_and_stays_with_its_run(self):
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
        self.assertEqual((self.status(1), self.port.cards[1]["holder"], self.port.writes), ("in-progress", EXECUTOR, []))
        self.assertTrue(batch_delivery.in_batch(self.repo, BRANCH, "master", "B.1 #1"))
        self.assertFalse(batch_delivery.in_batch(self.repo, BRANCH, "master", "B.2 #2"))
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
        tree = self.task("qa", 3)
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

    def test_a_repeat_after_a_complete_integration_changes_nothing(self):
        tree = self.task("one", 1)
        merge = self.integrate(tree, 1)
        self.assertEqual(self.integrate(tree, 1), merge)
        self.assertEqual(len(self.merges(BRANCH)), 1)
        self.assertEqual(self.port.writes, [])


class Checker(BatchCase):
    def test_the_checker_is_not_taken_before_the_others_are_in_batch(self):
        self.integrate(self.task("one", 1), 1)
        with self.assertRaises(batch_delivery.NotReady) as stopped:
            self.checker()
        self.assertIn("B.2", str(stopped.exception))
        self.assertFalse((self.repo / ".worktrees" / "qa").exists())

    def test_the_checker_is_taken_on_the_batch_branch_itself_once_the_others_are_ready(self):
        self.both_in_batch()
        tree = self.checker()
        self.assertEqual(git(tree, "branch", "--show-current"), BRANCH)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), self.ref())

    def test_a_closed_member_does_not_hold_the_checker(self):
        self.integrate(self.task("one", 1), 1)
        self.port.cards[2].update(status="merged", open=False, holder=None)
        self.checker()

    def test_only_the_last_card_of_the_queue_is_the_checker(self):
        self.both_in_batch()
        with self.assertRaises(batch_delivery.Foreign):
            batch_delivery.open_checker(self.repo, self.port, 2, self.repo / ".worktrees" / "c2", branch=BRANCH,
                                         target="master")

    def test_a_second_checker_worktree_is_refused_by_git_and_leaves_one(self):
        self.both_in_batch()
        self.checker()
        with self.assertRaises(batch_delivery.CheckerOpen):
            batch_delivery.open_checker(self.repo, self.port, 3, self.repo / ".worktrees" / "c2", branch=BRANCH,
                                         target="master")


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

    def test_every_member_is_finished_in_the_order_of_the_batch_by_the_executor_that_holds_it(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        self.port.cards[1]["holder"] = "harness:acme-1"
        self.port.cards[2]["holder"] = "harness:acme-2"
        order = []
        real = self.port.settle
        self.port.settle = lambda n, s, e: (order.append((n, s, e)), real(n, s, e))
        self.deliver(tree)
        self.assertEqual(order, [(1, "merged", "harness:acme-1"), (2, "merged", "harness:acme-2"),
                                 (3, "merged", EXECUTOR)])

    def test_failing_final_tests_merge_nothing_and_write_nothing(self):
        self.all_live_none()
        self.both_in_batch()
        tree = self.checker()
        master = self.ref("master")
        with self.assertRaises(batch_delivery.TestsFailed):
            self.deliver(tree, run_tests=lambda path: False)
        self.assertEqual((self.ref("master"), self.port.dropped), (master, 0))
        self.assertEqual([self.status(n) for n in (1, 2)], ["in-progress"] * 2)

    def test_the_last_card_is_last_and_a_member_that_is_in_no_batch_stops_the_delivery(self):
        self.all_live_none()
        self.integrate(self.task("one", 1), 1)
        self.port.cards[2].update(open=False, holder=None)
        tree = self.checker()
        self.port.cards[2].update(open=True)      # a member closed meanwhile is open again and was never merged in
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
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["merged", "in-progress", "in-progress"])
        self.assertEqual(self.port.dropped, 0)          # the epic closes with its last subtask
        self.port.settle = real
        result = self.deliver(tree)
        self.assertEqual(result.phase, "MERGED")
        self.assertEqual(self.merges("master"), merges)
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["merged"] * 3)
        self.assertEqual(self.port.dropped, 1)
        self.assertEqual(self.tests_run, [str(tree)])    # the recovery does not test or merge again

    # ---- the table of deliveries is the project's, not the core's

    def test_the_core_knows_no_delivery_path_and_no_special_live_case(self):
        self.assertFalse(hasattr(batch_delivery, "DELIVERIES"))
        self.assertFalse(hasattr(batch_delivery, "LiveBlocked"))

    def test_delivery_paths_follow_the_table_the_project_gives(self):
        touched = batch_delivery.delivery_of
        self.assertEqual(touched(["addon/a.lua", "node/lib/addon-exclude.txt"], TABLE), {"addon"})
        self.assertEqual(touched(["server/a.ts", "web/x", "stand/server-agent/agent.py", "stand/observability/y"], TABLE),
                         {"server"})
        self.assertEqual(touched(["server/README.md", "docs/x.py", "stand/server-agent/other.py"], TABLE), set())
        self.assertEqual(touched(["unlocker/u.c", "package.json"], TABLE), {"addon", "server"})
        self.assertEqual(touched(["server/a.ts"], {}), set())              # a project with no table touches none
        self.assertEqual(touched(["lib/a.ts"], {"lib": ("lib/",)}), {"lib"})   # and any table is as good

    # ---- the check before the merge (a live step and a changed delivery path)

    def before_the_merge(self):
        self.integrate(self.task("one", 1, path="server/app.py", text="app = 2\n"), 1)
        self.integrate(self.task("two", 2, path="y.py", text="y = 2\n"), 2)
        return self.checker()

    def test_a_check_before_the_merge_is_asked_after_the_tests_and_merges_nothing_while_it_runs(self):
        tree = self.before_the_merge()
        head, master = self.ref(), self.ref("master")
        result = self.deliver(tree)
        self.assertEqual((result.phase, result.mode), ("CHECKING", "before"))
        self.assertEqual(self.check.calls, [(head, "before")])
        self.assertEqual(self.tests_run, [str(tree)])              # the final run comes first, the scenario after it
        self.assertEqual((self.ref("master"), self.port.dropped, self.gate.asked), (master, 0, []))
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["in-progress", "in-progress", "in-progress"])

    def test_a_passed_check_of_this_head_lets_the_merge_through_and_every_member_is_merged_live(self):
        tree = self.before_the_merge()
        head = self.ref()
        self.check.says(head, "before")
        result = self.deliver(tree)
        self.assertEqual((result.phase, result.mode), ("MERGED", "before"))
        self.assertEqual(git(self.repo, "rev-parse", f"{self.merges('master')[0]}^2"), head)
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["merged"] * 3)
        self.assertEqual((self.port.dropped, self.gate.asked), (1, []))     # the owner's Yes belongs to the other mode

    def master_goes_ahead(self, path, text="other = 1\n"):
        (self.repo / path).parent.mkdir(exist_ok=True)
        (self.repo / path).write_text(text)
        git(self.repo, "add", path)
        git(self.repo, *ID, "commit", "-q", "-m", f"other work in {path}")

    def test_a_change_of_master_in_a_delivery_path_after_the_check_voids_it_and_merges_nothing(self):
        tree = self.before_the_merge()
        head = self.ref()
        self.check.says(head, "before")
        self.master_goes_ahead("server/other.py")           # the tested head never met this change
        master = self.ref("master")
        with self.assertRaises(batch_delivery.Stale) as stopped:
            self.deliver(tree)
        self.assertIn("server/other.py", str(stopped.exception))
        self.assertEqual((self.ref("master"), self.merges("master"), self.port.dropped), (master, [], 0))
        self.assertNotIn("merged", [w[1] for w in self.port.writes])

    def test_a_change_of_master_outside_the_delivery_paths_does_not_void_the_check(self):
        tree = self.before_the_merge()
        self.check.says(self.ref(), "before")
        self.master_goes_ahead("notes.txt")
        self.assertEqual(self.deliver(tree).phase, "MERGED")

    def test_a_failed_check_merges_nothing_and_carries_the_evidence(self):
        tree = self.before_the_merge()
        master = self.ref("master")
        self.check.says(self.ref(), "before", "fail", "the door stays shut")
        with self.assertRaises(batch_delivery.QaFailed) as stopped:
            self.deliver(tree)
        self.assertIn("the door stays shut", str(stopped.exception))
        self.assertEqual((self.ref("master"), self.port.dropped), (master, 0))
        self.assertEqual([self.status(n) for n in (1, 2)], ["in-progress"] * 2)

    def test_a_result_made_on_another_head_is_refused_and_nothing_is_merged(self):
        tree = self.before_the_merge()
        master = self.ref("master")
        self.check.says(self.ref(), "before", sha="0" * 40)         # the QA reports a head that is not this one
        with self.assertRaises(batch_delivery.Stale):
            self.deliver(tree)
        self.assertEqual((self.merges("master"), self.ref("master")), ([], master))

    def test_a_result_of_the_other_stage_is_not_the_result_of_this_one(self):
        tree = self.before_the_merge()
        head = self.ref()
        self.check.answers[(head, "before")] = qa_role.Verdict(head, "after", "pass", "x")
        with self.assertRaises(batch_delivery.Stale):
            self.deliver(tree)
        self.assertEqual(self.merges("master"), [])

    def test_a_head_that_moved_while_the_check_ran_is_refused_for_the_old_result(self):
        tree = self.before_the_merge()
        old = self.ref()
        self.check.says(old, "before")
        real = self.check.__call__

        def moving(head, stage):
            out = real(head, stage)
            (tree / "x.py").write_text("x = 8\n")
            git(tree, "add", "x.py")
            git(tree, *ID, "commit", "-q", "-m", "fix\n\nTask: B.3 #3")
            return out

        with self.assertRaises(batch_delivery.Stale):
            self.deliver(tree, qa=moving)
        self.assertEqual(self.merges("master"), [])
        self.assertNotEqual(self.ref(), old)

    def test_a_lease_that_ran_out_voids_the_result_and_the_next_call_asks_again(self):
        tree = self.before_the_merge()
        head = self.ref()
        self.check.raises.append(qa_role.LeaseLost("allocation a-1 expired"))
        with self.assertRaises(batch_delivery.QaLeaseLost):
            self.deliver(tree)
        self.assertEqual(self.merges("master"), [])
        self.check.says(head, "before")
        self.assertEqual(self.deliver(tree).phase, "MERGED")
        self.assertEqual(self.check.calls, [(head, "before")] * 2)

    def test_a_step_that_cannot_answer_stops_the_delivery_with_its_reason(self):
        tree = self.before_the_merge()
        self.check.raises.append(qa_role.QaError("no qa profile"))
        with self.assertRaises(batch_delivery.QaBroken) as stopped:
            self.deliver(tree)
        self.assertIn("no qa profile", str(stopped.exception))
        self.assertEqual(self.merges("master"), [])

    def test_the_check_is_not_asked_before_the_tests_pass(self):
        tree = self.before_the_merge()
        with self.assertRaises(batch_delivery.TestsFailed):
            self.deliver(tree, run_tests=lambda path: False)
        self.assertEqual(self.check.calls, [])

    def test_the_check_is_not_asked_while_a_member_is_not_in_the_batch(self):
        self.integrate(self.task("one", 1, path="server/app.py", text="app = 2\n"), 1)
        self.port.cards[2].update(open=False, holder=None)
        tree = self.checker()
        self.port.cards[2].update(open=True)
        with self.assertRaises(batch_delivery.NotReady):
            self.deliver(tree)
        self.assertEqual((self.check.calls, self.tests_run), ([], []))

    def test_the_check_is_not_asked_for_a_card_of_another_batch(self):
        tree = self.before_the_merge()
        with self.assertRaises(batch_delivery.Foreign):
            batch_delivery.deliver(self.repo, self.port, 9, branch=BRANCH, target="master", worktree=tree,
                                   executor=EXECUTOR, run_tests=lambda p: True, qa=self.check, gate=self.gate,
                                   deliveries=TABLE)
        self.assertEqual(self.check.calls, [])

    def test_a_stop_after_a_merge_that_was_checked_is_finished_without_a_second_merge_check_or_test_run(self):
        tree = self.before_the_merge()
        head = self.ref()
        self.check.says(head, "before")
        self.port.fail["merged"] = 1
        with self.assertRaises(batch_delivery.StatusPending):
            self.deliver(tree)
        merges = self.merges("master")
        self.assertEqual(len(merges), 1)
        self.assertEqual(self.deliver(tree).phase, "MERGED")
        self.assertEqual((self.merges("master"), self.tests_run, self.check.calls),
                         (merges, [str(tree)], [(head, "before")]))
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["merged"] * 3)

    # ---- the owner's Yes (approvals.gate) and the check after the merge

    def test_a_batch_outside_the_delivery_paths_waits_for_the_gate_before_the_merge(self):
        self.both_in_batch()
        tree = self.checker()
        head, master = self.ref(), self.ref("master")
        result = self.deliver(tree)
        self.assertEqual((result.phase, result.mode), ("PAUSED", "after"))
        self.assertEqual((self.ref("master"), self.status(3)), (master, "in-progress"))
        self.assertEqual((self.port.dropped, self.gate.asked, self.check.calls), (0, [head], []))
        self.assertEqual(self.deliver(tree).phase, "PAUSED")              # still waiting, still nothing merged
        self.assertEqual(self.merges("master"), [])

    def test_no_from_the_gate_stops_the_delivery_and_merges_nothing(self):
        self.both_in_batch()
        tree = self.checker()
        self.gate.answer = "stop"
        with self.assertRaises(batch_delivery.Declined):
            self.deliver(tree)
        self.assertEqual((self.merges("master"), self.port.dropped), ([], 0))

    def test_the_gate_is_asked_for_the_head_that_is_tested_so_an_answer_for_an_old_head_is_not_this_ones(self):
        self.both_in_batch()
        tree = self.checker()
        old = self.ref()
        self.deliver(tree)
        (tree / "x.py").write_text("x = 8\n")
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "-m", "fix\n\nTask: B.3 #3")
        self.assertEqual(self.deliver(tree).phase, "PAUSED")
        self.assertEqual(self.gate.asked, [old, self.ref()])

    def merged_after_the_gate(self):
        self.both_in_batch()
        tree = self.checker()
        self.gate.answer = "go"
        head = self.ref()
        result = self.deliver(tree)
        self.assertEqual((result.phase, result.mode), ("LIVE_PENDING", "after"))
        return tree, head

    def test_after_a_yes_it_merges_awaits_the_check_of_the_head_and_keeps_the_members_with_the_run(self):
        tree, head = self.merged_after_the_gate()
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["in-progress", "in-progress", "in-progress"])
        self.assertEqual((len(self.merges("master")), self.port.dropped, self.check.calls), (1, 0, [(head, "after")]))

    def test_the_check_after_the_merge_that_passes_merges_every_member_and_the_epic_closes(self):
        tree, head = self.merged_after_the_gate()
        merges = self.merges("master")
        self.check.says(head, "after")
        result = self.deliver(tree)
        self.assertEqual((result.phase, result.mode), ("MERGED", "after"))
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["merged"] * 3)
        self.assertEqual((self.port.dropped, self.merges("master"), self.tests_run), (1, merges, [str(tree)]))
        self.assertEqual(self.deliver(tree).mode, "settled")              # a repeat writes nothing

    def test_a_stop_in_the_final_statuses_is_continued_and_never_reopens_a_card_that_is_merged(self):
        tree, head = self.merged_after_the_gate()
        self.check.says(head, "after")
        real, failed = self.port.settle, []

        def settle(number, status, executor, hold=False):
            if number == 2 and status == "merged" and not failed:
                failed.append(number)
                raise handoff.SettlePending("the write of #2 failed")
            return real(number, status, executor, hold=hold)
        self.port.settle = settle
        with self.assertRaises(batch_delivery.StatusPending):
            self.deliver(tree)
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["merged", "in-progress", "in-progress"])
        mark = len(self.port.writes)
        self.assertEqual(self.deliver(tree).phase, "MERGED")
        self.assertEqual(self.port.writes[mark:], [(2, "merged"), (3, "merged")])   # card 1 untouched
        self.assertEqual((self.port.dropped, len(self.merges("master"))), (1, 1))

    def test_a_failed_check_after_the_merge_leaves_the_members_with_the_run_and_says_so(self):
        tree, head = self.merged_after_the_gate()
        self.check.says(head, "after", "fail", "no gold")
        with self.assertRaises(batch_delivery.QaFailed) as stopped:
            self.deliver(tree)
        self.assertEqual(stopped.exception.merged, self.merges("master")[0])
        self.assertEqual([self.status(n) for n in (1, 2, 3)], ["in-progress", "in-progress", "in-progress"])
        self.assertEqual(self.port.dropped, 0)

    def test_nothing_here_ever_marks_a_check_done_that_was_not_brought_for_this_head(self):
        tree, head = self.merged_after_the_gate()
        self.check.says(head, "after", sha="1" * 40)
        with self.assertRaises(batch_delivery.Stale):
            self.deliver(tree)
        self.assertNotIn("merged", [w[1] for w in self.port.writes])

    def test_a_flag_is_no_gate_and_no_check_result(self):
        self.both_in_batch()
        tree = self.checker()
        with self.assertRaises(TypeError):
            self.deliver(tree, owner_word=True)
        with self.assertRaises(TypeError):
            self.deliver(tree, evidence=object())

    def test_classification_follows_the_runbook_table(self):
        member = lambda live: handoff.Member("A.1", 1, "t", True, live, None)       # noqa: E731
        view = lambda *members, live=False: handoff.BatchView(10, "batch/x", members, live)       # noqa: E731
        self.assertEqual(batch_delivery.classify(view(member(False)), set()), "plain")
        self.assertEqual(batch_delivery.classify(view(member(False)), {"server"}), "plain")
        self.assertEqual(batch_delivery.classify(view(member(True)), {"server"}), "before")
        self.assertEqual(batch_delivery.classify(view(member(True), member(False)), set()), "after")
        self.assertEqual(batch_delivery.classify(view(member(False), live=True), {"server"}), "before")      # the epic's QA block


class StandStub:
    """The stand adapter behind the real check: `release` answers from `answers`, one per call (the last repeats)."""

    def __init__(self, *answers):
        self.answers, self.released = list(answers), []

    def release(self, id):
        self.released.append(id)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class PassedQa(qa_role.RoleQa):
    """The real check, its finalize and its stand included; only the live check itself answers `pass` at once."""

    def __call__(self, head, stage):
        return qa_role.Verdict(head, stage, "pass", "screens 1-3")


class FinalizeThroughTheCaller(BatchCase):
    """The stand's release after the merge, seen through `local_delivery.deliver_batch` -> `batch_delivery.deliver`:
    an unconfirmed release is retried by the next pass, one that names cleanup blockers stops with the owner."""

    def setUp(self):
        from singlepane.core import kanban_run
        from singlepane.settings import config

        super().setUp()
        self.both_in_batch()
        tree = self.checker()
        self.head = self.ref()
        self.state_dir = batch_delivery.common_dir(self.repo) / "harness"
        self.project = config.Project(name="acme", repo=self.repo, key="acme", commit_author=self.identity, utc=True,
                                      deliveries=TABLE)
        # the first member of the batch has a scenario of its own, so the check task's finalization runs; it holds no lease
        kanban_run.save(self.state_dir, {"id": "acme-1", "number": 1, "worktree": str(tree), "qa": {}})
        self.port.checkpoint = lambda number: "restore the data" if number == 1 else ""
        self.run = {"id": "acme-3", "ref": "ACME-3", "title": "Check", "phase": "RUNNING", "number": 3,
                    "worktree": str(tree), "target": "master", "executor": EXECUTOR,
                    "batch": {"branch": BRANCH, "checker": True},
                    "qa": {"sha": self.head, "stage": "after", "allocation": "a-1", "task": "t_qa",
                           "lease": {"idempotency_key": "harness:acme-3:after:k:0", "state": "allocated",
                                     "lease_id": "a-1", "head": self.head}}}
        kanban_run.save(self.state_dir, self.run)
        self.notices = []

    def pass_(self, stand):
        def qa(project, state_dir, s):
            return PassedQa(project, state_dir, s, role=local_delivery.qa_role_of(project), scenario="", qa=None, stand=stand)

        with (patch.object(local_delivery.handoff, "build", return_value=self.port),
              patch.object(local_delivery.item_gate, "enforce", return_value=None)):
            return local_delivery.deliver_batch(self.project, self.state_dir, self.run, None, self.notices.append,
                                                self.head, gate=lambda *args, **kw: "go", qa=qa)

    def test_an_unconfirmed_release_waits_settles_no_card_and_the_next_pass_finishes_without_a_second_merge(self):
        stand = StandStub("unconfirmed", "released")
        self.assertEqual(self.pass_(stand), "RUNNING")
        self.assertEqual(stand.released, ["a-1"])
        self.assertEqual((len(self.merges("master")), self.port.writes), (1, []))
        self.assertIn("waiting", self.run)
        self.assertNotIn("cleanup_blocked", self.run)
        self.assertEqual(len(self.notices), 1)
        merged = self.ref("master")
        self.assertEqual(self.pass_(stand), "MERGED")
        self.assertEqual(stand.released, ["a-1", "a-1"])
        self.assertEqual((self.ref("master"), len(self.merges("master"))), (merged, 1))
        self.assertEqual(sorted(number for number, status in self.port.writes if status == "merged"), [1, 2, 3])

    def test_named_cleanup_blockers_stop_with_the_owner_once_and_settle_no_card(self):
        stand = StandStub("blocked")
        self.assertEqual(self.pass_(stand), "STATUS_PENDING")
        self.assertEqual((len(self.merges("master")), self.port.writes), (1, []))
        self.assertIn("cleanup blockers", self.run["cleanup_blocked"])
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.pass_(stand), "STATUS_PENDING")      # a repeat pass does not announce it again
        self.assertEqual((len(self.notices), len(self.merges("master")), self.port.writes), (1, 1, []))
        self.assertEqual(stand.released, ["a-1", "a-1"])


if __name__ == "__main__":
    unittest.main()
