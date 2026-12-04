#!/usr/bin/env python3
"""The shell hook before `kanban_request_changes`: the review round limit is held by code, not by the role text."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import review_cap  # noqa: E402


def call(task="t_1", tool="kanban_request_changes"):
    return {"hook_event_name": "pre_tool_call", "tool_name": tool, "tool_input": {"reason": "NO_GO: x"},
            "profile": "codex", "extra": {"kanban_task_id": task}}


def no_go(at):
    return {"kind": "changes_requested", "created_at": at, "payload": {"reason": "NO_GO"}}


def refused(payload, events, body=""):
    answer = review_cap.decide(payload, events=list(events), body=body)
    return answer is not None and answer["action"] == "block"


class Decide(unittest.TestCase):
    def test_the_first_round_of_changes_goes_back_to_the_worker(self):
        self.assertFalse(refused(call(), []))

    def test_the_second_round_is_refused_and_the_reviewer_is_told_to_complete_with_a_verdict_of_its_body(self):
        answer = review_cap.decide(call(), events=[no_go(10)], body="")
        self.assertIsNotNone(answer)
        self.assertEqual(answer["action"], "block")
        self.assertIn("kanban_complete", answer["message"])
        self.assertIn('"verdict": <the verdict your task body names', answer["message"])
        self.assertNotIn("escalate", answer["message"])
        self.assertIn("findings", answer["message"])

    def test_no_role_is_told_to_block_its_board_task_to_reach_the_orchestrator(self):
        answer = review_cap.decide(call(), events=[no_go(10)], body="")
        self.assertNotIn("kanban_block", answer["message"])
        self.assertFalse(hasattr(review_cap, "LIMIT_REASON"))

    def test_an_unblock_by_an_agent_does_not_reset_the_count(self):
        events = [no_go(10), {"kind": "blocked", "created_at": 11}, {"kind": "unblocked", "created_at": 12}]
        self.assertTrue(refused(call(), events))

    def test_a_comment_does_not_grant_a_round(self):
        self.assertFalse(hasattr(review_cap, "GRANT"))

    def test_the_round_limit_is_the_one_the_task_body_names(self):
        body = "## How to work\n- Review round limit: 2 (rounds of requested changes before the reviewer escalates).\n"
        self.assertFalse(refused(call(), [no_go(10)], body))
        self.assertTrue(refused(call(), [no_go(10), no_go(20)], body))

    def test_a_body_without_a_limit_uses_one_round(self):
        self.assertTrue(refused(call(), [no_go(10)], "Fix the bug."))
        self.assertEqual(review_cap.limit_in("Review round limit: x"), review_cap.ROUNDS)

    def test_the_limit_line_is_what_the_hook_reads(self):
        self.assertEqual(review_cap.limit_in(review_cap.limit_line(3, "stuck")), 3)

    def test_the_limit_line_names_the_verdict_the_reviewer_ends_with(self):
        self.assertIn('metadata.verdict "stuck"', review_cap.limit_line(1, "stuck"))

    def test_the_task_argument_names_the_task_when_the_session_owns_none(self):
        payload = call(task="")
        payload["tool_input"]["task_id"] = "t_9"
        answer = review_cap.decide(payload, events=[no_go(1)], body="")
        self.assertIsNotNone(answer)
        self.assertIn("t_9", answer["message"])

    def test_other_tools_and_sessions_without_a_board_task_pass(self):
        self.assertFalse(refused(call(tool="kanban_complete"), [no_go(1), no_go(2)]))
        self.assertFalse(refused(call(task=""), [no_go(1), no_go(2)]))


class Main(unittest.TestCase):
    def test_a_board_that_cannot_be_read_lets_the_review_go_on(self):
        self.assertEqual(json.loads(review_cap.respond(call(), board=lambda task: None)), {})

    def test_a_refusal_is_printed_in_the_hook_wire_format(self):
        out = review_cap.respond(call(), board=lambda task: {"events": [no_go(1)], "task": {"body": ""}})
        self.assertEqual(json.loads(out)["action"], "block")

    def test_the_limit_comes_from_the_body_of_the_task_the_board_shows(self):
        shown = {"events": [no_go(1)], "task": {"body": review_cap.limit_line(2, "stuck")}}
        self.assertEqual(json.loads(review_cap.respond(call(), board=lambda task: shown)), {})


if __name__ == "__main__":
    unittest.main()
