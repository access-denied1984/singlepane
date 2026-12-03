"""The review limit as a role result: the reviewer completes its task with `verdict = escalate`, singlepane wakes the
orchestrator from that completion and applies its decision; no task is blocked, unblocked or reopened. Runs take their
roles from the project's preset (the helpers of test_kanban_run)."""
import dataclasses
import json
import re
import unittest
from pathlib import Path
from unittest import mock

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

    def test_the_fix_task_carries_the_roles_the_diff_the_card_and_the_languages(self):
        s = self.start()
        self.escalate()
        self.decide(fix=[1], accepted=[2, 3])
        create = self.calls()[-1]
        body = create[create.index("--body") + 1]
        repo = kanban_run.config.config_repo()
        self.assertIn("## Who does what", body)
        self.assertIn(f"- reviewer: reviewer, follow {repo / 'roles' / 'reviewer.md'}", body)
        self.assertIn(f"- worker: worker, follow {repo / 'roles' / 'worker.md'}", body)
        self.assertIn("## Languages", body)
        self.assertIn(f"git diff {s['base_sha']}...HEAD", body)
        self.assertIn(s["ref"], body)
        self.assertIn(s["title"], body)
        self.assertIn(s["worktree"], body)
        self.assertIn("t_1", body)                              # the card's full brief is the first board task

    def test_the_diff_of_a_new_task_starts_at_the_fixed_base_commit_when_the_base_branch_moved(self):
        s = self.start()
        (self.repo / "y.py").write_text("y = 1\\n")
        base.git(self.repo, "add", "y.py")
        base.git(self.repo, *base.ID, "commit", "-q", "-m", "another merge")
        self.escalate()
        self.decide(fix=[1], accepted=[2, 3])
        create = self.calls()[-1]
        body = create[create.index("--body") + 1]
        self.assertIn(f"git diff {s['base_sha']}...HEAD", body)
        self.assertNotIn(f"git diff {s['base']}...HEAD", body)

    def test_a_follow_up_of_the_project_check_carries_the_same_context(self):
        self.start()
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested", "metadata": {}}])
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        body = self.calls()[-1][self.calls()[-1].index("--body") + 1]
        self.assertIn("## Who does what", body)
        self.assertIn("## Languages", body)

    # ---- the decision and the wake meet in either order

    def test_the_wait_is_recorded_before_the_orchestrator_is_woken(self):
        self.start()
        self.board_set("t_1", "done", runs=escalation())
        seen = []

        def wake(run, findings):
            seen.append(kanban_run.load(self.state_dir, "nt-7")["review_limit"])

        kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append, open_pr=self.open_pr,
                           wake_review_limit=wake)
        self.assertEqual([(w["task"], w["decided"]) for w in seen], [("t_1", False)])

    def test_an_orchestrator_that_answers_during_the_wake_is_not_lost(self):
        self.start()
        self.board_set("t_1", "done", runs=escalation())

        def wake(run, findings):
            self.decide(accepted=[1, 2, 3])                     # the reply comes before the wake returns

        kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append, open_pr=self.open_pr,
                           wake_review_limit=wake)
        self.assertTrue(kanban_run.load(self.state_dir, "nt-7")["review_limit"]["decided"])
        self.wake = self.woken()
        self.assertEqual(self.deliver_waking(), "PR_OPEN")
        self.assertEqual(self.wakes, [])
        self.assertIn("- Accepted: " + FINDINGS[0], self.opened[0]["body"])

    def test_an_orchestrator_that_answers_during_the_wake_with_fix_now_keeps_its_new_task(self):
        self.start()
        self.board_set("t_1", "done", runs=escalation())

        def wake(run, findings):
            self.decide(fix=[1], accepted=[2, 3])

        kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append, open_pr=self.open_pr,
                           wake_review_limit=wake)
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["tasks"], s["phase"]), (["t_1", "t_2"], "RUNNING"))

    # ---- the wake carries everything the recipient needs

    def test_the_wake_names_the_command_and_says_the_task_is_done(self):
        from singlepane.core import blocked_hook
        sent = []
        run = {"id": "nt-7", "reviewer": "reviewer", "tasks": ["t_1"]}
        with mock.patch.object(blocked_hook, "post_wake", sent.append):
            blocked_hook.wake_review_limit(run, FINDINGS)
        extra = sent[0]["extra"]
        self.assertEqual((extra["kind"], extra["task_id"], extra["findings"]), ("review_limit", "t_1", FINDINGS))
        reason = extra["reason"]
        self.assertIn("singlepane kanban decide nt-7 --fix N --accepted N --separate N", reason)
        self.assertIn("done", reason)
        for word in ("unblock", "complete", "triage"):
            self.assertIn(f"do not {word}", reason.lower())
        for number, finding in enumerate(FINDINGS, 1):
            self.assertIn(f"{number}. {finding}", reason)

    def test_the_command_of_the_wake_is_accepted_by_the_command_line(self):
        from singlepane import cli
        from singlepane.core import blocked_hook
        sent = []
        with mock.patch.object(blocked_hook, "post_wake", sent.append):
            blocked_hook.wake_review_limit({"id": "nt-7", "reviewer": "r", "tasks": ["t_1"]}, FINDINGS)
        argv = ["kanban", "decide", "nt-7", "--fix", "1", "--accepted", "3", "--separate", "2"]
        self.assertIn("singlepane kanban decide nt-7", sent[0]["extra"]["reason"])
        seen = {}
        with mock.patch.object(cli.config, "load", return_value=mock.Mock(retro=None, tracker_plugins=())), \
                mock.patch.object(cli.tracker, "load_plugins"), mock.patch.object(cli, "notifier"), \
                mock.patch.object(cli, "run_kanban_command", lambda args, machine: seen.update(vars(args)) or 0):
            self.assertEqual(cli.main(argv), 0)
        self.assertEqual((seen["run"], seen["fix"], seen["accepted"], seen["separate"]), ("nt-7", "1", "3", "2"))

    def test_the_orchestrator_that_follows_its_installed_instruction_reaches_decide(self):
        """Event -> receiver -> decide: the wake is posted by the real wake function, the receiver's instruction is the
        orchestrator skill after the install step (from the old block text), and the command they name runs through
        the real command line against the run's state."""
        import shlex
        import tempfile
        from singlepane import cli
        from singlepane.core import blocked_hook, orchestrator_skill
        self.start()
        self.board_set("t_1", "done", runs=escalation())
        posted = []
        with mock.patch.object(blocked_hook, "post_wake", posted.append):
            kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                               open_pr=self.open_pr, wake_review_limit=blocked_hook.wake_review_limit)
        self.assertEqual(len(posted), 1)
        skill = Path(tempfile.mkdtemp(prefix="harness-skill-")) / "SKILL.md"
        skill.write_text("By `extra.kind`:\n- `review_limit`: the reviewer stopped; grant a round and unblock.\n"
                         "- `repeat`: the same block came back.\n")
        orchestrator_skill.sync(skill)
        instruction = skill.read_text()
        self.assertNotIn("grant a round and unblock", instruction)
        self.assertIn("singlepane kanban decide <run> --fix N --accepted N --separate N", instruction)
        wake = posted[0]["extra"]["reason"]
        self.assertIn("singlepane kanban decide nt-7 --fix N --accepted N --separate N", wake)
        argv = shlex.split("kanban decide nt-7 --fix 1 --accepted 2,3")
        machine = mock.Mock(retro=None, tracker_plugins=(), projects={"p": self.project})
        with mock.patch.object(cli.config, "load", return_value=machine), mock.patch.object(cli.tracker, "load_plugins"), \
                mock.patch.object(cli, "notifier", return_value=self.sent.append), \
                mock.patch.object(cli, "state_dir_of", return_value=self.state_dir), \
                mock.patch.object(cli, "tracker_for", return_value=self.tracker):
            self.assertEqual(cli.main(argv), 0)
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual(s["tasks"], ["t_1", "t_2"])
        self.assertTrue(s["review_limit"]["decided"])

    def test_a_task_that_reaches_the_limit_twice_is_never_blocked_or_in_triage(self):
        self.start()
        self.escalate("t_1")
        self.decide(fix=[1], accepted=[2, 3])
        self.escalate("t_2")                                    # the fix round hits the limit again, on its own task
        self.assertEqual(len(self.wakes), 2)
        s = self.decide(fix=[1, 2], accepted=[3])               # a new must defect: fix now again, a third task
        self.assertEqual(s["tasks"], ["t_1", "t_2", "t_3"])
        self.escalate("t_3")
        self.decide(accepted=[1, 2, 3])
        self.assertEqual(self.deliver_waking(), "PR_OPEN")
        statuses = {t: json.loads(self.board.read_text())[t]["task"]["status"] for t in ("t_1", "t_2", "t_3")}
        self.assertEqual(statuses, {"t_1": "done", "t_2": "done", "t_3": "done"})
        self.assertLessEqual(set(self.verbs()), {"create", "show"})   # no block, unblock or triage
        keys = [c[c.index("--idempotency-key") + 1] for c in self.calls() if c[:2] == ["kanban", "create"]]
        self.assertEqual(len(set(keys)), len(keys))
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

    def test_the_pool_rules_of_the_projects_roles_reach_the_choice_of_profiles(self):
        from singlepane import cli
        project = self.project_with({
            "worker": {"brief": "roles/worker.md", "verdicts": ["done"]},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker", "verdicts": ["go", "no_go", "escalate"],
                         "on": {"go": "next", "no_go": "worker"}, "pool_rule": "least_busy"}})
        machine = mock.Mock(pools={}, limits=None, review_other_account="prefer", projects={})
        args = mock.Mock(worker="w", reviewer="r")
        with mock.patch.object(cli.assign, "pick_pair", return_value=("w", "r")) as pick:
            cli.pick_pair(machine, args, project)
            cli.pick_pair(machine, args, self.project)
        self.assertEqual(pick.call_args_list[0].kwargs["reviewer_rule"], "least_busy")
        self.assertEqual(pick.call_args_list[1].kwargs["reviewer_rule"], "other_account")     # the default preset

    ARCHITECT = {"brief": "roles/architect.md", "trigger": "split", "verdicts": ["done", "no_go"],
                 "on": {"no_go": "worker"}}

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
            "worker": {"brief": "roles/builder.md", "verdicts": ["done", "split"]},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker", "verdicts": ["go", "no_go", "escalate"],
                         "on": {"go": "next", "no_go": "worker"}, "round_limit": 3}, "architect": self.ARCHITECT})
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")
        body = self.calls()[0][self.calls()[0].index("--body") + 1]
        self.assertIn("roles/builder.md", body)
        self.assertNotIn("roles/worker.md", body)
        self.assertIn(review_cap.limit_line(3), body)
        self.assertEqual(review_cap.limit_in(body), 3)

    def test_a_brief_the_config_repository_lacks_is_the_shipped_default_of_that_file_name(self):
        self.project = self.project_with({
            "worker": {"brief": "elsewhere/worker.md", "verdicts": ["done", "split"]},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker", "verdicts": ["go", "no_go", "escalate"],
                         "on": {"go": "next", "no_go": "worker"}}, "architect": self.ARCHITECT})
        worker = kanban_run.run_roles(self.project)[0]
        self.assertEqual(kanban_run.brief_file(worker), role_data.BRIEFS / "worker.md")

    def test_a_preset_without_a_reviewer_is_refused_for_a_card_run(self):
        self.project = self.project_with({"worker": {"brief": "roles/worker.md", "verdicts": ["done"]}})
        with self.assertRaisesRegex(kanban_run.KanbanError, "reviewer"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")

    def test_a_preset_whose_worker_cannot_split_is_refused_for_a_card_run(self):
        self.project = self.project_with({
            "worker": {"brief": "roles/worker.md", "verdicts": ["done"]},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker", "verdicts": ["go", "no_go", "escalate"],
                         "on": {"go": "next", "no_go": "worker"}}})
        with self.assertRaisesRegex(kanban_run.KanbanError, "split"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")

    def test_a_preset_whose_reviewer_cannot_escalate_is_refused_for_a_card_run(self):
        self.project = self.project_with({
            "worker": {"brief": "roles/worker.md", "verdicts": ["done"]},
            "reviewer": {"brief": "roles/reviewer.md", "after": "worker", "verdicts": ["go", "no_go"],
                         "on": {"go": "next", "no_go": "worker"}}})
        with self.assertRaisesRegex(kanban_run.KanbanError, "escalate"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")
        self.assertFalse(self.log.exists())                     # nothing was created on the board

    def test_a_follow_up_task_of_the_project_check_carries_the_round_limit(self):
        self.start()
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested", "metadata": {}}])
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        body = self.calls()[-1][self.calls()[-1].index("--body") + 1]
        self.assertIn(review_cap.limit_line(1), body)


if __name__ == "__main__":
    unittest.main()
