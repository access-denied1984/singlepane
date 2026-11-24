#!/usr/bin/env python3
"""The shell hook before `kanban_request_changes`: the review round limit is held by code, not by the role text."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.core import review_cap  # noqa: E402


def call(task="t_1", tool="kanban_request_changes"):
    return {"hook_event_name": "pre_tool_call", "tool_name": tool, "tool_input": {"reason": "NO_GO: x"},
            "profile": "codex", "extra": {"kanban_task_id": task}}


def no_go(at):
    return {"kind": "changes_requested", "created_at": at, "payload": {"reason": "NO_GO"}}


def comment(at, body):
    return {"author": "default", "body": body, "created_at": at}


def refused(payload, events, comments=()):
    answer = review_cap.decide(payload, events=list(events), comments=list(comments))
    return answer is not None and answer["action"] == "block"


GRANT = comment(20, "Decision: one more round for the claim race in claim.ts:40")


class Decide(unittest.TestCase):
    def test_the_first_round_of_changes_goes_back_to_the_worker(self):
        self.assertFalse(refused(call(), []))

    def test_the_second_round_is_refused_and_the_reviewer_is_told_how_to_stop(self):
        answer = review_cap.decide(call(), events=[no_go(10)], comments=[])
        self.assertIsNotNone(answer)
        self.assertEqual(answer["action"], "block")
        self.assertIn("kanban_block", answer["message"])
        self.assertIn(review_cap.LIMIT_REASON, answer["message"])

    def test_an_unblock_by_an_agent_does_not_reset_the_count(self):
        events = [no_go(10), {"kind": "blocked", "created_at": 11}, {"kind": "unblocked", "created_at": 12}]
        self.assertTrue(refused(call(), events))

    def test_a_decision_grants_exactly_one_more_round(self):
        self.assertFalse(refused(call(), [no_go(10)], [GRANT]))
        self.assertTrue(refused(call(), [no_go(10), no_go(25)], [GRANT]))

    def test_a_second_grant_does_not_reopen_the_limit(self):
        second = comment(30, "Decision: one more round, again")
        self.assertTrue(refused(call(), [no_go(10), no_go(25)], [GRANT, second]))

    def test_any_other_comment_does_not_grant_a_round(self):
        self.assertTrue(refused(call(), [no_go(10)], [comment(20, "please review again")]))

    def test_the_task_argument_names_the_task_when_the_session_owns_none(self):
        payload = call(task="")
        payload["tool_input"]["task_id"] = "t_9"
        answer = review_cap.decide(payload, events=[no_go(1)], comments=[])
        self.assertIsNotNone(answer)
        self.assertIn("t_9", answer["message"])

    def test_other_tools_and_sessions_without_a_board_task_pass(self):
        self.assertFalse(refused(call(tool="kanban_complete"), [no_go(1), no_go(2)]))
        self.assertFalse(refused(call(task=""), [no_go(1), no_go(2)]))


class Main(unittest.TestCase):
    def test_a_board_that_cannot_be_read_lets_the_review_go_on(self):
        self.assertEqual(json.loads(review_cap.respond(call(), board=lambda task: None)), {})

    def test_a_refusal_is_printed_in_the_hook_wire_format(self):
        out = review_cap.respond(call(), board=lambda task: {"events": [no_go(1)], "comments": []})
        self.assertEqual(json.loads(out)["action"], "block")


if __name__ == "__main__":
    unittest.main()
