#!/usr/bin/env python3
"""The shell hook a worker's `kanban_task_blocked` fires: wake the orchestrator at once, with the kind of block."""
import hashlib
import hmac
import json
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import blocked_hook  # noqa: E402

PAYLOAD = {"hook_event_name": "kanban_task_blocked", "profile": "codex",
           "extra": {"task_id": "t_1", "board": None, "assignee": "codex", "run_id": 7, "reason": "which contract?"}}


def event(recurrences, reason="which contract?"):
    return {"kind": "blocked", "payload": {"reason": reason, "recurrences": recurrences}}


class Decide(unittest.TestCase):
    def test_a_first_block_wakes_the_orchestrator(self):
        action = blocked_hook.decide(PAYLOAD, [event(1)], notified=0)
        self.assertEqual(action["do"], "wake")
        self.assertEqual(action["body"]["event_type"], "kanban_task_blocked")
        self.assertEqual(action["body"]["extra"]["task_id"], "t_1")

    def test_a_repeated_block_wakes_the_orchestrator_marked_as_a_repeat_so_it_does_not_unblock_again(self):
        action = blocked_hook.decide(PAYLOAD, [event(1), event(2)], notified=0)
        self.assertEqual(action["do"], "wake")
        self.assertEqual(action["body"]["extra"]["kind"], "repeat")
        self.assertEqual(action["recurrences"], 2)

    def test_a_repeat_wakes_the_orchestrator_once_per_recurrence_count(self):
        self.assertEqual(blocked_hook.decide(PAYLOAD, [event(2)], notified=2)["do"], "none")
        self.assertEqual(blocked_hook.decide(PAYLOAD, [event(3)], notified=2)["body"]["extra"]["kind"], "repeat")

    def test_no_raw_text_goes_to_the_owner_from_the_hook(self):
        for events, seen in (([event(1)], 0), ([event(2)], 0), ([event(5)], 1)):
            self.assertNotEqual(blocked_hook.decide(PAYLOAD, events, notified=seen)["do"], "owner")

    def test_a_block_the_owner_made_wakes_nobody(self):
        payload = json.loads(json.dumps(PAYLOAD))
        payload["extra"]["reason"] = "Stopped by the owner: loop"
        self.assertEqual(blocked_hook.decide(payload, [event(1, "Stopped by the owner: loop")], notified=0)["do"], "none")

    def test_a_block_that_names_the_review_limit_is_a_plain_question_not_a_review_limit(self):
        payload = json.loads(json.dumps(PAYLOAD))
        payload["extra"]["reason"] = "Review limit: 1 round. Open: claim.ts:40 race (separate card)"
        action = blocked_hook.decide(payload, [event(1, payload["extra"]["reason"])], notified=0)
        self.assertEqual(action["body"]["extra"]["kind"], "question")

    def test_the_review_limit_wakes_the_orchestrator_from_the_reviewers_completion(self):
        sent = []
        run = {"id": "nt-7", "worker": "claude-work", "reviewer": "codex", "tasks": ["t_1", "t_2"]}
        with mock.patch.object(blocked_hook, "post_wake", sent.append):
            blocked_hook.wake_review_limit(run, ["claim.ts:40 race (separate card)", "a.py:3 leak (fix now)"])
        extra = sent[0]["extra"]
        self.assertEqual((sent[0]["event_type"], extra["kind"], extra["task_id"]), ("kanban_task_blocked", "review_limit", "t_2"))
        self.assertEqual((extra["assignee"], extra["run_id"]), ("codex", "nt-7"))
        self.assertEqual(extra["findings"], ["claim.ts:40 race (separate card)", "a.py:3 leak (fix now)"])
        self.assertIn("singlepane kanban decide nt-7", extra["reason"])

    def test_a_first_block_is_a_plain_question(self):
        self.assertEqual(blocked_hook.decide(PAYLOAD, [event(1)], notified=0)["body"]["extra"]["kind"], "question")

    def test_a_session_without_a_board_task_is_ignored(self):
        self.assertEqual(blocked_hook.decide({"hook_event_name": "kanban_task_blocked", "extra": {}}, [], 0)["do"], "none")

    def test_other_events_are_ignored(self):
        self.assertEqual(blocked_hook.decide({"hook_event_name": "pre_llm_call", "extra": {"task_id": "t_1"}}, [], 0)["do"],
                         "none")


class Sign(unittest.TestCase):
    def test_the_signature_is_the_github_one_over_the_raw_body(self):
        body = b'{"a": 1}'
        headers = blocked_hook.signed_headers(body, "s3cret")
        expected = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-Hub-Signature-256"], expected)
        self.assertEqual(headers["Content-Type"], "application/json")


class Notified(unittest.TestCase):
    def test_the_count_survives_between_runs_and_is_per_task(self, ):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.assertEqual(blocked_hook.notified(state, "t_1"), 0)
            blocked_hook.remember(state, "t_1", 2)
            self.assertEqual(blocked_hook.notified(state, "t_1"), 2)
            self.assertEqual(blocked_hook.notified(state, "t_2"), 0)


if __name__ == "__main__":
    unittest.main()
