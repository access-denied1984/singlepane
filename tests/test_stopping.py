#!/usr/bin/env python3
"""Stop all / Start: the owner stops every board task that works or waits to work, and Start resumes exactly those
(a task someone else blocked stays blocked)."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import controls, stopping  # noqa: E402

REASON = "Stopped by the owner: stop all; resume with Start"


class Board:
    def __init__(self, tasks):
        self.tasks = dict(tasks)   # id -> (status, block reason)
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "list":
            return [{"id": i, "status": s} for i, (s, _) in self.tasks.items()]
        if args[0] == "show":
            status, reason = self.tasks[args[1]]
            events = [{"kind": "blocked", "payload": {"reason": reason}}] if reason else []
            return {"task": {"id": args[1], "status": status}, "events": events}
        if args[0] == "block":   # the real board blocks only running and ready tasks
            if self.tasks[args[1]][0] not in ("running", "ready"):
                raise RuntimeError(f"cannot block {args[1]}")
            self.tasks[args[1]] = ("blocked", args[2])
        if args[0] == "unblock":
            self.tasks[args[1]] = ("ready", None)
        return None


class StopAll(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "controls.json"

    def test_every_task_the_board_can_block_is_blocked_and_remembered(self):
        board = Board({"t_run": ("running", None), "t_rdy": ("ready", None), "t_rev": ("review", None),
                       "t_todo": ("todo", None), "t_done": ("done", None), "t_blk": ("blocked", "a question")})
        self.assertEqual(stopping.stop_all(board, self.path, grace=0.05, kill_wait=0.05), ["t_rdy", "t_run"])
        self.assertEqual(board.tasks["t_rev"][0], "review")
        self.assertEqual(board.tasks["t_todo"][0], "todo")
        self.assertEqual(board.tasks["t_run"], ("blocked", REASON))
        self.assertEqual(board.tasks["t_done"][0], "done")
        self.assertEqual(board.tasks["t_blk"], ("blocked", "a question"))
        self.assertEqual(controls.load(self.path)["stopped"], ["t_rdy", "t_run"])

    def test_start_resumes_only_what_stop_all_stopped(self):
        board = Board({"t_run": ("running", None), "t_blk": ("blocked", "a question")})
        stopping.stop_all(board, self.path, grace=0.05, kill_wait=0.05)
        self.assertEqual(stopping.resume(board, self.path), ["t_run"])
        self.assertEqual(board.tasks["t_run"][0], "ready")
        self.assertEqual(board.tasks["t_blk"], ("blocked", "a question"))
        self.assertEqual(controls.load(self.path)["stopped"], [])

    def test_a_stopped_task_blocked_again_for_another_reason_is_left_alone(self):
        board = Board({"t_run": ("running", None)})
        stopping.stop_all(board, self.path, grace=0.05, kill_wait=0.05)
        board.tasks["t_run"] = ("blocked", "the orchestrator asks something")
        self.assertEqual(stopping.resume(board, self.path), [])
        self.assertEqual(board.tasks["t_run"][0], "blocked")

    def test_stop_all_twice_keeps_both_sets(self):
        board = Board({"t_a": ("running", None)})
        stopping.stop_all(board, self.path, grace=0.05, kill_wait=0.05)
        board.tasks["t_b"] = ("ready", None)
        stopping.stop_all(board, self.path, grace=0.05, kill_wait=0.05)
        self.assertEqual(controls.load(self.path)["stopped"], ["t_a", "t_b"])


if __name__ == "__main__":
    unittest.main()
