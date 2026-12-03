#!/usr/bin/env python3
"""Stopping a card ends its worker process: real child processes, no mocks of the OS."""
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import controls, stopping, workers  # noqa: E402

BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
STUBBORN = textwrap.dedent("""
    import signal, subprocess, sys, time
    if sys.argv[1] == "ignore":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    print(child.pid, flush=True)
    time.sleep(60)
""")


def start_worker(mode):
    proc = subprocess.Popen([sys.executable, "-c", STUBBORN, mode], stdout=subprocess.PIPE, text=True)
    grandchild = int(proc.stdout.readline())
    return proc, grandchild


def token(pid):
    ticks = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    return f"{BOOT}:1|{ticks}"


def alive(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def shown_for(pid, run_id=7):
    return {"task": {"id": "t_run", "status": "blocked"},
            "runs": [{"id": run_id, "worker_pid": None, "ended_at": 1}],
            "events": [{"kind": "worker_bound", "run_id": run_id, "payload": {"pid": pid, "started_at": token(pid)}}]}


class Board:
    def __init__(self, shown):
        self.shown, self.calls, self.status = shown, [], "running"

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "list":
            return [{"id": "t_run", "status": self.status}]
        if args[0] == "show":
            return dict(self.shown, task={"id": "t_run", "status": self.status},
                        events=self.shown["events"] + ([{"kind": "blocked", "payload": {"reason": stopping.REASON}}]
                                                       if self.status == "blocked" else []))
        if args[0] == "block":
            self.status = "blocked"
        if args[0] == "unblock":
            self.status = "ready"


class Cleanup(unittest.TestCase):
    def spawn(self, mode):
        proc, grandchild = start_worker(mode)
        self.addCleanup(proc.wait)
        self.addCleanup(lambda: [os.kill(p, signal.SIGKILL) for p in (proc.pid, grandchild) if alive(p)])
        return proc, grandchild


class EndWorkers(Cleanup):
    def test_worker_and_its_children_end_on_sigterm(self):
        proc, grandchild = self.spawn("plain")
        reports = workers.end(workers.task_pids(shown_for(proc.pid)), grace=5, kill_wait=5)
        proc.wait(timeout=5)
        self.assertFalse(alive(proc.pid))
        self.assertFalse(alive(grandchild))
        self.assertEqual([(r["pid"], r["how"]) for r in reports if r["pid"] == proc.pid], [(proc.pid, "terminated")])
        self.assertEqual(workers.survivors(reports), [])

    def test_a_worker_ignoring_sigterm_is_killed_after_the_timeout_and_the_message_says_so(self):
        proc, grandchild = self.spawn("ignore")
        started = time.monotonic()
        reports = workers.end(workers.task_pids(shown_for(proc.pid)), grace=0.5, kill_wait=5)
        proc.wait(timeout=5)
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertFalse(alive(proc.pid))
        self.assertFalse(alive(grandchild))
        self.assertEqual([r["how"] for r in reports if r["pid"] == proc.pid], ["killed"])
        text = workers.describe("t_run", reports, grace=0.5)
        self.assertIn(f"{proc.pid} ignored SIGTERM, killed with SIGKILL after 0.5s", text)

    def test_a_pid_reused_by_another_process_is_not_touched(self):
        proc, _ = self.spawn("plain")
        shown = shown_for(proc.pid)
        shown["events"][0]["payload"]["started_at"] = f"{BOOT}:1|1"
        self.assertEqual(workers.task_pids(shown), [])
        self.assertTrue(alive(proc.pid))

    def test_only_the_latest_run_counts_and_run_worker_pid_is_included(self):
        shown = shown_for(os.getpid(), run_id=5)
        shown["runs"] = [{"id": 5, "worker_pid": None}, {"id": 6, "worker_pid": os.getpid()}]
        shown["events"].append({"kind": "spawned", "run_id": 6, "payload": {"pid": os.getpid(), "started_at": token(os.getpid())}})
        self.assertEqual([p for p, _ in workers.task_pids(shown)], [os.getpid()])
        shown["runs"] = [{"id": 5, "worker_pid": None}]
        self.assertEqual([p for p, _ in workers.task_pids(shown)], [os.getpid()])
        shown["runs"] = [{"id": 5, "worker_pid": None}, {"id": 9, "worker_pid": None}]
        self.assertEqual(workers.task_pids(shown), [])

    def test_the_caller_and_its_ancestors_are_never_ended(self):
        reports = workers.end([(os.getpid(), token(os.getpid()))], grace=0.1, kill_wait=0.1)
        self.assertEqual(reports, [{"pid": os.getpid(), "how": "deferred"}])   # reported, never signalled
        self.assertTrue(alive(os.getpid()))

    def test_the_wait_after_sigkill_is_the_one_asked_for(self):
        from unittest import mock
        with mock.patch.object(workers, "wait_gone", return_value=[]) as waited:
            workers.end([], grace=0.25, kill_wait=1.5)
        self.assertEqual([call.args[1] for call in waited.call_args_list], [0.25, 1.5])

    def test_no_pid_means_nothing_to_end(self):
        self.assertEqual(workers.end([], grace=0.1, kill_wait=0.1), [])


class StopAllEndsWorkers(Cleanup):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "controls.json"

    def test_stop_all_ends_the_worker_prints_the_check_and_start_resumes_once(self):
        proc, grandchild = self.spawn("ignore")
        board, said = Board(shown_for(proc.pid)), []
        stopped = stopping.stop_all(board, self.path, say=said.append, grace=0.5, kill_wait=5)
        proc.wait(timeout=5)
        self.assertEqual(stopped, ["t_run"])
        self.assertFalse(alive(proc.pid))
        self.assertFalse(alive(grandchild))
        self.assertTrue(any("ignored SIGTERM, killed" in line for line in said), said)
        self.assertTrue(any("t_run: no worker process alive" in line for line in said), said)
        self.assertLess(board.calls.index(("block", "t_run", stopping.REASON)),
                        next(i for i, c in enumerate(board.calls) if c[0] == "show"))
        self.assertEqual(stopping.resume(board, self.path), ["t_run"])
        self.assertEqual([c for c in board.calls if c[0] == "unblock"], [("unblock", "t_run")])
        self.assertEqual(controls.load(self.path)["stopped"], [])

    def test_a_survivor_is_reported_and_raised_after_the_stop_is_recorded(self):
        proc, _ = self.spawn("plain")
        board = Board(shown_for(proc.pid))
        real = workers.end
        workers.end = lambda pids, grace, kill_wait, spare=None: [{"pid": proc.pid, "how": "alive"}]
        self.addCleanup(setattr, workers, "end", real)
        with self.assertRaises(stopping.WorkerAlive) as raised:
            stopping.stop_all(board, self.path, say=lambda line: None, grace=0.1, kill_wait=0.1)
        self.assertIn(str(proc.pid), str(raised.exception))
        self.assertEqual(controls.load(self.path)["stopped"], ["t_run"])


if __name__ == "__main__":
    unittest.main()
