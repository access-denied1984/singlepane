#!/usr/bin/env python3
"""A batch inside the local delivery strategy (`delivery = "local"`): the ordinary start and sweep deliver the eligible
members of a batch into the batch branch, the check task is last, on the batch branch itself; the live check is the step
`check` of the harness (a QA's task on an allocation), the owner's word is a Yes/No of `approvals.gate`; the run
shows WAITING while either is missing; a stop after the merge is settled from Git without a second merge.

Real Git repositories in a temporary directory; the Hermes board and the tracker's port are fakes. Everything goes
through `kanban_run.start` and `kanban_run.sweep` (what `harness kanban start` and `sweep` call).
"""
import dataclasses
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import group_delivery, local_delivery, qa_role, handoff, kanban_run  # noqa: E402
from singlepane.settings import workflow  # noqa: E402
from singlepane.settings.config import Project  # noqa: E402
from test_kanban_run import ID, git  # noqa: E402
from test_forgejo_workflow import FlowCase  # noqa: E402
from singlepane.adapters.forgejo.forgejo_local import ForgejoBatch  # noqa: E402
from test_local_delivery import FakeHandoff, FakeTracker, LocalCase  # noqa: E402
from test_qa_role import Board as QaBoard  # noqa: E402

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
        self.order = list(NAMES)         # the epic's order of its cards
        self.live_lines = False          # the cards' own live-check lines
        self.settle_fails = {}
        self.writes = []

    def claim(self, number, executor):
        super().claim(number, executor)
        self.status[number] = "in-progress"

    def batch(self, number):
        if self.branch is None or self.dropped:
            return None
        return handoff.BatchView(7, self.branch, tuple(
            handoff.Member(NAMES[n][0], n, NAMES[n][1], self.cards[n]["open"], self.live_lines,
                           self.cards[n]["holder"]) for n in self.order), False)

    @property
    def dropped(self):
        """1 once every member is closed: the epic is closed by its subtasks and the batch is gone."""
        return int(all(not card["open"] for card in self.cards.values()))

    def finish(self, number, executor):
        super().finish(number, executor)
        self.settle(number, "merged", executor)

    def settle(self, number, status, executor, hold=False):
        if self.settle_fails.get(number):
            self.settle_fails[number] -= 1
            raise handoff.SettlePending(f"#{number}: the status write failed")
        if self.status[number] != status:
            self.writes.append((number, status))
        closed = status == "merged"
        self.status[number] = status
        self.cards[number].update(holder=executor if hold else None, open=not closed, settled=closed)


class Step:
    """The step `qa` as the strategy calls it: `(head, stage) -> Verdict | None`."""

    def __init__(self):
        self.calls, self.answers, self.raises = [], {}, []

    def __call__(self, head, stage):
        self.calls.append((head, stage))
        if self.raises:
            raise self.raises.pop(0)
        return self.answers.get((head, stage))

    def says(self, head, stage, outcome="pass", evidence="screens"):
        self.answers[(head, stage)] = qa_role.Verdict(head, stage, outcome, evidence)


class BatchCase(LocalCase):
    def setUp(self):
        super().setUp()
        self.port = BatchHandoff()
        self.tracker = FakeTracker(self.port)
        git(self.repo, "branch", BRANCH, "master")
        self.asked, self.answer, self.check_runs = [], "wait", []
        self.step = Step()

    def ref(self, name=BRANCH):
        return git(self.repo, "rev-parse", f"refs/heads/{name}")

    def gate(self, project, action, subject, *, title, question, link=None):
        """`approvals.gate`: what the owner answered to this question (`go`, `wait` or `stop`)."""
        self.asked.append((action, subject))
        return self.answer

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
                                self.sent.append, open_pr=self.no_pr, gate=self.gate, qa=self.check_for)

    def check_for(self, project, state_dir, s):
        """The factory the sweep uses for the step `qa`: one fake the test steers."""
        self.check_runs.append(s["id"])
        return self.step

    def members_in(self):
        self.work(7)
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH"})
        self.work(8, "y.py", "y = 2\n")
        self.assertEqual(self.sweep(), {"acme-8": "IN_BATCH"})

    def checker(self):
        """The check task's run, its worker done and its reviewer's go on the group head: the check file stands in the
        worktree (the project check)."""
        s = self.start(9)
        (Path(s["worktree"]) / "ok.flag").write_text("")
        self.worker_done(s, self.review(s["tasks"][-1], "go", self.ref()))
        return s

    def answer_of(self, task, runs):
        tasks = json.loads(self.board.read_text())
        tasks[task] = {**tasks.get(task, {"task": {"id": task, "title": task}, "events": []}),
                       "runs": runs}
        tasks[task]["task"]["status"] = "done"
        self.board.write_text(json.dumps(tasks))

    def review(self, task, verdict, head, started=10):
        return {"id": started, "profile": "r", "outcome": "completed", "started_at": started, "ended_at": started + 1,
                "metadata": {"verdict": verdict, "head": head}}

    def worker_done(self, s, *reviews):
        self.answer_of(s["tasks"][-1], [{"profile": "w", "outcome": "review_requested", "summary": "Done",
                                         "metadata": {"pr_text": "## What changed\n- X.\n\n## Checks\n- Tests passed."}},
                                        *reviews])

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
        self.assertEqual((self.port.status[7], self.port.cards[7]["holder"]), ("in-progress", "harness:acme-7"))   # held until the batch is delivered
        self.assertEqual(self.run_of(7)["merged"], merge)
        self.assertEqual(self.port.finished, [])          # the single-card finish is not the batch's

    def test_a_sweep_again_changes_nothing(self):
        self.work(7)
        self.sweep()
        merge = self.ref()
        self.assertEqual(self.sweep(), {})
        self.assertEqual((self.ref(), self.port.writes), (merge, []))

    def test_a_batch_that_went_ahead_goes_back_to_the_worker_as_a_merge_into_its_branch(self):
        self.work(7)
        s8 = self.work(8, "y.py", "y = 2\n")
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH", "acme-8": "VERIFY_FIX"})   # 8 was cut before 7 landed
        self.assertIn(BRANCH, json.loads(self.log.read_text().splitlines()[-1])[self.last_body_index()])
        tree = Path(s8["worktree"])
        git(tree, *ID, "merge", "-q", "-m", f"Merge the batch\n\nTask: {self.port.cards[8]['reference']}", BRANCH)
        self.board_set(self.run_of(8)["tasks"][-1], "done")
        self.assertEqual(self.sweep(), {"acme-8": "IN_BATCH"})
        self.assertEqual(self.port.status[8], "in-progress")

    def test_a_member_writes_merging_before_the_merge_into_the_batch_and_ends_with_its_attempt_done(self):
        s = self.work(7)
        head = git(s["worktree"], "rev-parse", "HEAD")
        seen = []
        real = group_delivery.merge_member

        def spy(*args, **kw):
            seen.append(self.run_of(7)["step"]["name"])
            return real(*args, **kw)
        with mock.patch.object(group_delivery, "merge_member", spy):
            self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH"})
        self.assertEqual(seen, ["merging"])
        run = self.run_of(7)
        self.assertEqual(run["step"]["name"], "run_end")
        [attempt] = run["attempts"]
        self.assertEqual((attempt["state"], attempt["pr_head"], bool(attempt["ended_at"])), ("done", head, True))

    def last_body_index(self):
        return json.loads(self.log.read_text().splitlines()[-1]).index("--body") + 1

    def test_a_card_of_no_batch_with_a_live_step_is_started_like_any_other(self):
        self.port.branch = None
        self.port.cards[7].update(live=True)
        self.assertEqual(self.start(7)["phase"], "RUNNING")

    def test_a_batch_whose_branch_does_not_exist_is_made_from_the_target_when_its_first_card_is_taken(self):
        git(self.repo, "branch", "-D", BRANCH)
        self.assertEqual(self.start(7)["phase"], "RUNNING")
        self.assertEqual(self.ref(), self.ref("master"))


class GroupMembers(BatchCase):
    """The member merge of `delivery.grouping = epic` through the real start and sweep: the order `[grouping] order`
    names, the group's own lock, the worker route of a conflict."""

    def subjects(self):
        return git(self.repo, "log", "--first-parent", "--merges", "--format=%s", f"master..{BRANCH}").splitlines()[::-1]

    def settings(self, **given):
        self.project = dataclasses.replace(self.project, workflow=workflow.build(project=given, project_name="p"))

    def test_the_epic_order_holds_a_member_until_the_earlier_one_is_in_the_group(self):
        self.port.order = [8, 7, 9]
        s7 = self.work(7)
        before = self.ref()
        self.sweep()
        self.assertEqual(self.run_of(7)["phase"], "RUNNING")
        self.assertIn("B.2", self.run_of(7)["waiting"])
        self.assertEqual((self.ref(), self.subjects()), (before, []))
        self.work(8, "y.py", "y = 2\n")
        self.assertEqual(self.sweep(), {"acme-8": "IN_BATCH"})
        git(s7["worktree"], *ID, "merge", "-q", "-m", f"Merge the group\n\nTask: {self.port.cards[7]['reference']}", BRANCH)
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH"})
        self.assertEqual(self.subjects(), ["Merge B.2 #8: Second", "Merge B.1 #7: First"])

    def test_the_number_order_against_the_blockers_is_refused_and_merges_nothing(self):
        self.settings(grouping={"order": "number"})
        self.port.order = [8, 7, 9]           # 7 waits for 8: by number 7 would go first and 8 would wait for it
        with self.assertRaisesRegex(kanban_run.KanbanError, "number order puts a card before its blocker"):
            self.work(7)                      # the card is not taken
        self.assertEqual(self.subjects(), [])

    def test_the_number_order_holds_a_member_until_the_lower_number_is_in_the_group(self):
        self.settings(grouping={"order": "number"})
        self.port.order = [7, 8, 9]
        self.work(8, "y.py", "y = 2\\n")
        self.sweep()
        self.assertEqual(self.run_of(8)["phase"], "RUNNING")
        self.assertIn("B.1", self.run_of(8)["waiting"])
        self.assertEqual(self.subjects(), [])

    def test_a_member_merges_under_the_group_s_lock_that_other_merges_wait_for(self):
        self.work(7)
        with local_delivery.exclusive(group_delivery.lock_path(self.repo, BRANCH), 1), \
                mock.patch.object(local_delivery, "LOCK_WAIT", 0.2):
            self.sweep()
        self.assertEqual((self.run_of(7)["phase"], self.subjects()), ("RUNNING", []))
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH"})
        self.assertTrue(group_delivery.lock_path(self.repo, BRANCH).exists())

    def test_grouping_none_delivers_a_card_alone_with_no_group_branch(self):
        self.settings(delivery={"grouping": "none"})
        git(self.repo, "branch", "-D", BRANCH)
        s = self.start(7)
        self.assertFalse(s.get("batch"))
        self.assertEqual(git(self.repo, "branch", "--list", BRANCH), "")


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

    def test_the_final_check_writes_verify_and_the_batch_ends_with_the_attempt_of_the_check_task_done(self):
        self.members_in()
        s = self.checker()
        head = self.ref()
        seen = []
        real = kanban_run.shell

        def spy(command, cwd, timeout=1800):
            seen.append(self.run_of(9)["step"]["name"])
            return real(command, cwd, timeout)
        with mock.patch.object(kanban_run, "shell", spy):
            self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(seen, ["verify"])
        run = self.run_of(9)
        self.assertEqual(run["step"]["name"], "run_end")
        [attempt] = [a for a in run["attempts"] if a["role"] == "worker"]
        self.assertEqual((attempt["state"], attempt["pr_head"]), ("done", head))

    def test_a_failing_final_check_settles_the_attempt_and_asks_the_worker_again(self):
        self.members_in()
        s = self.checker()
        (Path(s["worktree"]) / "ok.flag").unlink()
        self.assertEqual(self.sweep(), {"acme-9": "VERIFY_FIX"})
        first, second = [a for a in self.run_of(9)["attempts"] if a["role"] == "worker"]
        self.assertEqual((first["state"], second["state"]), ("changes", "running"))

    def merge_steps(self):
        """The step the run has at the moment the batch is merged into the target."""
        seen = []
        real = local_delivery.merge_locked

        def spy(*args, **kw):
            seen.append(self.run_of(9)["step"]["name"])
            return real(*args, **kw)
        return seen, mock.patch.object(local_delivery, "merge_locked", spy)

    def test_a_project_with_no_check_still_writes_merging_just_before_the_merge(self):
        self.project = dataclasses.replace(self.project, verify=None)
        self.members_in()
        self.checker()
        seen, spy = self.merge_steps()
        with spy:
            self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(seen, ["merging"])
        self.assertEqual(self.run_of(9)["step"]["name"], "run_end")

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
        self.assertEqual((self.ref("master"), self.statuses()), (master, ["in-progress", "in-progress", "in-progress"]))

class Live(BatchCase):
    """A batch with live steps: the live check is the step `qa`, asked of a QA for the batch head: before the
    merge when a delivery path of the project's table changed, after the owner's Yes otherwise."""

    def setUp(self):
        super().setUp()
        self.port.live_lines = True
        self.project = dataclasses.replace(self.project, deliveries={"server": ("server/",)})

    def touch_server(self):
        """A delivery path changed in the batch: the live check belongs before the merge."""
        (self.repo / "server").mkdir(exist_ok=True)
        (self.repo / "server" / "app.py").write_text("app = 1\n")
        git(self.repo, "add", "server/app.py")
        git(self.repo, *ID, "commit", "-q", "-m", "server")
        git(self.repo, "branch", "-f", BRANCH, "master")

    def server_batch(self):
        self.touch_server()
        self.work(7, "server/app.py", "app = 2\n")
        self.sweep()
        self.work(8, "y.py", "y = 2\n")
        self.sweep()
        return self.checker()

    def merges(self):
        return git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines()

    def test_a_live_check_before_the_merge_is_asked_and_shows_waiting_and_merges_nothing(self):
        self.server_batch()
        head, master = self.ref(), self.ref("master")
        self.assertEqual(self.sweep(), {})
        s = self.run_of(9)
        self.assertEqual(s["phase"], "RUNNING")
        self.assertIn("проверк", s["waiting"])
        self.assertEqual(self.step.calls, [(head, "before")])
        self.assertEqual((self.ref("master"), self.statuses()), (master, ["in-progress", "in-progress", "in-progress"]))
        told = len(self.sent)
        self.assertEqual(self.sweep(), {})                   # the owner hears it once
        self.assertEqual(len(self.sent), told)
        self.assertEqual((self.port.dropped, self.asked), (0, []))

    def test_a_passed_check_of_the_head_merges_the_batch_and_every_card_is_merged(self):
        self.server_batch()
        self.step.says(self.ref(), "before")
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(self.statuses(), ["merged"] * 3)
        self.assertEqual((len(self.merges()), self.port.dropped), (1, 1))

    def test_the_real_qa_then_the_merge_writes_agent_qa_then_merging_then_run_end_with_the_check_cached(self):
        board = QaBoard()
        self.check_for = lambda project, state_dir, s: qa_role.RoleQa(
            project, state_dir, s, role=local_delivery.qa_role_of(project), scenario="## Scenario\n1. Go.", kanban=board.kanban, board_task=board.board_task,
            save=lambda r: kanban_run.write(state_dir, r), qa=lambda taken: "qa-profile")
        self.server_batch()
        head = self.ref()
        self.assertEqual(self.sweep(), {})
        run = self.run_of(9)
        self.assertEqual((run["step"]["name"], run["attempts"][-1]["role"], run["attempts"][-1]["state"],
                          run["verified"]), ("agent:qa", "qa", "running", head))
        board.finish("t_1", verdict="pass", sha=head, evidence="seen")
        seen, tests = [], []
        real, shell = local_delivery.merge_locked, kanban_run.shell

        def spy(*args, **kw):
            seen.append(self.run_of(9)["step"]["name"])
            return real(*args, **kw)
        with mock.patch.object(local_delivery, "merge_locked", spy), \
                mock.patch.object(kanban_run, "shell", lambda *a, **k: tests.append(a) or shell(*a, **k)):
            self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual((seen, tests), (["merging"], []))                   # the check of this head is not run again
        run = self.run_of(9)
        qa = [a for a in run["attempts"] if a["role"] == "qa"][-1]
        self.assertEqual((qa["state"], qa["outcome"], bool(qa["ended_at"]), run["step"]["name"]),
                         ("done", "pass", True, "run_end"))

    def test_a_failed_check_goes_back_to_the_worker_with_the_evidence_and_merges_nothing(self):
        self.server_batch()
        self.step.says(self.ref(), "before", "fail", "the door stays shut")
        self.assertEqual(self.sweep(), {"acme-9": "VERIFY_FIX"})
        self.assertEqual(self.merges(), [])
        followup = self.created()[-1]
        self.assertIn("the door stays shut", self.body_of(followup))

    def test_a_check_that_was_made_for_another_head_is_not_taken(self):
        self.server_batch()
        self.step.answers[(self.ref(), "before")] = qa_role.Verdict("0" * 40, "before", "pass", "old")
        self.sweep()
        self.assertEqual((self.merges(), self.statuses()), ([], ["in-progress", "in-progress", "in-progress"]))

    def test_a_lease_that_ran_out_waits_for_a_new_step_and_merges_nothing(self):
        self.server_batch()
        head = self.ref()

        self.step.raises.append(qa_role.LeaseLost("allocation a-1 expired"))
        self.assertEqual(self.sweep(), {})
        self.assertEqual(self.merges(), [])
        self.assertIn("аренд", self.run_of(9)["waiting"])
        self.step.says(head, "before")
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})

    def test_a_change_of_master_in_a_delivery_path_after_the_check_goes_back_to_the_worker_not_into_a_wait(self):
        self.server_batch()
        head, master = self.ref(), self.ref("master")
        self.step.says(head, "before")
        (self.repo / "server" / "other.py").write_text("other = 1\n")
        git(self.repo, "add", "server/other.py")
        git(self.repo, *ID, "commit", "-q", "-m", "other work")
        master = self.ref("master")
        self.assertEqual(self.sweep(), {"acme-9": "VERIFY_FIX"})        # a sweep that only repeats would be a wait for ever
        self.assertEqual((self.ref("master"), self.merges()), (master, []))
        followup = self.created()[-1]
        self.assertIn("server/other.py", self.body_of(followup))
        self.assertIn("git merge master", self.body_of(followup))

    def test_an_allocation_that_is_not_closed_is_deleted_again_by_the_next_sweep_and_the_batch_goes_on(self):
        self.server_batch()
        head = self.ref()
        self.step.raises.append(qa_role.AllocationOpen("allocation a-1 is not closed: DELETE was refused (500)"))
        self.assertEqual(self.sweep(), {})
        s = self.run_of(9)
        self.assertEqual(s["phase"], "RUNNING")                          # not WAITING_OWNER: the sweep takes it again
        self.assertIn("a-1", s["waiting"])
        self.assertEqual(self.merges(), [])
        self.step.says(head, "before")
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(self.step.calls, [(head, "before")] * 2)        # the same step asked again, nothing else changed

    def test_a_step_that_cannot_answer_for_another_reason_still_stops_with_the_owner(self):
        self.server_batch()
        self.step.raises.append(qa_role.QaError("no qa profile"))
        self.sweep()
        self.assertEqual(self.run_of(9)["phase"], "WAITING_OWNER")

    def test_a_batch_outside_the_delivery_paths_waits_for_the_gate_then_merges_and_awaits_the_check(self):
        self.members_in()
        self.checker()
        head, master = self.ref(), self.ref("master")
        self.assertEqual(self.sweep(), {})
        s = self.run_of(9)
        self.assertEqual((s["phase"], self.ref("master"), self.port.status[9]), ("RUNNING", master, "in-progress"))
        self.assertIn("слов", s["waiting"])
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.asked[0][0], "merge")
        self.assertIn(head[:9], self.asked[0][1])            # the question is about this head
        self.assertEqual(self.step.calls, [])
        self.answer = "go"
        self.assertEqual(self.sweep(), {"acme-9": "STATUS_PENDING"})      # merged; the check of the head is awaited
        self.assertEqual(self.statuses(), ["in-progress", "in-progress", "in-progress"])
        self.assertEqual(self.step.calls, [(head, "after")])
        self.assertEqual(self.port.dropped, 0)
        self.assertNotIn("merged", [status for _, status in self.port.writes])
        merges = self.merges()
        self.step.says(head, "after")
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(self.statuses(), ["merged"] * 3)
        self.assertEqual((self.merges(), self.port.dropped), (merges, 1))

    def head_checkpoint(self):
        """The group head has a `## QA checkpoint` of its own: it runs no checkpoint step, its scenario is in the final QA."""
        self.port.checkpoint = lambda number: "restore the data" if number == 9 else ""

    def test_the_head_checkpoint_before_the_merge_closes_the_group_only_on_a_pass(self):
        self.head_checkpoint()
        self.server_batch()
        head, master = self.ref(), self.ref("master")
        self.assertEqual(self.sweep(), {})                                   # the final QA has not answered
        self.assertEqual((self.run_of(9)["phase"], self.ref("master"), self.merges(), self.port.dropped),
                         ("RUNNING", master, [], 0))
        self.assertEqual(self.statuses(), ["in-progress"] * 3)
        self.assertNotIn("checkpoint_proof", self.run_of(9))
        self.step.says(head, "before", "fail", "the data is not restored")
        self.assertEqual(self.sweep(), {"acme-9": "VERIFY_FIX"})             # a failed one closes nothing
        self.assertEqual((self.ref("master"), self.merges(), self.port.dropped), (master, [], 0))
        self.assertEqual(self.statuses(), ["in-progress"] * 3)
        self.assertIn("the data is not restored", self.body_of(self.created()[-1]))
        self.assertEqual(self.step.calls, [(head, "before")] * 2)            # only the final QA stage is asked

    def test_the_head_checkpoint_passed_before_the_merge_closes_the_group(self):
        self.head_checkpoint()
        self.server_batch()
        self.step.says(self.ref(), "before")
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual((self.statuses(), len(self.merges()), self.port.dropped), (["merged"] * 3, 1, 1))

    def merged_head_awaiting_qa(self):
        self.head_checkpoint()
        self.members_in()
        self.checker()
        head = self.ref()
        self.answer = "go"
        self.assertEqual(self.sweep(), {"acme-9": "STATUS_PENDING"})         # merged, the final QA is awaited
        self.assertEqual((self.statuses(), self.port.dropped), (["in-progress"] * 3, 0))
        return head

    def test_the_head_checkpoint_unfinished_after_the_merge_closes_nothing(self):
        self.merged_head_awaiting_qa()
        self.assertEqual(self.sweep(), {})
        self.assertEqual((self.run_of(9)["phase"], self.statuses(), self.port.dropped),
                         ("STATUS_PENDING", ["in-progress"] * 3, 0))

    def test_the_head_checkpoint_failed_after_the_merge_closes_nothing(self):
        head = self.merged_head_awaiting_qa()
        self.step.says(head, "after", "fail", "the data is not restored")
        self.assertNotEqual(self.sweep().get("acme-9"), "MERGED")
        self.assertEqual((self.statuses(), self.port.dropped), (["in-progress"] * 3, 0))
        self.assertNotEqual(self.run_of(9)["phase"], "MERGED")

    def test_the_head_checkpoint_passed_after_the_merge_closes_the_group(self):
        head = self.merged_head_awaiting_qa()
        merges = self.merges()
        self.step.says(head, "after")
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual((self.statuses(), self.merges(), self.port.dropped), (["merged"] * 3, merges, 1))

    def test_no_from_the_gate_ends_the_run_without_a_merge(self):
        self.members_in()
        self.checker()
        self.answer = "stop"
        self.sweep()
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.run_of(9)["phase"], "DECLINED")

    def test_a_status_that_fails_midway_after_the_checkers_merge_is_finished_without_a_second_merge_or_check(self):
        self.port.live_lines = False
        self.members_in()
        self.checker()
        self.port.settle_fails[8] = 1
        self.assertEqual(self.sweep(), {"acme-9": "STATUS_PENDING"})
        merges = git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines()
        self.assertEqual(len(merges), 1)
        self.assertEqual(self.statuses(), ["merged", "in-progress", "in-progress"])
        self.assertEqual(self.port.dropped, 0)
        (Path(self.run_of(9)["worktree"]) / "ok.flag").unlink()          # a second check would fail
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines(), merges)
        self.assertEqual(self.statuses(), ["merged"] * 3)
        self.assertEqual(self.port.dropped, 1)

class AdapterBatch(BatchHandoff):
    """The batch port whose live flags, scenarios and checkpoints are the Forgejo adapter's (`ForgejoBatch`) over the
    cards of a fake Forgejo server; claims, statuses and the open flags stay the fake's."""

    def __init__(self, real):
        super().__init__()
        self.real = real

    def batch(self, number):
        view = super().batch(number)
        if view is None:
            return None
        real = self.real.batch(number)
        live = {member.number: member.live for member in real.members}
        return dataclasses.replace(view, live=real.live, members=tuple(
            dataclasses.replace(member, live=live[member.number]) for member in view.members))

    def scenario(self, number):
        return self.real.scenario(number)

    def checkpoint(self, number):
        return self.real.checkpoint(number)


class HeadCheckpoint(BatchCase):
    """The group head's own `## QA checkpoint` is the only live scenario of the group: the live flag and the scenario of
    the final QA come from the real adapter, not from a flag set for every card. The final QA is the board's own
    (`qa_role.RoleQa`, recorded), so what it is handed is what the group head's QA would walk."""

    SCENARIO = "Restore the data and open the page."

    touch_server, server_batch = Live.touch_server, Live.server_batch

    def setUp(self):
        super().setUp()
        self.project = dataclasses.replace(self.project, deliveries={"server": ("server/",)})
        environment = dict(os.environ)
        cards = FlowCase("setUp")                    # the fake Forgejo server and the workflow over it
        cards.setUp()
        self.addCleanup(cards.doCleanups)
        os.environ.update(environment)               # its setUp cleared the environment (config repository, PATH)
        self.scenarios = []
        scenarios = self.scenarios
        step = self.step

        class Recorded:
            def __init__(self, project, state_dir, run, *, scenario, **_):
                self.scenario = scenario

            def __call__(self, head, stage):
                scenarios.append(self.scenario)
                return step(head, stage)

        patch = mock.patch.object(qa_role, "RoleQa", Recorded)
        patch.start()
        self.addCleanup(patch.stop)
        for number in range(1, 6):                   # the epic is 6, its cards 7, 8 and 9
            cards.add(f"F-{number}", "idea")
        epic = cards.add("Q-1", "idea")
        self.assertEqual(epic, 6)
        for task_id in ("B-1", "B-2"):
            cards.add(task_id, "ready", parent=epic)
        cards.add("B-3", "ready", parent=epic,
                  extra=f"\n## QA\n{self.SCENARIO}\n\n## QA checkpoint\npre-retirement\n")
        self.port = AdapterBatch(ForgejoBatch(cards.flow()))
        self.port.branch = BRANCH
        self.tracker = FakeTracker(self.port)

    def sweep(self):
        return kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                self.sent.append, open_pr=self.no_pr, gate=self.gate, qa=None)

    def test_only_the_head_is_live_and_the_final_qa_is_handed_its_scenario(self):
        view = self.port.batch(9)
        self.assertEqual([(member.number, member.live) for member in view.members], [(7, False), (8, False), (9, True)])
        self.assertEqual(self.port.scenario(9), f"### B-3\n{self.SCENARIO}")
        self.server_batch()
        self.sweep()
        self.assertEqual(self.scenarios, [f"### B-3\n{self.SCENARIO}"])

    def test_before_the_merge_it_closes_the_group_only_on_a_pass(self):
        self.server_batch()
        head, master = self.ref(), self.ref("master")
        self.assertEqual(self.sweep(), {})                                   # the final QA has not answered
        self.assertEqual((self.run_of(9)["phase"], self.ref("master"), self.merges(), self.port.dropped),
                         ("RUNNING", master, [], 0))
        self.step.says(head, "before", "fail", "the data is not restored")
        self.assertEqual(self.sweep(), {"acme-9": "VERIFY_FIX"})
        self.assertEqual((self.ref("master"), self.merges(), self.port.dropped), (master, [], 0))
        self.assertEqual(self.statuses(), ["in-progress"] * 3)
        self.assertEqual(set(self.scenarios), {f"### B-3\n{self.SCENARIO}"})

    def test_before_the_merge_a_pass_closes_the_group(self):
        self.server_batch()
        self.step.says(self.ref(), "before")
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual((self.statuses(), len(self.merges()), self.port.dropped), (["merged"] * 3, 1, 1))

    def awaiting_after(self):
        self.members_in()
        self.checker()
        head = self.ref()
        self.answer = "go"
        self.assertEqual(self.sweep(), {"acme-9": "STATUS_PENDING"})         # merged, the final QA is awaited
        self.assertEqual((self.statuses(), self.port.dropped), (["in-progress"] * 3, 0))
        return head

    def test_after_the_merge_nothing_closes_without_an_answer_or_on_a_failure(self):
        head = self.awaiting_after()
        self.assertEqual(self.sweep(), {})
        self.assertEqual((self.run_of(9)["phase"], self.statuses(), self.port.dropped),
                         ("STATUS_PENDING", ["in-progress"] * 3, 0))
        self.step.says(head, "after", "fail", "the data is not restored")
        self.assertNotEqual(self.sweep().get("acme-9"), "MERGED")
        self.assertEqual((self.statuses(), self.port.dropped), (["in-progress"] * 3, 0))
        self.assertEqual(set(self.scenarios), {f"### B-3\n{self.SCENARIO}"})

    def test_after_the_merge_a_pass_closes_the_group(self):
        head = self.awaiting_after()
        self.step.says(head, "after")
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual((self.statuses(), self.port.dropped), (["merged"] * 3, 1))



class ProofStep(Step):
    """The step `qa` of a checkpoint: it stores the Allocation and the QA task in the run as the real step does, and
    keeps what was released."""

    def __init__(self, run):
        super().__init__()
        self.run, self.released, self.release_raises = run, [], []

    def __call__(self, head, stage):
        self.run["qa"] = {"sha": head, "stage": stage, "allocation": "a-1", "task": "t_qa"}
        return super().__call__(head, stage)

    def finalize(self, record):
        self.released.append(dict(record))
        if self.release_raises:
            raise self.release_raises.pop(0)


class Checkpoints(BatchCase):
    """A group whose card 7 has a `## QA checkpoint`: the scenario runs on the group branch once the card is in, its
    proof is stored with the run, a card that retires over it waits for the proof, and the checkpoint's resources are
    released after the group is merged."""

    def setUp(self):
        super().setUp()
        self.project = dataclasses.replace(self.project, stand={"adapter": "allocation_server", "url": "https://allocation.test"})
        self.port.checkpoint = lambda number: "restore the data" if number == 7 else ""
        self.port.checkpoint_dependencies = lambda number: (7,) if number == 8 else ()
        self.port.checkpoint_blockers = lambda number, head=None: (
            () if number != 8 or self.run_of(7).get("checkpoint_proof") else (7,))
        self.steps, self.member_released = {}, []
        patcher = mock.patch.object(qa_role.RoleQa, "finalize", autospec=True,
                                    side_effect=lambda client, record: self.member_released.append(dict(record)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def check_for(self, project, state_dir, s):
        self.check_runs.append(s["id"])
        return self.steps.setdefault(s["id"], ProofStep(s))

    def step_of_run(self, number):
        return self.steps[f"acme-{number}"]

    def proved_member(self):
        """Card 7 is done, merged into the group, and its checkpoint passed on the group head."""
        self.work(7)
        self.assertEqual(self.sweep(), {})
        head = self.ref()
        self.step_of_run(7).says(head, "pre-retirement")
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH"})
        return head

    def retiring_member(self, head):
        s = self.start(8)
        tree = Path(s["worktree"])
        (tree / "y.py").write_text("y = 2\n")
        git(tree, "add", "y.py")
        git(tree, *ID, "commit", "-q", "-m", f"feat: card 8\n\nTask: {self.port.cards[8]['reference']}")
        tip = git(tree, "rev-parse", "HEAD")
        retirement = {"base": head, "head": tip, "replacementUnchanged": True}
        self.answer_of(s["tasks"][-1], [{"profile": "w", "outcome": "review_requested", "summary": "Done",
                                         "metadata": {"pr_text": "## What changed\n- X.\n\n## Checks\n- Tests passed."}},
                                        {**self.review(s["tasks"][-1], "go", tip),
                                         "metadata": {"verdict": "go", "head": tip, "retirement": retirement}}])
        return s

    def checker_done(self):
        s = self.start(9)
        (Path(s["worktree"]) / "ok.flag").write_text("")
        self.worker_done(s, self.review(s["tasks"][-1], "go", self.ref()))
        return s

    def test_a_member_with_a_checkpoint_waits_for_its_proof_and_the_dependent_cannot_start(self):
        self.work(7)
        self.assertEqual(self.sweep(), {})
        head = self.ref()
        self.assertEqual(git(self.repo, "rev-parse", f"{head}^2"), git(self.run_of(7)["worktree"], "rev-parse", "HEAD"))
        self.assertEqual((self.run_of(7)["phase"], "checkpoint_proof" in self.run_of(7)), ("RUNNING", False))
        self.assertEqual(self.step_of_run(7).calls, [(head, "pre-retirement")])
        with self.assertRaisesRegex(kanban_run.KanbanError, "no verified QA checkpoint for #7"):
            self.start(8)
        self.step_of_run(7).says(head, "pre-retirement", outcome="fail")
        self.assertEqual(self.sweep(), {})
        self.assertNotIn("checkpoint_proof", self.run_of(7))
        self.step_of_run(7).says(head, "pre-retirement")
        self.assertEqual(self.sweep(), {"acme-7": "IN_BATCH"})
        proof = self.run_of(7)["checkpoint_proof"]
        self.assertEqual((proof["sha"], proof["branch"], proof["allocationId"], proof["evidenceRef"], proof["verdict"]),
                         (head, BRANCH, "a-1", "t_qa", "pass"))

    def test_the_dependent_is_cut_from_the_proved_head_and_merges_only_over_it(self):
        head = self.proved_member()
        s8 = self.retiring_member(head)
        self.assertEqual(s8["retirement_base"], head)
        self.assertEqual(self.sweep(), {"acme-8": "IN_BATCH"})
        self.assertEqual(git(self.repo, "rev-parse", f"{self.ref()}^1"), head)

    def test_a_dependent_without_the_review_of_the_replacement_goes_back_and_merges_nothing(self):
        head = self.proved_member()
        s8 = self.retiring_member(head)
        tip = git(s8["worktree"], "rev-parse", "HEAD")
        self.answer_of(s8["tasks"][-1], [{"profile": "r", "outcome": "completed",
                                          "metadata": {"verdict": "go", "head": tip}}])
        self.assertEqual(self.sweep(), {"acme-8": "VERIFY_FIX"})
        self.assertEqual(self.ref(), head)

    def test_a_retirement_head_not_reviewed_over_the_proved_base_is_refused_and_one_whose_proof_is_gone_waits(self):
        head = self.proved_member()
        s8 = self.retiring_member(head)
        tip = git(s8["worktree"], "rev-parse", "HEAD")
        run = {**self.run_of(8), "retirement_reviewed_head": None}
        with self.assertRaisesRegex(group_delivery.Refused, "not reviewed over the proved base"):
            local_delivery.retirement_proved(self.project, self.port, run, tip)
        run["retirement_reviewed_head"] = tip
        local_delivery.retirement_proved(self.project, self.port, run, tip)
        run7 = self.run_of(7)
        run7.pop("checkpoint_proof")
        kanban_run.save(self.state_dir, run7)
        with self.assertRaisesRegex(kanban_run.KanbanError, "no verified QA checkpoint for #7"):
            local_delivery.retirement_proved(self.project, self.port, run, tip)

    def test_the_checkpoint_resources_are_released_after_the_group_merge_and_the_statuses_follow(self):
        head = self.proved_member()
        self.retiring_member(head)
        self.assertEqual(self.sweep(), {"acme-8": "IN_BATCH"})
        self.checker_done()
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual([self.run_of(n)["phase"] for n in (7, 8, 9)], ["MERGED"] * 3)
        self.assertEqual(self.statuses(), ["merged"] * 3)
        self.assertEqual([record["task"] for record in self.member_released], ["t_qa"])
        self.assertEqual(len(git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines()), 1)

    def test_a_group_without_a_dependent_still_runs_the_checkpoint_and_releases_it(self):
        self.port.checkpoint_dependencies = lambda number: ()
        head = self.proved_member()
        self.work(8, "y.py", "y = 2\n")
        self.assertEqual(self.sweep(), {"acme-8": "IN_BATCH"})
        self.assertEqual(self.step_of_run(7).calls[0], (head, "pre-retirement"))
        self.checker_done()
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(self.statuses(), ["merged"] * 3)
        self.assertEqual(len(self.member_released), 1)

    def test_the_group_head_waits_for_an_unfinished_or_failed_checkpoint_without_a_dependent(self):
        self.port.checkpoint_dependencies = lambda number: ()
        self.port.checkpoint_blockers = lambda number, head=None: ()
        self.work(7)
        self.sweep()
        self.work(8, "y.py", "y = 2\n")
        self.sweep()
        with self.assertRaisesRegex(kanban_run.KanbanError, "not taken before every other card is in the batch"):
            self.start(9)
        self.step_of_run(7).says(self.ref(), "pre-retirement", outcome="fail")
        self.sweep()
        self.assertNotIn("checkpoint_proof", self.run_of(7))
        with self.assertRaisesRegex(kanban_run.KanbanError, "not taken before every other card is in the batch"):
            self.start(9)
        self.step_of_run(7).says(self.ref(), "pre-retirement")
        self.sweep()
        self.start(9)

    def test_the_group_head_that_is_running_does_not_deliver_before_the_checkpoint_passes(self):
        self.port.checkpoint_dependencies = lambda number: ()
        self.work(7)
        self.sweep()
        view = self.port.batch(9)
        waiting = local_delivery.unproved_members(self.project, self.state_dir, self.port, view, "epic")
        self.assertEqual([m.number for m in waiting], [7])
        self.assertIn("B.1", local_delivery.group_problems(self.project, self.state_dir, self.port,
                                                           {**self.run_of(7), "number": 9, "batch": {"branch": BRANCH}},
                                                           self.ref())[0])
        self.step_of_run(7).says(self.ref(), "pre-retirement")
        self.sweep()
        self.assertEqual(local_delivery.unproved_members(self.project, self.state_dir, self.port, view, "epic"), [])

    def release_group(self, *raises):
        self.port.checkpoint_dependencies = lambda number: ()
        self.proved_member()
        self.work(8, "y.py", "y = 2\n")
        self.sweep()
        s = self.checker_done()
        self.steps["acme-9"] = ProofStep(s)
        self.steps["acme-9"].release_raises = list(raises)

    def test_an_unconfirmed_release_waits_and_the_next_pass_finishes_without_a_second_merge(self):
        self.release_group(qa_role.AllocationOpen("closing"))
        self.sweep()
        merges = git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines()
        self.assertEqual((len(merges), self.port.writes), (1, []))
        self.assertEqual(self.run_of(9)["phase"], "STATUS_PENDING")
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        self.assertEqual(git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines(), merges)
        self.assertEqual(self.statuses(), ["merged"] * 3)

    def test_named_cleanup_blockers_stop_once_and_settle_no_card(self):
        self.release_group(qa_role.CleanupBlocked("blockers"), qa_role.CleanupBlocked("blockers"))
        self.sweep()
        self.assertIn("blockers", self.run_of(9)["cleanup_blocked"])
        told = len(self.sent)
        self.sweep()
        self.assertEqual((len(self.sent), self.port.writes), (told, []))
        self.assertEqual(self.run_of(9)["phase"], "STATUS_PENDING")


class GroupHead(BatchCase):
    """The group head goes through the ordinary delivery (`kanban_run.deliver`): the project check on the head, the
    workflow's merge condition on the head, one merge of the checked SHA, the roles of `after_merge`."""

    def setUp(self):
        super().setUp()
        self.shell_calls = []
        real = kanban_run.shell

        def spy(command, cwd, timeout=1800):
            if command == self.project.verify:
                self.shell_calls.append(str(cwd))
            return real(command, cwd, timeout)
        patcher = mock.patch.object(kanban_run, "shell", spy)
        patcher.start()
        self.addCleanup(patcher.stop)

    def condition(self, graph=None, **merge):
        document = workflow.build(project={"merge": {"approver": "run", **merge}}, project_name="p")
        self.project = dataclasses.replace(self.project, workflow=document, **({"roles": graph} if graph else {}))

    def first_parent_merges(self):
        return git(self.repo, "rev-list", "--merges", "--first-parent", "master").splitlines()

    def test_a_two_card_group_is_delivered_once(self):
        self.members_in()
        s = self.start(9)
        (Path(s["worktree"]) / "ok.flag").write_text("")
        head = self.ref()
        self.worker_done(s, self.review(s["tasks"][-1], "go", head))
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        [merge] = self.first_parent_merges()
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^2"), head)
        self.assertEqual(self.shell_calls, [s["worktree"]])
        self.assertEqual(self.sweep(), {})
        self.assertEqual((self.first_parent_merges(), self.shell_calls), ([merge], [s["worktree"]]))
        self.assert_remote_untouched()

    def test_the_merge_condition_is_read_on_the_group_head_only(self):
        self.members_in()
        s = self.start(9)
        (Path(s["worktree"]) / "ok.flag").write_text("")
        head = self.ref()
        self.worker_done(s, self.review(s["tasks"][-1], "go", "0" * 40))      # a go for another head
        self.sweep()
        self.assertEqual(self.first_parent_merges(), [])
        self.assertEqual(self.run_of(9)["phase"], "RUNNING")
        self.worker_done(s, self.review(s["tasks"][-1], "go", "0" * 40), self.review(s["tasks"][-1], "go", head, 20))
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})

    def test_a_moved_group_head_is_checked_again_and_asks_the_role_of_on_reset(self):
        self.condition(requires=[["reviewer:go"]], on_reset="reviewer:delta", after_push="reset")
        self.members_in()
        s = self.start(9)
        tree = Path(s["worktree"])
        (tree / "ok.flag").write_text("")
        first = self.ref()
        self.worker_done(s, self.review(s["tasks"][-1], "go", first))
        (tree / "y.py").write_text("y = 3\n")
        git(tree, "add", "y.py")
        git(tree, *ID, "commit", "-q", "-m", "feat: more\n\nTask: B.3 #9")
        moved = self.ref()
        self.assertNotEqual(first, moved)
        self.sweep()
        self.assertEqual(self.first_parent_merges(), [])
        created = [c for c in (json.loads(line) for line in self.log.read_text().splitlines())
                   if c[:2] == ["kanban", "create"] and "r" == c[c.index("--assignee") + 1]]
        self.assertEqual(len(created), 1)
        self.assertIn(moved, created[0][created[0].index("--body") + 1])
        self.sweep()
        self.assertEqual(len([1 for line in self.log.read_text().splitlines()
                              if '"create"' in line and '"r"' in line]), 1)
        delta = next(task for task in json.loads(self.board.read_text()) if task not in s["tasks"] and task != "t_1"
                     and "the head moved" in json.loads(self.board.read_text())[task]["task"]["title"])
        self.answer_of(delta, [self.review(delta, "go", moved, 30)])
        self.assertEqual(self.sweep(), {"acme-9": "MERGED"})
        [merge] = self.first_parent_merges()
        self.assertEqual(git(self.repo, "rev-parse", f"{merge}^2"), moved)
        self.assertEqual(len(self.shell_calls), 1)                    # the check ran for the head that was merged
        self.assertEqual(self.run_of(9)["verified"], moved)

    def test_a_group_ref_that_moved_before_the_merge_lock_merges_nothing(self):
        self.members_in()
        s = self.checker()
        head = self.ref()
        real = local_delivery.exclusive
        moved = []

        def exclusive(path, wait):
            if not moved:       # another writer moves the group ref after the check and before the merge
                other = git(self.repo, *ID, "commit-tree", "-p", head, "-m", "elsewhere", f"{head}^{{tree}}")
                git(self.repo, "update-ref", f"refs/heads/{BRANCH}", other, head)
                moved.append(other)
            return real(path, wait)
        with mock.patch.object(local_delivery, "exclusive", exclusive):
            self.sweep()
        self.assertEqual(self.first_parent_merges(), [])
        self.assertIn("moved to", self.run_of(9)["waiting"])
        self.assertEqual(self.run_of(9)["phase"], "RUNNING")

    def test_a_negative_group_result_follows_the_route_of_its_role_with_the_group_evidence(self):
        from singlepane.settings import roles as role_data
        graph = role_data.parse_graph("qa", {
            "worker": {"brief": "roles/worker.md", "verdicts": [{"name": "done", "effect": "positive"}],
                       "on": {"done": "reviewer"}},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker",
                         "verdicts": [{"name": "go", "effect": "positive"}, {"name": "no_go", "effect": "negative"},
                                      {"name": "escalate", "effect": "neutral"}],
                         "on": {"go": "qa", "no_go": "worker", "escalate": "deliver"}},
            "qa": {"brief": "roles/qa.md", "after": "reviewer",
                   "verdicts": [{"name": "pass", "effect": "positive"}, {"name": "fail", "effect": "negative"}],
                   "on": {"pass": "deliver", "fail": "worker"}}})
        self.condition(graph, requires=[["qa:pass"]], on_reset="owner")
        self.members_in()
        s = self.start(9)
        (Path(s["worktree"]) / "ok.flag").write_text("")
        head = self.ref()
        self.worker_done(s)
        self.answer_of("t_qa", [{"id": 77, "profile": "qa-p", "outcome": "completed", "started_at": 10,
                                 "ended_at": 11, "metadata": {"verdict": "fail", "head": head}}])
        kanban_run.write(self.state_dir, self.run_of(9), attempt={"role": "qa", "board_task": "t_qa"})
        self.sweep()
        self.assertEqual(self.first_parent_merges(), [])
        run = self.run_of(9)
        self.assertEqual(len(run["tasks"]), 2)                           # the writer's task, as the route of qa:fail says
        body = next(json.loads(line)[json.loads(line).index("--body") + 1] for line in self.log.read_text().splitlines()
                    if '"create"' in line and "fix: the result of qa" in line)
        self.assertIn(BRANCH, body)
        self.assertIn(head, body)
        self.assertIn("B.1 #7", body)
        self.assertIn("B.2 #8", body)
        self.sweep()                                                     # routed once
        self.assertEqual(len(self.run_of(9)["tasks"]), 2)


if __name__ == "__main__":
    unittest.main()
