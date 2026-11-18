#!/usr/bin/env python3
"""A card run on the Hermes Kanban board: start makes the worktree and the board task; deliver verifies, pushes and
opens the PR, or hands a failed check back to the worker; sweep delivers what the board finished."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import kanban_run  # noqa: E402
from agent_harness.config import Project  # noqa: E402

ENV = {**os.environ, "TZ": "UTC"}
ID = ("-c", "user.name=anon", "-c", "user.email=anon@localhost")

FAKE_HERMES = r'''
import json, os, sys
log, board = os.environ["FAKE_KANBAN_LOG"], os.environ["FAKE_BOARD"]
args = sys.argv[1:]
with open(log, "a") as f:
    f.write(json.dumps(args) + "\n")
tasks = json.load(open(board)) if os.path.exists(board) else {}
if args[:2] == ["kanban", "create"]:
    task_id = f"t_{len(tasks) + 1}"
    tasks[task_id] = {"task": {"id": task_id, "status": "ready"}, "runs": [], "events": []}
    json.dump(tasks, open(board, "w"))
    print(json.dumps({"id": task_id}))
elif args[:2] == ["kanban", "show"]:
    print(json.dumps(tasks[args[2]]))
'''

CARD = "## Problem\nX is slow.\n\n## Intended result\nX is fast.\n\n## Scope\n- Make X fast."


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env=ENV).stdout.strip()


class FakeTracker:
    def __init__(self):
        self.issues = {7: {"number": 7, "title": "Make X fast", "body": CARD, "state": "open"},
                       8: {"number": 8, "title": "Use X", "body": CARD, "state": "open"}}

    def issue(self, number):
        return dict(self.issues[number])

    def url(self, number):
        return f"https://tracker/t/{number}"


class KanbanRun(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-kanban-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        origin = self.dir / "origin.git"
        git(self.dir, "init", "-q", "--bare", "-b", "master", str(origin))
        self.repo = self.dir / "repo"
        git(self.dir, "clone", "-q", str(origin), str(self.repo))
        (self.repo / "x.py").write_text("x = 1\n")
        (self.repo / "AGENTS.md").write_text("Project rules\n")
        (self.repo / ".git" / "info" / "exclude").write_text("/AGENTS.md\n/docs/agents\nprepared.flag\nok.flag\n")
        git(self.repo, "add", "x.py")
        git(self.repo, *ID, "commit", "-q", "-m", "base")
        git(self.repo, "push", "-q", "origin", "master")
        fake = self.dir / "hermes"
        fake.write_text(f"#!{sys.executable}\n{FAKE_HERMES}")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.board = self.dir / "board.json"
        self.log = self.dir / "kanban.log"
        for key, value in (("HARNESS_HERMES", str(fake)), ("FAKE_BOARD", str(self.board)),
                           ("FAKE_KANBAN_LOG", str(self.log))):
            os.environ[key] = value
            self.addCleanup(os.environ.pop, key, None)
        self.state_dir = self.dir / "state"
        self.project = Project(name="p", repo=str(self.repo), key="nt", target="master", delivery="pr",
                               branch_type="feat", prepare="touch prepared.flag", verify="test -f ok.flag",
                               notes="Run the tests with make test.",
                               areas=({"name": "backend", "paths": ["x.py"], "reviewers": ["alice"]},),
                               labels=({"label": "backend only", "requires": ["backend"]},))
        self.tracker = FakeTracker()
        self.sent, self.opened = [], []

    # ---- helpers

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def board_set(self, task_id, status, runs=(), events=()):
        tasks = json.loads(self.board.read_text())
        tasks[task_id].update(task={"id": task_id, "status": status}, runs=list(runs), events=list(events))
        self.board.write_text(json.dumps(tasks))

    def work(self, s, ok=True):
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 2\n")
        git(tree, "add", "x.py")
        git(tree, *ID, "commit", "-q", "-m", "perf(x): make x fast [NT-7]")
        if ok:
            (tree / "ok.flag").write_text("")   # an ignored file the verify command looks for

    def open_pr(self, **kw):
        self.opened.append(kw)
        return "https://pr/1"

    def deliver(self, run_id="nt-7"):
        return kanban_run.deliver(self.project, self.state_dir, run_id, self.tracker, self.sent.append,
                                  open_pr=self.open_pr)

    # ---- start

    def test_start_makes_the_branch_worktree_and_board_task(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        tree = Path(s["worktree"])
        self.assertEqual(s["branch"], "feat/nt-7/make-x-fast")
        self.assertEqual(git(tree, "rev-parse", "--abbrev-ref", "HEAD"), "feat/nt-7/make-x-fast")
        self.assertFalse((tree / "AGENTS.md").is_symlink())            # a copy: Hermes skips links out of the root
        self.assertEqual((tree / "AGENTS.md").read_text(), "Project rules\n")
        self.assertTrue((tree / "prepared.flag").exists())
        create = self.calls()[0]
        self.assertEqual(create[:2], ["kanban", "create"])
        self.assertEqual(create[create.index("--assignee") + 1], "worker")
        self.assertEqual(create[create.index("--workspace") + 1], f"dir:{tree}")
        body = create[create.index("--body") + 1]
        self.assertIn("## Scope\n- Make X fast.", body)
        self.assertIn('reviewer "reviewer"', body)
        self.assertIn("Never push", body)
        self.assertIn("Run the tests with make test.", body)
        self.assertEqual((s["phase"], s["tasks"]), ("RUNNING", ["t_1"]))

    def test_a_second_start_of_the_same_card_is_refused(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        with self.assertRaisesRegex(kanban_run.KanbanError, "already has a kanban run"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker)

    def test_a_closed_card_is_refused(self):
        self.tracker.issues[7]["state"] = "closed"
        with self.assertRaisesRegex(kanban_run.KanbanError, "closed"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker)

    # ---- deliver

    def test_nothing_happens_while_the_board_task_runs(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        self.board_set("t_1", "review")
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.opened, [])

    def test_done_and_verified_opens_the_pr(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        self.work(s)
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested",
                                             "summary": "X is cached now."}])
        self.assertEqual(self.deliver(), "PR_OPEN")
        pr = self.opened[0]
        self.assertEqual((pr["base"], pr["head"], pr["title"]), ("master", "feat/nt-7/make-x-fast",
                                                                 "perf: make x fast [NT-7]"))
        self.assertTrue(pr["body"].startswith("[NT-7](https://tracker/t/7)\n\n## What changed\n- X is cached now."))
        self.assertIn("## Checks\n- `test -f ok.flag` — passed (exit 0).", pr["body"])
        self.assertNotIn("## Notes", pr["body"])
        self.assertIn("X is cached now.", pr["body"])
        self.assertEqual((pr["labels"], pr["reviewers"]), (["backend only"], ["alice"]))
        self.assertIn("feat/nt-7/make-x-fast", git(self.dir / "origin.git", "branch"))
        self.assertIn("✅ NT-7", self.sent[-1])

    def test_a_failed_check_goes_back_to_the_worker_then_to_the_owner(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        self.work(s, ok=False)
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        fix = self.calls()[-1]
        self.assertEqual(fix[fix.index("--parent") + 1], "t_1")
        self.assertIn("project check failed", fix[fix.index("--body") + 1])
        for task_id in ("t_2", "t_3"):
            self.board_set(task_id, "done")
            phase = self.deliver()
        self.assertEqual(phase, "WAITING_OWNER")
        self.assertIn("still fails after 2 fixes", self.sent[-1])
        self.assertEqual(self.opened, [])

    def test_uncommitted_changes_are_not_delivered(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        self.work(s)
        (Path(s["worktree"]) / "x.py").write_text("x = 3\n")
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        self.assertEqual(self.opened, [])

    def test_a_blocked_task_asks_the_owner_once(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        self.board_set("t_1", "blocked", events=[{"kind": "blocked", "payload": {"reason": "Which cache?"}}])
        self.deliver()
        self.deliver()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Which cache?", self.sent[0])

    def test_a_stacked_run_opens_its_pr_against_the_parent_branch(self):
        parent = kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        self.work(parent)
        self.board_set("t_1", "done")
        self.deliver()
        child = kanban_run.start(self.project, 8, self.state_dir, self.tracker, on="nt-7")
        self.assertEqual(child["base"], "origin/feat/nt-7/make-x-fast")
        tree = Path(child["worktree"])
        (tree / "y.py").write_text("y = 1\n")
        git(tree, "add", "y.py")
        git(tree, *ID, "commit", "-q", "-m", "feat(y): use x [NT-8]")
        (tree / "ok.flag").write_text("")
        self.board_set("t_2", "done")
        self.assertEqual(self.deliver("nt-8"), "PR_OPEN")
        self.assertEqual(self.opened[-1]["base"], "feat/nt-7/make-x-fast")
        self.assertIn("## Notes\n- Stacked on https://pr/1: merge that PR first.", self.opened[-1]["body"])

    # ---- sweep

    def test_sweep_delivers_finished_runs_only(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        self.work(s)
        self.board_set("t_1", "done")
        kanban_run.start(self.project, 8, self.state_dir, self.tracker)
        self.board_set("t_1", "done")
        self.board_set("t_2", "running")
        changed = kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                   self.sent.append, open_pr=self.open_pr)
        self.assertEqual(changed, {"nt-7": "PR_OPEN"})

    def test_sweep_reports_a_failed_delivery_and_goes_on(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker)
        self.work(s)
        self.board_set("t_1", "done")

        def broken(**kw):
            raise subprocess.CalledProcessError(1, ["gh"], stderr="no network")
        changed = kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                   self.sent.append, open_pr=broken)
        self.assertEqual(changed, {})
        self.assertIn("⛔ NT-7: delivery failed", self.sent[-1])


if __name__ == "__main__":
    unittest.main()
