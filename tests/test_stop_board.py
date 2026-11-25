#!/usr/bin/env python3
"""Stopping a card on the real board (the `hermes kanban` CLI on a temporary board database) with real worker
processes: stop-all over mixed statuses, and the hook of an ordinary block."""
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_harness.core import stopping  # noqa: E402
from test_stop_workers import alive, start_worker, token  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SCRUB = ("HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_SUPERVISED_CHILD", "HERMES_SAFE_MODE", "HERMES_KANBAN_BOARD",
         "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_TASK", "HERMES_PROFILE", "HERMES_GATEWAY_SESSION")


@unittest.skipUnless(shutil.which("hermes"), "needs the hermes CLI")
class RealBoard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "kanban.db"
        self.env = {**{k: v for k, v in os.environ.items() if k not in SCRUB},
                    "HERMES_KANBAN_DB": str(self.db), "PYTHONPATH": str(ROOT)}
        self.board("init")
        self.procs = []
        self.addCleanup(self.reap)

    def reap(self):
        for proc, grandchild in self.procs:
            for pid in (proc.pid, grandchild):
                if alive(pid):
                    os.kill(pid, signal.SIGKILL)
            proc.wait()

    def run_hermes(self, *args):
        done = subprocess.run(["hermes", "kanban", *args], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(done.returncode, 0, f"{args}: {done.stderr or done.stdout}")
        return done.stdout

    def board(self, *args):
        """The harness's `kanban(*args)` callable over the real CLI."""
        out = self.run_hermes(*args, *(["--json"] if args[0] in ("list", "show") else []))
        return json.loads(out) if args[0] in ("list", "show") else out

    def task(self, title, *extra):
        out = self.run_hermes("create", title, "--assignee", "claude-personal", *extra)
        return next(word for word in out.split() if word.startswith("t_")).strip(".,:")

    def running_with_worker(self, title, mode="ignore"):
        """A claimed task whose latest run is bound to a real process (the board's `worker_bound` event)."""
        task_id = self.task(title)
        self.run_hermes("claim", task_id)
        proc, grandchild = start_worker(mode)
        self.procs.append((proc, grandchild))
        with sqlite3.connect(self.db) as conn:
            run_id = conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id = ?", (task_id,)).fetchone()[0]
            conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                         "VALUES (?, ?, 'worker_bound', ?, 1)",
                         (task_id, run_id, json.dumps({"pid": proc.pid, "started_at": token(proc.pid)})))
        return task_id, proc, grandchild

    def status(self, task_id):
        return self.board("show", task_id)["task"]["status"]


class StopAllOnTheRealBoard(RealBoard):
    def test_mixed_statuses_stop_end_the_workers_and_start_resumes_exactly_the_blocked_ones_once(self):
        running, proc, grandchild = self.running_with_worker("running")
        ready = self.task("ready")
        reviewing = self.task("reviewing")
        self.run_hermes("claim", reviewing)
        self.run_hermes("request-review", reviewing, "--summary", "done")
        parent = self.task("parent")
        waiting = self.task("waiting")
        self.run_hermes("link", parent, waiting)
        before = {t: self.status(t) for t in (running, ready, reviewing, waiting)}
        self.assertEqual(before[reviewing], "review")
        self.assertEqual(before[waiting], "todo")
        said = []
        controls_path = self.tmp / "controls.json"
        stopped = stopping.stop_all(self.board, controls_path, say=said.append, grace=0.5)
        proc.wait(timeout=5)
        self.assertFalse(alive(proc.pid))
        self.assertFalse(alive(grandchild))
        self.assertIn(running, stopped)
        self.assertIn(ready, stopped)
        self.assertNotIn(reviewing, stopped)
        self.assertNotIn(waiting, stopped)
        self.assertEqual((self.status(running), self.status(ready)), ("blocked", "blocked"))
        self.assertEqual((self.status(reviewing), self.status(waiting)), ("review", "todo"))
        self.assertTrue(any(f"{running}: process {proc.pid} ignored SIGTERM, killed" in line for line in said), said)
        self.assertTrue(any(f"{running}: no worker process alive" in line for line in said), said)
        runs = self.board("show", running)["runs"]
        self.assertIsNotNone(runs[-1]["ended_at"])
        self.assertEqual(sorted(stopping.resume(self.board, controls_path)), sorted(stopped))
        self.assertEqual(self.status(running), "ready")
        self.assertEqual(len(self.board("show", running)["runs"]), len(runs))
        self.assertEqual(stopping.resume(self.board, controls_path), [])

    def test_a_refused_block_does_not_leave_a_worker_alive(self):
        task_id, proc, grandchild = self.running_with_worker("running")
        refusing = lambda *args: (_ for _ in ()).throw(RuntimeError("refused")) if args[0] == "block" else self.board(*args)
        with self.assertRaises(stopping.WorkerAlive) as raised:
            stopping.stop_all(refusing, self.tmp / "controls.json", say=lambda line: None, grace=0.5)
        proc.wait(timeout=5)
        self.assertIn("not blocked", str(raised.exception))
        self.assertFalse(alive(proc.pid))
        self.assertFalse(alive(grandchild))


class BlockedTaskHook(RealBoard):
    def fire(self, task_id, reason):
        payload = {"hook_event_name": "kanban_task_blocked", "profile": "claude-personal",
                   "extra": {"task_id": task_id, "board": None, "assignee": "claude-personal", "run_id": 1,
                             "reason": reason}}
        env = {**self.env, "HOME": str(self.tmp)}   # no route secret there: the wake itself must not matter
        return subprocess.run([sys.executable, "-m", "agent_harness.core.blocked_hook"], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, timeout=60, cwd=ROOT)

    def test_a_plain_block_ends_the_worker_and_its_children(self):
        for reason in ("which contract?", "Stopped by the owner: by hand"):
            task_id, proc, grandchild = self.running_with_worker(f"task {reason[:5]}", mode="plain")
            self.run_hermes("block", task_id, reason)
            done = self.fire(task_id, reason)
            proc.wait(timeout=15)
            self.assertFalse(alive(proc.pid), done.stderr)
            self.assertFalse(alive(grandchild), done.stderr)
            self.assertIn(f"{task_id}: no worker process alive", done.stderr)
            self.assertEqual(self.status(task_id), "blocked")
            self.assertIsNotNone(self.board("show", task_id)["runs"][-1]["ended_at"])

    def test_a_worker_ignoring_sigterm_is_killed_by_the_hook(self):
        task_id, proc, grandchild = self.running_with_worker("stubborn", mode="ignore")
        self.run_hermes("block", task_id, "Stopped by the owner: by hand")
        done = self.fire(task_id, "Stopped by the owner: by hand")
        proc.wait(timeout=15)
        self.assertFalse(alive(proc.pid))
        self.assertIn("ignored SIGTERM, killed with SIGKILL", done.stderr)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
