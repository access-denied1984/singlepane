#!/usr/bin/env python3
"""The bridge from an owner's answer to a running card: a blocked board task with an `Owner decision:` comment
after its block is unblocked, so the worker reads the answer and goes on (a comment alone does not resume it)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.core import owner_decision  # noqa: E402


def task(events, comments):
    return {"task": {"id": "t_1", "status": "blocked"}, "events": events, "comments": comments}


def blocked(at):
    return {"kind": "blocked", "created_at": at, "payload": {"reason": "which org?"}}


def said(at, body, author="default"):
    return {"author": author, "body": body, "created_at": at}


class Decide(unittest.TestCase):
    def test_an_owner_decision_after_the_block_unblocks(self):
        self.assertTrue(owner_decision.answered(task([blocked(10)], [said(20, "Owner decision: Yes — keep the old org")])))

    def test_a_decision_from_before_the_block_does_not(self):
        self.assertFalse(owner_decision.answered(task([blocked(30)], [said(20, "Owner decision: Yes")])))

    def test_any_other_comment_does_not(self):
        self.assertFalse(owner_decision.answered(task([blocked(10)], [said(20, "please look")])))

    def test_the_latest_block_counts(self):
        shown = task([blocked(10), {"kind": "unblocked", "created_at": 15}, blocked(30)], [said(20, "Owner decision: A")])
        self.assertFalse(owner_decision.answered(shown))

    def test_a_task_that_is_not_blocked_is_left_alone(self):
        shown = task([blocked(10)], [said(20, "Owner decision: A")])
        shown["task"]["status"] = "ready"
        self.assertFalse(owner_decision.answered(shown))


class Run(unittest.TestCase):
    def test_blocked_question_answer_is_delivered_and_unblocks(self):
        shown = task([blocked(10)], [])
        calls = []
        def kanban(*args):
            calls.append(args)
            if args[0] == "list": return [{"id": "t_1"}]
            if args[0] == "show": return shown
            if args[0] == "comment": shown["comments"].append(said(20, args[2]))
            return "ok"
        owner_decision.run(kanban, response=lambda key: ("no", "Reason", 15, None) if ":blocked:" in key else None, wake=lambda _: None)
        self.assertIn("Owner decision: no — Reason", shown["comments"][0]["body"])
        self.assertIn(("unblock", "t_1"), calls)

    def test_split_yes_is_delivered_once_and_wakes_orchestrator(self):
        shown = task([blocked(10)], [])
        calls = []
        def kanban(*args):
            calls.append(args)
            if args[0] == "list": return [{"id": "t_1"}]
            if args[0] == "show": return shown
            if args[0] == "comment":
                shown["comments"].append(said(20, args[2]))
                return "ok"
            return "ok"
        def response(key):
            return ("yes", "", 15, "file:///draft") if key == "harness:split:t_1" else None
        wakes = []
        owner_decision.run(kanban, response=response, wake=wakes.append)
        owner_decision.run(kanban, response=response, wake=wakes.append)
        self.assertEqual(len([c for c in calls if c[0] == "comment"]), 1)
        self.assertIn("file:///draft", shown["comments"][0]["body"])
        self.assertIn("tracker write pending", shown["comments"][0]["body"])
        self.assertNotIn(("unblock", "t_1"), calls)
        self.assertEqual(len(wakes), 1)

    def test_split_no_records_reason_without_unblocking(self):
        shown = task([blocked(10)], [])
        calls = []
        def kanban(*args):
            calls.append(args)
            if args[0] == "list": return [{"id": "t_1"}]
            if args[0] == "show": return shown
            return "ok"
        wakes = []
        owner_decision.run(kanban, response=lambda key: ("no", "Нужны правки", 15, "file:///draft") if ":split:" in key else None, wake=wakes.append)
        self.assertTrue(any(c[0] == "comment" and "Нужны правки" in c[2] for c in calls))
        self.assertFalse(any(c[0] == "unblock" for c in calls))
        self.assertEqual(wakes, [])

    def test_only_answered_blocked_tasks_are_unblocked_and_a_quiet_board_costs_one_list(self):
        calls = []
        boards = {"t_1": task([blocked(10)], [said(20, "Owner decision: Yes")]),
                  "t_2": task([blocked(10)], [said(20, "hm")])}
        def kanban(*args):
            calls.append(args)
            if args[0] == "list":
                return [{"id": "t_1"}, {"id": "t_2"}]
            if args[0] == "show":
                return boards[args[1]]
            return None
        self.assertEqual(owner_decision.run(kanban), ["t_1"])
        self.assertIn(("unblock", "t_1"), calls)
        self.assertNotIn(("unblock", "t_2"), calls)
        calls.clear()
        owner_decision.run(lambda *args: calls.append(args) or [])
        self.assertEqual(calls, [("list",)])


if __name__ == "__main__":
    unittest.main()
