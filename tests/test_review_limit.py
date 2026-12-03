"""The review limit as a role result: the reviewer completes its task with `verdict = escalate`, singlepane wakes the
orchestrator from that completion and applies its decision; no task is blocked, unblocked or reopened. Runs take their
roles from the project's preset (the helpers of test_kanban_run)."""
import dataclasses
import json
import unittest
from pathlib import Path

import test_kanban_run as base
from singlepane.core import kanban_run, review_cap
from singlepane.settings import roles as role_data

PR_TEXT = "## What changed\n- X is cached now.\n\n## Checks\n- Tests passed."
FINDINGS = ["x.py:1 the cache is never invalidated (fix now)", "x.py:9 a second race (separate card)",
            "x.py:20 naming (accepted)"]


def escalation(findings=FINDINGS, profile="reviewer"):
    return [{"profile": profile, "outcome": "completed", "metadata": {"verdict": "escalate", "findings": list(findings)}}]


class ReviewLimit(unittest.TestCase):
    calls = base.KanbanRun.calls
    board_set = base.KanbanRun.board_set
    work = base.KanbanRun.work
    open_pr = base.KanbanRun.open_pr
    deliver = base.KanbanRun.deliver
    setUp = base.KanbanRun.setUp

    def start(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        return s

    def woken(self):
        sent = self.wakes = getattr(self, "wakes", [])
        return lambda run, findings: sent.append((run["id"], run["tasks"][-1], list(findings)))

    def deliver_waking(self):
        return kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                                  open_pr=self.open_pr, wake_review_limit=self.wake)

    def decide(self, **decisions):
        return kanban_run.decide_review_limit(self.project, self.state_dir, "nt-7", **decisions)

    def verbs(self):
        return [call[1] for call in self.calls()]

    def escalate(self, task="t_1"):
        self.board_set(task, "done", runs=escalation())
        self.wake = self.woken()
        return self.deliver_waking()

    # ---- the reviewer's escalation

    def test_an_escalating_reviewer_wakes_the_orchestrator_and_no_pr_is_opened(self):
        self.start()
        self.assertEqual(self.escalate(), "RUNNING")
        self.assertEqual(self.wakes, [("nt-7", "t_1", FINDINGS)])
        self.assertEqual(self.opened, [])
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual(s["step"]["name"], "review_limit")
        self.assertEqual(s["review_limit"]["findings"], FINDINGS)

    def test_the_orchestrator_is_woken_once_per_escalation(self):
        self.start()
        self.escalate()
        self.deliver_waking()
        self.assertEqual(len(self.wakes), 1)

    def test_a_failed_wake_is_tried_again_by_the_next_pass(self):
        self.start()
        self.board_set("t_1", "done", runs=escalation())
        self.wake = lambda run, findings: (_ for _ in ()).throw(OSError("gateway down"))
        with self.assertRaises(OSError):
            self.deliver_waking()
        self.wake = self.woken()
        self.deliver_waking()
        self.assertEqual(len(self.wakes), 1)

    def test_a_go_with_no_verdict_still_delivers(self):
        s = self.start()
        self.board_set("t_1", "done", runs=[{"profile": "reviewer", "outcome": "completed",
                                              "metadata": {"approved_commit": "a" * 40}}])
        self.wake = self.woken()
        self.assertEqual(self.deliver_waking(), "PR_OPEN")
        self.assertEqual(self.wakes, [])

    def test_the_escalation_of_another_profile_is_not_the_reviewers(self):
        self.start()
        self.board_set("t_1", "done", runs=[
            {"profile": "worker", "outcome": "review_requested", "metadata": {"pr_text": PR_TEXT}},
            {"profile": "worker", "outcome": "completed", "metadata": {"verdict": "escalate", "findings": ["x"]}}])
        self.wake = self.woken()
        self.assertEqual(self.deliver_waking(), "PR_OPEN")

    def test_findings_default_to_the_summary_when_the_reviewer_listed_none(self):
        self.start()
        self.board_set("t_1", "done", runs=[{"profile": "reviewer", "outcome": "completed", "summary": "Two races left.",
                                              "metadata": {"verdict": "escalate"}}])
        self.wake = self.woken()
        self.deliver_waking()
        self.assertEqual(self.wakes[0][2], ["Two races left."])

    # ---- the orchestrator's decision

    def test_fix_now_makes_a_new_worker_task_with_the_findings(self):
        self.start()
        self.escalate()
        s = self.decide(fix=[1], accepted=[3], separate=[2])
        self.assertEqual((s["phase"], s["tasks"]), ("RUNNING", ["t_1", "t_2"]))
        create = self.calls()[-1]
        self.assertEqual(create[:2], ["kanban", "create"])
        self.assertEqual(create[create.index("--assignee") + 1], "worker")
        self.assertEqual(create[create.index("--parent") + 1], "t_1")
        body = create[create.index("--body") + 1]
        self.assertIn(FINDINGS[0], body)
        self.assertNotIn(FINDINGS[1], body)
        self.assertIn('reviewer "reviewer"', body)
        self.assertIn("Review round limit: 1", body)
        self.assertEqual(s["attempts"][-1]["role"], "worker")
        self.assertEqual(s["attempts"][-1]["board_task"], "t_2")
        self.assertEqual([x["decision"] for x in s["limitations"]], ["separate card", "accepted"])
        self.assertTrue(s["review_limit"]["decided"])

    def test_no_task_is_blocked_unblocked_or_reopened_to_carry_a_decision(self):
        self.start()
        self.escalate()
        self.decide(fix=[1], accepted=[2, 3])
        self.assertLessEqual(set(self.verbs()), {"create", "show"})   # no block, unblock or triage

    def test_an_accepted_limit_lets_delivery_go_on_with_the_limitations_in_the_pr_notes(self):
        self.start()
        self.escalate()
        s = self.decide(accepted=[1, 3], separate=[2])
        self.assertEqual(s["tasks"], ["t_1"])
        self.assertEqual(self.deliver_waking(), "PR_OPEN")
        body = self.opened[0]["body"]
        self.assertIn("## Notes", body)
        self.assertIn("- Accepted: " + FINDINGS[0], body)
        self.assertIn("- Separate card: " + FINDINGS[1], body)
        self.assertEqual(self.wakes, [("nt-7", "t_1", FINDINGS)])        # not woken again by the same escalation

    def test_a_pr_without_limitations_has_no_notes(self):
        self.start()
        self.board_set("t_1", "done")
        self.deliver()
        self.assertNotIn("## Notes", self.opened[0]["body"])

    def test_a_task_that_reaches_the_limit_twice_is_never_blocked_or_in_triage(self):
        self.start()
        self.escalate("t_1")
        self.decide(fix=[1], accepted=[2, 3])
        self.escalate("t_2")                                    # the fix round hits the limit again, on its own task
        self.assertEqual(len(self.wakes), 2)
        self.assertRaisesRegex(kanban_run.KanbanError, "fix now", self.decide, fix=[1], accepted=[2, 3])
        self.decide(accepted=[1, 2, 3])
        self.assertEqual(self.deliver_waking(), "PR_OPEN")
        statuses = {t: json.loads(self.board.read_text())[t]["task"]["status"] for t in ("t_1", "t_2")}
        self.assertEqual(statuses, {"t_1": "done", "t_2": "done"})
        self.assertLessEqual(set(self.verbs()), {"create", "show"})   # no block, unblock or triage         # no block, no unblock, no triage
        self.assertEqual(len(self.opened), 1)

    def test_every_finding_needs_a_decision(self):
        self.start()
        self.escalate()
        with self.assertRaisesRegex(kanban_run.KanbanError, "finding 3"):
            self.decide(fix=[1], accepted=[2])
        with self.assertRaisesRegex(kanban_run.KanbanError, "finding 4"):
            self.decide(fix=[1, 4], accepted=[2, 3])
        with self.assertRaisesRegex(kanban_run.KanbanError, "twice"):
            self.decide(fix=[1, 2], accepted=[2, 3])
        self.assertLessEqual(set(self.verbs()), {"create", "show"})   # no block, unblock or triage
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["tasks"], ["t_1"])

    def test_a_decision_with_no_escalation_waiting_is_refused(self):
        self.start()
        with self.assertRaisesRegex(kanban_run.KanbanError, "no review limit"):
            self.decide(accepted=[1])
        self.escalate()
        self.decide(accepted=[1, 2, 3])
        with self.assertRaisesRegex(kanban_run.KanbanError, "no review limit"):
            self.decide(accepted=[1, 2, 3])

    # ---- the roles of the project

    def project_with(self, preset):
        graph = role_data.parse_presets({"lean": preset})["lean"]
        return dataclasses.replace(self.project, role_preset="lean", roles=graph)

    def test_the_default_preset_reproduces_todays_worker_and_reviewer_run(self):
        self.assertEqual(self.project.role_preset, "default")
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="claude-work", reviewer="codex")
        create = self.calls()[0]
        body = create[create.index("--body") + 1]
        repo = kanban_run.config.config_repo()
        self.assertIn(f"- claude-work: worker, follow {repo / 'roles' / 'worker.md'}, its section "
                      "\"On the Hermes Kanban board\" included.", body)
        self.assertIn(f"- codex: reviewer, follow {repo / 'roles' / 'reviewer.md'}, its section "
                      "\"On the Hermes Kanban board\" included.", body)
        self.assertIn(review_cap.limit_line(1), body)
        self.assertEqual(role_data.shipped()["default"].role("reviewer").round_limit, review_cap.ROUNDS)

    def test_the_briefs_and_the_round_limit_come_from_the_projects_roles(self):
        self.project = self.project_with({
            "worker": {"brief": "roles/builder.md", "verdicts": ["done"]},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker", "verdicts": ["go", "no_go", "escalate"],
                         "on": {"go": "next", "no_go": "worker"}, "round_limit": 3}})
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")
        body = self.calls()[0][self.calls()[0].index("--body") + 1]
        self.assertIn("roles/builder.md", body)
        self.assertNotIn("roles/worker.md", body)
        self.assertIn(review_cap.limit_line(3), body)
        self.assertEqual(review_cap.limit_in(body), 3)

    def test_a_brief_the_config_repository_lacks_is_the_shipped_default_of_that_file_name(self):
        self.project = self.project_with({
            "worker": {"brief": "elsewhere/worker.md", "verdicts": ["done"]},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker", "verdicts": ["go", "no_go"],
                         "on": {"go": "next", "no_go": "worker"}}})
        worker = kanban_run.run_roles(self.project)[0]
        self.assertEqual(kanban_run.brief_file(worker), role_data.BRIEFS / "worker.md")

    def test_a_preset_without_a_reviewer_is_refused_for_a_card_run(self):
        self.project = self.project_with({"worker": {"brief": "roles/worker.md", "verdicts": ["done"]}})
        with self.assertRaisesRegex(kanban_run.KanbanError, "reviewer"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")

    def test_a_follow_up_task_of_the_project_check_carries_the_round_limit(self):
        self.start()
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested", "metadata": {}}])
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        body = self.calls()[-1][self.calls()[-1].index("--body") + 1]
        self.assertIn(review_cap.limit_line(1), body)


if __name__ == "__main__":
    unittest.main()
