#!/usr/bin/env python3
"""The member merge of a delivery group (group_delivery.py): `delivery.grouping = epic` merges a card into the group
branch of its epic under the group's own lock, in the order `[grouping] order` names; `none` makes no group branch.
The guarantees: the old head is an ancestor of the member head, equals the expected head when the caller names one, and moves by
compare-and-swap; membership is read back from the ref; no status is written.

Real Git repositories in a temporary directory; the tracker's port is the fake below.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import group_delivery, handoff, kanban_run, local_delivery  # noqa: E402
from singlepane.settings import workflow  # noqa: E402
from test_kanban_run import ID, git  # noqa: E402

BRANCH = "batch/q-1"
EXECUTOR = "harness:acme-1"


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

    def ref(self, name=BRANCH):
        return git(self.repo, "rev-parse", f"refs/heads/{name}")

    def merges(self, name):
        return git(self.repo, "rev-list", "--merges", "--first-parent", name).splitlines()

    def status(self, number):
        return self.port.cards[number]["status"]


class GroupCase(BatchCase):
    def task(self, name, number, *, base=BRANCH, **kw):
        """As the batch case's task, cut from `base` (the group branch by default)."""
        return super().task(name, number, **kw) if base == BRANCH else self.task_from(base, name, number, **kw)

    def task_from(self, base, name, number, path="x.py", text="x = 2\n"):
        tree = self.repo / ".worktrees" / name
        git(self.repo, "worktree", "add", "-q", "-b", f"task/{name}", str(tree), base)
        (tree / path).write_text(text)
        git(tree, "add", path)
        git(tree, *ID, "commit", "-q", "-m", f"feat: {name}\n\nTask: {self.port.cards[number]['task_id']} #{number}")
        return tree

    def merge(self, tree, number, **kw):
        kw.setdefault("grouping", "epic")
        kw.setdefault("order", "epic")
        return group_delivery.merge_member(self.repo, self.port, number, tree, target="master",
                                           identity=self.identity, utc=True, wait=0.3, **kw)

    def subjects(self):
        return git(self.repo, "log", "--first-parent", "--merges", "--format=%s", f"master..{BRANCH}").splitlines()[::-1]

    def two(self):
        return self.task("one", 1), self.task("two", 2, path="y.py", text="y = 2\n")


class MemberOrder(GroupCase):
    def test_members_merge_in_the_epic_order(self):
        self.port.order = [2, 1, 3]
        before = self.ref()
        with self.assertRaises(group_delivery.NotReady) as early:
            self.merge(self.task("early", 1), 1)
        self.assertIn("B.2", str(early.exception))
        self.assertEqual((self.subjects(), self.ref()), ([], before))
        self.merge(self.task("two", 2, path="y.py", text="y = 2\n"), 2)
        self.merge(self.task("one", 1), 1)
        self.assertEqual(self.subjects(), ["Merge B.2 #2: Second", "Merge B.1 #1: First"])

    def test_members_merge_in_the_number_order_when_it_is_the_epic_order(self):
        self.port.order = [1, 2, 3]
        before = self.ref()
        with self.assertRaises(group_delivery.NotReady) as early:
            self.merge(self.task("early", 2, path="y.py", text="y = 2\\n"), 2, order="number")
        self.assertIn("B.1", str(early.exception))
        self.assertEqual(self.ref(), before)
        self.merge(self.task("one", 1), 1, order="number")
        self.merge(self.task("two", 2, path="y.py", text="y = 2\\n"), 2, order="number")
        self.assertEqual(self.subjects(), ["Merge B.1 #1: First", "Merge B.2 #2: Second"])

    def test_the_number_order_that_puts_a_card_before_its_blocker_is_refused(self):
        """Epic [2, 1]: 1 waits for 2. By number 1 would merge first, but a card whose blocker is not in the batch is
        not taken, and the last card (2) would wait for 1: the setting is refused before any merge."""
        self.port.order = [2, 1, 3]
        before = self.ref()
        with self.assertRaisesRegex(group_delivery.Refused, "number order puts a card before its blocker"):
            self.merge(self.task("one", 1), 1, order="number")
        self.assertEqual((self.subjects(), self.ref()), ([], before))

    def test_the_number_order_with_a_closed_blocker_is_taken(self):
        """Epic [2, 1]: 1 waits for 2, but 2 is closed, and the guards allow a closed blocker: among the open cards the
        number order is the epic's own, so nothing is refused."""
        self.port.order = [2, 1, 3]
        self.port.cards[2]["open"] = False
        self.merge(self.task("one", 1), 1, order="number")
        self.assertEqual(self.subjects(), ["Merge B.1 #1: First"])

    def test_the_checker_is_the_last_card_of_the_merge_order(self):
        self.port.order = [1, 2]
        project = SimpleNamespace(repo=self.repo, target="master", workflow=workflow.build(
            project={"grouping": {"order": "number"}}, project_name="a"))
        self.assertEqual(local_delivery.batch_of(project, 1, "a-1", self.port), {"branch": BRANCH, "checker": False})
        with self.assertRaises(kanban_run.KanbanError):       # 2 is the checker and waits for 1
            local_delivery.batch_of(project, 2, "a-2", self.port)
        self.merge(self.task("one", 1), 1, order="number")
        self.assertEqual(local_delivery.batch_of(project, 2, "a-2", self.port), {"branch": BRANCH, "checker": True})

    def test_a_card_is_taken_when_the_number_order_differs_only_by_a_closed_blocker(self):
        self.port.order = [2, 1]
        self.port.cards[2]["open"] = False
        project = SimpleNamespace(repo=self.repo, target="master", workflow=workflow.build(
            project={"grouping": {"order": "number"}}, project_name="a"))
        self.assertEqual(local_delivery.batch_of(project, 1, "a-1", self.port)["branch"], BRANCH)

    def test_the_batch_is_delivered_by_the_last_open_card_when_a_closed_blocker_is_the_last_by_number(self):
        """Epic [3, 1]: 1 waits for 3, 3 is closed. By number the order is [1, 3]: the closed 3 cannot deliver, so the
        open 1 does."""
        self.port.order = [3, 1]
        self.port.cards[3].update(status="merged", open=False, holder=None)
        project = SimpleNamespace(repo=self.repo, target="master", workflow=workflow.build(
            project={"grouping": {"order": "number"}}, project_name="a"))
        self.assertEqual(local_delivery.batch_of(project, 1, "a-1", self.port), {"branch": BRANCH, "checker": True})
        self.assertEqual(group_delivery.checker_of(self.port.batch(1), "number").number, 1)

    def test_a_card_is_not_taken_when_the_number_order_contradicts_the_blockers(self):
        self.port.order = [2, 1]
        project = SimpleNamespace(repo=self.repo, target="master", workflow=workflow.build(
            project={"grouping": {"order": "number"}}, project_name="a"))
        for number in (1, 2):
            with self.assertRaisesRegex(kanban_run.KanbanError, "number order puts a card before its blocker"):
                local_delivery.batch_of(project, number, f"a-{number}", self.port)

    def test_a_closed_earlier_member_does_not_hold_the_next(self):
        one, two = self.two()
        self.port.cards[1].update(status="merged", open=False, holder=None)
        self.merge(two, 2)
        self.assertEqual(self.subjects(), ["Merge B.2 #2: Second"])

    def test_the_last_member_is_merged_like_any_other(self):
        self.port.order = [1, 2, 3]
        for name, number, path in (("one", 1, "x.py"), ("two", 2, "y.py"), ("three", 3, "README.md")):
            self.merge(self.task(name, number, path=path, text=f"{name}\n"), number)
        self.assertEqual(len(self.subjects()), 3)


class MemberMerge(GroupCase):
    def test_a_member_is_merged_into_the_group_branch_only_and_no_status_is_written(self):
        tree = self.task("one", 1)
        head, master, old = git(tree, "rev-parse", "HEAD"), self.ref("master"), self.ref()
        merge = self.merge(tree, 1)
        self.assertEqual(self.ref(), merge)
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^1", f"{merge}^2").split(), [old, head])
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", merge), "Merge B.1 #1: First")
        self.assertEqual(self.ref("master"), master)
        self.assertEqual((self.status(1), self.port.cards[1]["holder"], self.port.writes), ("in-progress", EXECUTOR, []))
        self.assertTrue(group_delivery.in_group(self.repo, BRANCH, "master", "B.1 #1"))
        self.assertFalse(group_delivery.in_group(self.repo, BRANCH, "master", "B.2 #2"))
        self.assertEqual(git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)"), self.origin_refs)

    def test_a_missing_group_branch_is_made_from_the_target(self):
        git(self.repo, "branch", "-D", BRANCH)
        tree = self.task("one", 1, base="master")
        merge = self.merge(tree, 1)
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^1"), self.ref("master"))
        self.assertEqual(self.ref(), merge)

    def test_a_card_of_another_group_is_refused_and_nothing_moves(self):
        tree = self.task("foreign", 9)
        before = self.ref()
        with self.assertRaises(group_delivery.Foreign):
            self.merge(tree, 9, branch=BRANCH)
        self.assertEqual((self.ref(), self.port.writes), (before, []))

    def test_a_group_branch_that_is_not_the_one_named_is_a_foreign_group(self):
        tree = self.task("one", 1)
        before = self.ref()
        with self.assertRaises(group_delivery.Foreign):
            self.merge(tree, 1, branch="batch/other-2")
        self.assertEqual(self.ref(), before)

    def test_the_ref_that_is_not_the_expected_head_moves_nothing(self):
        one, two = self.two()
        stale = self.ref()
        self.merge(one, 1)
        moved = self.ref()
        with self.assertRaises(group_delivery.RefMoved):
            self.merge(two, 2, expected=stale)
        self.assertEqual((self.ref(), self.status(2)), (moved, "in-progress"))

    def test_a_wrong_expected_head_makes_no_branch_when_there_is_none(self):
        git(self.repo, "branch", "-D", BRANCH)
        tree = self.task(
            "one", 1, base="master")
        with self.assertRaises(group_delivery.RefMoved):
            self.merge(tree, 1, expected=git(tree, "rev-parse", "HEAD"))
        self.assertEqual(git(self.repo, "branch", "--list", BRANCH), "")

    def test_a_repeat_with_an_expected_head_the_merge_was_not_made_on_is_refused(self):
        one, two = self.two()
        first = self.ref()
        merge = self.merge(one, 1, expected=first)
        self.assertEqual(self.merge(one, 1, expected=first), merge)        # the head it was made on
        with self.assertRaises(group_delivery.RefMoved):
            self.merge(one, 1, expected=git(two, "rev-parse", "HEAD"))
        self.assertEqual((self.ref(), len(self.subjects())), (merge, 1))

    def test_a_repeat_with_an_earlier_ancestor_of_the_head_it_was_made_on_is_refused(self):
        one = self.task("one", 1)
        base = self.ref()
        self.merge(one, 1, expected=base)
        made_on = self.ref()
        two = self.task("two", 2, path="y.py", text="y = 2\n")      # cut from the group branch with card 1 in it
        merge = self.merge(two, 2, expected=made_on)
        with self.assertRaises(group_delivery.RefMoved):
            self.merge(two, 2, expected=base)        # an ancestor of the head the merge was made on, not that head
        self.assertEqual(self.merge(two, 2, expected=made_on), merge)
        self.assertEqual((self.ref(), len(self.subjects())), (merge, 2))

    def test_the_expected_head_that_is_the_ref_merges(self):
        tree = self.task("one", 1)
        self.assertEqual(self.merge(tree, 1, expected=self.ref()), self.ref())

    def test_the_ref_fence_holds_when_the_branch_moves_between_the_check_and_the_update(self):
        one, two = self.two()
        real = subprocess.run

        def racing(args, *a, **kw):
            if isinstance(args, list) and "commit-tree" in args and not getattr(racing, "done", False):
                racing.done = True       # a second merge lands exactly here
                git(self.repo, "update-ref", f"refs/heads/{BRANCH}", git(two, "rev-parse", "HEAD"))
            return real(args, *a, **kw)

        with mock.patch.object(group_delivery.subprocess, "run", racing):
            with self.assertRaises(group_delivery.RefMoved):
                self.merge(one, 1)
        self.assertEqual(self.ref(), git(two, "rev-parse", "HEAD"))
        self.assertEqual(self.status(1), "in-progress")

    def test_a_branch_that_went_ahead_of_the_member_must_be_merged_into_it_first(self):
        self.port.order = [2, 1, 3]
        one, two = self.two()
        self.merge(two, 2)
        before = self.ref()
        with self.assertRaises(group_delivery.Stale):
            self.merge(one, 1)
        self.assertEqual((self.ref(), self.status(1)), (before, "in-progress"))
        git(one, *ID, "merge", "-q", "-m", "Merge the group\n\nTask: B.1 #1", BRANCH)
        self.assertEqual(self.merge(one, 1), self.ref())

    def test_a_group_branch_checked_out_somewhere_does_not_change(self):
        tree = self.task("one", 1)
        git(self.repo, "worktree", "add", "-q", str(self.repo / ".worktrees" / "open"), BRANCH)
        before = self.ref()
        with self.assertRaises(group_delivery.CheckerOpen):
            self.merge(tree, 1)
        self.assertEqual(self.ref(), before)

    def test_a_dirty_member_worktree_is_not_merged(self):
        tree = self.task("one", 1)
        (tree / "x.py").write_text("dirty\n")
        with self.assertRaises(group_delivery.Refused):
            self.merge(tree, 1)

    def test_a_commit_without_the_member_s_trailer_is_not_merged(self):
        tree = self.task("one", 1, ref="B.2 #2")
        before = self.ref()
        with self.assertRaises(group_delivery.Refused):
            self.merge(tree, 1)
        self.assertEqual(self.ref(), before)

    def test_a_repeat_after_a_complete_merge_changes_nothing(self):
        tree = self.task("one", 1)
        merge = self.merge(tree, 1)
        self.assertEqual(self.merge(tree, 1), merge)
        self.assertEqual(len(self.subjects()), 1)
        self.assertEqual(self.port.writes, [])


class GroupLock(GroupCase):
    def test_the_group_s_lock_makes_the_merge_wait_and_change_nothing(self):
        tree = self.task("one", 1)
        before = self.ref()
        with local_delivery.exclusive(group_delivery.lock_path(self.repo, BRANCH), 1):
            with self.assertRaises(group_delivery.Waiting):
                self.merge(tree, 1)
        self.assertEqual((self.ref(), self.status(1)), (before, "in-progress"))

    def test_another_group_s_lock_does_not_hold_this_merge(self):
        tree = self.task("one", 1)
        with local_delivery.exclusive(group_delivery.lock_path(self.repo, "batch/other-2"), 1):
            self.merge(tree, 1)
        self.assertEqual(len(self.subjects()), 1)

    def test_the_lock_key_names_the_group(self):
        self.assertNotEqual(group_delivery.lock_path(self.repo, BRANCH), group_delivery.lock_path(self.repo, "batch/o-2"))


class NoGrouping(GroupCase):
    def test_none_makes_no_group_branch_and_merges_nothing(self):
        git(self.repo, "branch", "-D", BRANCH)
        refs = git(self.repo, "for-each-ref", "--format=%(refname)")
        self.assertIsNone(self.merge(self.repo / ".worktrees" / "none", 1, grouping="none"))
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)"), refs)

    def test_a_card_of_no_epic_has_no_group(self):
        self.port.order = [2, 3]
        self.assertIsNone(self.merge(self.task("one", 1), 1))

    def test_the_run_of_a_card_is_in_no_batch_when_grouping_is_none(self):
        git(self.repo, "branch", "-D", BRANCH)
        project = SimpleNamespace(repo=self.repo, target="master", workflow=workflow.build(
            project={"delivery": {"grouping": "none"}}, project_name="a"))
        self.assertIsNone(local_delivery.batch_of(project, 1, "a-1", self.port))
        self.assertEqual(git(self.repo, "branch", "--list", BRANCH), "")

    def test_the_run_of_a_card_is_in_the_epic_s_batch_by_default(self):
        project = SimpleNamespace(repo=self.repo, target="master", workflow=workflow.build())
        self.assertEqual(local_delivery.batch_of(project, 1, "a-1", self.port), {"branch": BRANCH, "checker": False})


class MemberConflict(GroupCase):
    def route(self, tree, number, **given):
        project = SimpleNamespace(repo=self.repo, target="master", commit_author=self.identity, utc=True,
                                  workflow=workflow.build(project=given, project_name="a"))
        state_dir = group_delivery.common_dir(self.repo) / "harness"
        run = {"id": f"a-{number}", "ref": f"A-{number}", "title": "T", "phase": "RUNNING", "number": number,
               "worktree": str(tree), "target": "master", "trailer": f"B.{number} #{number}",
               "batch": {"branch": BRANCH, "checker": False}}
        notes = []
        with mock.patch.object(local_delivery.handoff, "build", return_value=self.port), \
                mock.patch.object(kanban_run, "verify_failed", return_value="VERIFY_FIX") as routed, \
                mock.patch.object(local_delivery, "LOCK_WAIT", 0.3):
            result = local_delivery.merge_into_group(project, state_dir, run, None, notes.append,
                                                     git(tree, "rev-parse", "HEAD"))
        return result, routed, notes, run

    def test_a_conflict_goes_back_to_the_member_s_worker(self):
        self.port.order = [2, 1, 3]
        one, two = self.two()
        self.merge(two, 2)
        before = self.ref()
        result, routed, _, run = self.route(one, 1)
        self.assertIsNone(result)
        self.assertEqual(self.ref(), before)
        routed.assert_called_once()
        reason = routed.call_args.args[3]
        self.assertIn(f"git merge {BRANCH}", reason)
        self.assertIn("Task: B.1 #1", reason)
        self.assertIn(str(one), reason)

    def test_a_clean_member_is_merged_and_not_routed(self):
        one, _ = self.two()
        result, routed, _, _ = self.route(one, 1)
        self.assertEqual(result, self.ref())
        routed.assert_not_called()

    def test_an_earlier_member_that_is_not_in_yet_makes_the_run_wait(self):
        self.port.order = [2, 1, 3]
        one, _ = self.two()
        result, routed, notes, run = self.route(one, 1)
        self.assertIsNone(result)
        routed.assert_not_called()
        self.assertEqual(run["phase"], "RUNNING")
        self.assertIn("B.2", run["waiting"])

    def test_grouping_none_is_not_merged_here(self):
        one, _ = self.two()
        result, routed, _, _ = self.route(one, 1, delivery={"grouping": "none"})
        self.assertIsNone(result)
        routed.assert_not_called()
        self.assertEqual(len(self.subjects()), 0)
