#!/usr/bin/env python3
"""Stopping a card on the real board (the `hermes kanban` CLI on a temporary board database) with real worker
processes: stop-all over mixed statuses, and the hook of an ordinary block."""
import json
import os
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from unittest import mock  # noqa: E402

from singlepane import cli  # noqa: E402
from singlepane.settings import config  # noqa: E402
from singlepane.core import board_requeue, stopping, workers  # noqa: E402
from test_stop_workers import alive, start_worker, token  # noqa: E402

# stop-all's board tests run the real command on a temporary board; they stay in the opt-in live run (HARNESS_LIVE=1)
# until the card-state work replaces them, so the ordinary check never starts the real `hermes`
pytestmark = pytest.mark.skipif(os.environ.get("HARNESS_LIVE") != "1", reason="runs the real hermes: set HARNESS_LIVE=1")
ROOT = Path(__file__).resolve().parent.parent
SCRUB = ("HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_SUPERVISED_CHILD", "HERMES_KANBAN_BOARD",
         "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_TASK", "HERMES_PROFILE", "HERMES_GATEWAY_SESSION")

BOARD_SETUP = r"""
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import hermes_bootstrap
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
conn = None
for line in sys.stdin:
    command, *args = json.loads(line)
    try:
        if command == 'open':
            if conn is not None:
                conn.close()
            os.environ['HERMES_KANBAN_DB'] = args[0]
            conn = kbc.connect(Path(args[0]))
            result = True
        elif command == 'create':
            result = kb.create_task(conn, title=args[0], assignee='claude-personal', workspace_kind='scratch')
        elif command == 'claim':
            result = kb.claim_task(conn, args[0]) is not None
        elif command == 'review':
            result = kb.request_review(conn, args[0], summary='done', force=True)
        elif command == 'link':
            result = kb.link_tasks(conn, *args)
        elif command == 'block':
            result = kb.block_task(conn, args[0], reason=args[1])
        elif command == 'unblock':
            result = kb.unblock_task(conn, args[0])
        print(json.dumps({'result': result}), flush=True)
    except Exception as exc:
        print(json.dumps({'error': repr(exc)}), flush=True)
if conn is not None:
    conn.close()
"""


def setUpModule():
    global setup_proc
    home = Path.home() / ".hermes"
    python = board_requeue.hermes_python(home)
    env = {k: v for k, v in os.environ.items() if k not in SCRUB}
    env.pop("HERMES_KANBAN_DB", None)
    env["HERMES_SAFE_MODE"] = "1"
    setup_proc = (subprocess.Popen([python, "-I", "-c", BOARD_SETUP, str(home / "hermes-agent")],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
                  if python and shutil.which("hermes") else None)


def tearDownModule():
    if setup_proc is not None:
        setup_proc.stdin.close()
        try:
            setup_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            setup_proc.kill()
            setup_proc.wait()
            raise
        finally:
            setup_proc.stdout.close()


@unittest.skipUnless(shutil.which("hermes"), "needs the hermes CLI")
class RealBoard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "kanban.db"
        self.env = {**{k: v for k, v in os.environ.items() if k not in SCRUB},
                    "HERMES_KANBAN_DB": str(self.db), "PYTHONPATH": str(ROOT),
                    "HERMES_SAFE_MODE": "1", "HARNESS_HOOK_GRACE": "0.05"}   # no plugin of the real Hermes home (corkboard) sees the test board
        self.setup_proc = setup_proc
        if self.setup_proc is not None:
            self.setup_board("open", str(self.db))
        else:
            self.board("init")
        self.procs = []
        self.addCleanup(self.reap)

    def setup_board(self, command, *args):
        if self.setup_proc is None:
            if command == "create":
                out = self.run_hermes("create", args[0], "--assignee", "claude-personal")
                return next(word for word in out.split() if word.startswith("t_")).strip(".,:")
            self.run_hermes(*(("request-review", args[0], "--summary", "done") if command == "review"
                              else (command, *args)))
            return True
        self.setup_proc.stdin.write(json.dumps([command, *args]) + "\n")
        self.setup_proc.stdin.flush()
        self.assertTrue(select.select([self.setup_proc.stdout], [], [], 60)[0], "board setup timed out")
        result = json.loads(self.setup_proc.stdout.readline())
        self.assertNotIn("error", result)
        self.assertTrue(result["result"])
        return result["result"]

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
        """Read the real board directly; send mutations through the CLI."""
        if args[0] in ("list", "show"):
            with sqlite3.connect(f"file:{self.db}?mode=ro", uri=True) as conn:
                conn.row_factory = sqlite3.Row
                if args[0] == "list":
                    return [dict(row) for row in conn.execute("SELECT * FROM tasks")]
                task_id = args[1]
                task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                events = [dict(row) for row in conn.execute(
                    "SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (task_id,))]
                for event in events:
                    event["payload"] = json.loads(event["payload"]) if event["payload"] else {}
                runs = [dict(row) for row in conn.execute(
                    "SELECT * FROM task_runs WHERE task_id = ? ORDER BY started_at, id", (task_id,))]
                return {"task": dict(task), "events": events, "runs": runs}
        return self.run_hermes(*args)

    def task(self, title):
        return self.setup_board("create", title)

    def running_with_worker(self, title, mode="ignore", task_id=None):
        """A claimed task whose latest run is bound to a real process (the board's `worker_bound` event)."""
        task_id = task_id or self.task(title)
        self.setup_board("claim", task_id)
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
        self.setup_board("claim", reviewing)
        self.setup_board("review", reviewing)
        parent = self.task("parent")
        waiting = self.task("waiting")
        self.setup_board("link", parent, waiting)
        before = {t: self.status(t) for t in (running, ready, reviewing, waiting)}
        self.assertEqual(before[reviewing], "review")
        self.assertEqual(before[waiting], "todo")
        said = []
        controls_path = self.tmp / "controls.json"
        stopped = stopping.stop_all(self.board, controls_path, say=said.append, grace=0.05, kill_wait=0.05)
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
            stopping.stop_all(refusing, self.tmp / "controls.json", say=lambda line: None, grace=0.05, kill_wait=0.05)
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
        return subprocess.run([sys.executable, "-m", "singlepane.core.blocked_hook"], input=json.dumps(payload),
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
        self.assertIn("ignored SIGTERM, killed with SIGKILL after 0.05s", done.stderr)
        proc.wait(timeout=15)
        self.assertFalse(alive(proc.pid))
        self.assertIn("ignored SIGTERM, killed with SIGKILL", done.stderr)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_harness_tick_runs_the_reconcile(self):
        task_id, proc, grandchild = self.running_with_worker("blocked by hand", mode="plain")
        self.setup_board("block", task_id, "which contract?")
        machine = config.Machine({}, {}, None, {})
        with mock.patch.object(cli, "owner_kanban", self.board), \
                mock.patch.object(cli, "controls_path_of_mode", return_value=self.tmp / "controls.json"), \
                mock.patch.object(cli.modes, "load", return_value={"kind": "nonstop"}), \
                mock.patch.object(cli.modes, "allowed", return_value=(0, "")), \
                mock.patch.object(cli.modes, "last_start", return_value=None), \
                mock.patch.object(cli.modes, "describe", return_value="mode"), \
                mock.patch.object(cli, "active_runs", return_value=0), \
                mock.patch.object(cli, "doctor_pass", return_value={"problems": [], "stop": False}), \
                mock.patch("builtins.print"):
            cli.run_tick(machine, lambda text: None, False, self.tmp / "mode.json")
        proc.wait(timeout=15)
        self.assertFalse(alive(proc.pid))
        self.assertFalse(alive(grandchild))


SELF_BLOCK = """
import json, os, signal, subprocess, sys, threading
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c", "import threading; threading.Event().wait()"])
print(child.pid, flush=True)
sys.stdin.readline()                       # the test binds this process to the task, then lets it block itself
task, reason, payload = sys.argv[1:4]
subprocess.run(["hermes", "kanban", "block", task, reason], check=True, capture_output=True)
hook = subprocess.run([sys.executable, "-m", "singlepane.core.blocked_hook"], input=payload, capture_output=True,
                      text=True, cwd=sys.argv[4])
print(json.dumps(hook.stderr), flush=True)
threading.Event().wait()
"""


SELF_BLOCK_PLAIN = """
import signal, subprocess, sys, threading
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c", "import threading; threading.Event().wait()"])
print(child.pid, flush=True)
sys.stdin.readline()
subprocess.run(["hermes", "kanban", "block", sys.argv[1], "which contract?"], check=True, capture_output=True)
print("blocked", flush=True)
threading.Event().wait()
"""


class Reconcile(RealBoard):
    """A plain `hermes kanban block` runs no config shell hook: the harness's own pass ends the worker."""

    def test_a_plain_cli_block_leaves_a_worker_that_the_reconcile_ends(self):
        for mode in ("plain", "ignore"):
            task_id, proc, grandchild = self.running_with_worker(f"blocked {mode}", mode=mode)
            kept, kept_proc, kept_grandchild = self.running_with_worker(f"still running {mode}", mode=mode)
            self.run_hermes("block", task_id, "which contract?")   # no hook is fired: the CLI itself ends here
            self.assertTrue(alive(proc.pid))
            said = []
            workers.reconcile(self.board, said.append, grace=0.05, kill_wait=0.05)
            proc.wait(timeout=5)
            self.assertFalse(alive(proc.pid))
            self.assertFalse(alive(grandchild))
            self.assertIn(f"{task_id}: no worker process alive", said)
            if mode == "ignore":
                self.assertTrue(any("ignored SIGTERM, killed with SIGKILL" in line for line in said), said)
            self.assertIsNotNone(self.board("show", task_id)["runs"][-1]["ended_at"])
            self.assertTrue(alive(kept_proc.pid) and alive(kept_grandchild), "a running task keeps its worker")
            again = []
            workers.reconcile(self.board, again.append, grace=0.05, kill_wait=0.05)   # idempotent: nothing left, nothing said
            self.assertEqual(again, [])

    def test_a_worker_that_blocks_itself_is_ended_by_the_detached_reap_and_is_never_reported_gone_early(self):
        task_id = self.task("self-blocking")
        self.setup_board("claim", task_id)
        reason = "Stopped by the owner: by itself"
        payload = json.dumps({"hook_event_name": "kanban_task_blocked", "profile": "claude-personal",
                              "extra": {"task_id": task_id, "board": None, "assignee": "claude-personal",
                                        "run_id": 1, "reason": reason}})
        env = {**self.env, "HOME": str(self.tmp), "HARNESS_REAP_GRACE": "0.05"}
        proc = subprocess.Popen([sys.executable, "-c", SELF_BLOCK, task_id, reason, payload, str(ROOT)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
        grandchild = int(proc.stdout.readline())
        self.procs.append((proc, grandchild))
        with sqlite3.connect(self.db) as conn:
            run_id = conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id = ?", (task_id,)).fetchone()[0]
            conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                         "VALUES (?, ?, 'worker_bound', ?, 1)",
                         (task_id, run_id, json.dumps({"pid": proc.pid, "started_at": token(proc.pid)})))
        proc.stdin.write("go\n")
        proc.stdin.flush()
        hook_said = json.loads(proc.stdout.readline())            # the hook ran inside the worker's own tree
        self.assertNotIn("no worker process alive", hook_said)
        self.assertIn(f"{task_id}: worker process {proc.pid} is the caller", hook_said)
        self.assertFalse(alive(grandchild), "the worker's other children end at once")
        proc.wait(timeout=20)                                       # the detached reap finishes the worker
        self.assertFalse(alive(proc.pid))
        self.assertEqual(self.status(task_id), "blocked")
        self.assertIsNotNone(self.board("show", task_id)["runs"][-1]["ended_at"])

    def test_a_worker_that_blocks_itself_with_no_hook_is_ended_by_the_reconcile_and_never_reported_gone_early(self):
        task_id = self.task("self-blocking, no hook")
        self.setup_board("claim", task_id)
        proc = subprocess.Popen([sys.executable, "-c", SELF_BLOCK_PLAIN, task_id], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True, env=self.env)
        grandchild = int(proc.stdout.readline())
        self.procs.append((proc, grandchild))
        with sqlite3.connect(self.db) as conn:
            run_id = conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id = ?", (task_id,)).fetchone()[0]
            conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                         "VALUES (?, ?, 'worker_bound', ?, 1)",
                         (task_id, run_id, json.dumps({"pid": proc.pid, "started_at": token(proc.pid)})))
        proc.stdin.write("go\n")
        proc.stdin.flush()
        self.assertEqual(proc.stdout.readline().strip(), "blocked")   # the worker blocked itself through the real CLI
        self.assertEqual(self.status(task_id), "blocked")
        self.assertTrue(alive(proc.pid) and alive(grandchild), "nothing has ended it yet: no hook ran")
        said = []
        left = workers.reconcile(self.board, said.append, grace=0.05, kill_wait=0.05)   # the independent pass, outside the worker
        proc.wait(timeout=5)
        self.assertEqual(left, [])
        self.assertFalse(alive(proc.pid))
        self.assertFalse(alive(grandchild))
        self.assertTrue(any(f"{task_id}: process {proc.pid} ignored SIGTERM, killed with SIGKILL" in l for l in said), said)
        self.assertEqual(said[-1], f"{task_id}: no worker process alive")
        self.assertIsNotNone(self.board("show", task_id)["runs"][-1]["ended_at"])


class ReapBoundToItsRun(RealBoard):
    def blocked_run(self, mode):
        task_id, proc, grandchild = self.running_with_worker("blocks", mode=mode)
        shown = self.board("show", task_id)
        bound = (workers.latest_run(shown)["id"], workers.task_pids(shown))
        self.assertEqual([pid for pid, _ in bound[1]], [proc.pid])
        self.setup_board("block", task_id, "which contract?")
        return task_id, proc, grandchild, bound

    def test_a_reap_after_the_task_was_resumed_ends_the_old_tree_and_leaves_the_new_worker_alone(self):
        task_id, old, old_grandchild, (run_id, pids) = self.blocked_run("plain")
        self.setup_board("unblock", task_id)
        new_id, new, new_grandchild = self.running_with_worker("resumed", task_id=task_id)   # a new run, a new worker
        self.assertNotEqual(workers.latest_run(self.board("show", task_id))["id"], run_id)
        said = []
        left = workers.reap(self.board, task_id, said.append, 0, grace=0.05, kill_wait=0.05, run_id=run_id, pids=pids)
        old.wait(timeout=5)
        self.assertEqual(left, [])
        self.assertFalse(alive(old.pid) or alive(old_grandchild), "the blocked run's worker tree is gone")
        self.assertTrue(alive(new.pid) and alive(new_grandchild), "the resumed run's worker survives")
        self.assertTrue(any("newer run" in line and "not touched" in line for line in said), said)
        self.assertEqual(said[-1], f"{task_id}: no run {run_id} worker process alive")
        self.assertFalse(any(line.endswith(": no worker process alive") for line in said), said)

    def test_the_detached_reap_started_by_the_hook_ends_the_old_tree_when_the_task_resumed_inside_its_grace(self):
        task_id = self.task("self-blocking, resumed")
        self.setup_board("claim", task_id)
        reason = "which contract?"
        payload = json.dumps({"hook_event_name": "kanban_task_blocked", "profile": "claude-personal",
                              "extra": {"task_id": task_id, "board": None, "assignee": "claude-personal",
                                        "run_id": 1, "reason": reason}})
        env = {**self.env, "HOME": str(self.tmp), "HARNESS_REAP_GRACE": "8", "HARNESS_HOOK_GRACE": "0.2"}
        old = subprocess.Popen([sys.executable, "-c", SELF_BLOCK, task_id, reason, payload, str(ROOT)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
        old_grandchild = int(old.stdout.readline())
        self.procs.append((old, old_grandchild))
        with sqlite3.connect(self.db) as conn:
            run_id = conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id = ?", (task_id,)).fetchone()[0]
            conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                         "VALUES (?, ?, 'worker_bound', ?, 1)",
                         (task_id, run_id, json.dumps({"pid": old.pid, "started_at": token(old.pid)})))
        old.stdin.write("go\n")
        old.stdin.flush()
        json.loads(old.stdout.readline())                     # the hook ran inside the old worker's tree and spawned the reap
        self.assertTrue(alive(old.pid), "the caller is left for the delayed reap")
        self.setup_board("unblock", task_id)
        _, new, new_grandchild = self.running_with_worker("resumed", task_id=task_id)   # inside the reap's grace
        self.assertNotEqual(workers.latest_run(self.board("show", task_id))["id"], run_id)
        self.assertTrue(alive(old.pid), "the reap has not fired yet: the resume happened inside its grace")
        old.wait(timeout=30)                                  # the delayed reap fires after the resume
        self.assertFalse(alive(old.pid) or alive(old_grandchild), "the old worker tree is gone")
        self.assertTrue(alive(new.pid) and alive(new_grandchild), "the resumed run's worker survives")

    def test_a_reap_with_no_resume_ends_the_blocked_runs_worker(self):
        task_id, proc, grandchild, (run_id, pids) = self.blocked_run("ignore")
        said = []
        left = workers.reap(self.board, task_id, said.append, 0, grace=0.05, kill_wait=0.05, run_id=run_id, pids=pids)
        proc.wait(timeout=5)
        self.assertEqual(left, [])
        self.assertFalse(alive(proc.pid))
        self.assertFalse(alive(grandchild))
        self.assertEqual(said[-1], f"{task_id}: no worker process alive")


if __name__ == "__main__":
    unittest.main()


class NoPinOnTheOwnersCorkboard(RealBoard):
    def test_a_block_on_the_test_board_leaves_no_pin_on_the_corkboard(self):
        task_id = self.task("blocks")
        self.setup_board("claim", task_id)
        self.run_hermes("block", task_id, "which contract?")
        db = Path.home() / ".hermes" / "plugin-data" / "corkboard" / "data.db"
        if not db.is_file():
            self.skipTest("no corkboard on this machine")
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            pins = conn.execute("SELECT id, title FROM pins WHERE source = ?", (f"kanban:default/{task_id}",)).fetchall()
        self.assertEqual(pins, [], "a test board block reached the owner's corkboard")
