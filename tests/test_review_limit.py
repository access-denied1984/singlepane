"""The review limit and every other verdict as a route of the workflow: a role finishes its board task with a
`metadata.verdict`, the run follows the role's `on` table, and a `route` role (the orchestrator of `default`) runs on a
board task of its own. No task is blocked, unblocked or reopened. Runs take their roles from the project's preset (the
helpers of test_kanban_run)."""
import dataclasses
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_kanban_run as base
from singlepane.core import items, kanban_run, review_cap
from singlepane.settings import roles as role_data

PR_TEXT = "## What changed\n- X is cached now.\n\n## Checks\n- Tests passed."
CARD = {"op": "create", "title": "NT-8 The rest", "body": "## Goal\nThe rest."}
FINDINGS = ["x.py:1 the cache is never invalidated", "x.py:9 a second race", "x.py:20 naming"]


def completed(profile, verdict, findings=None, summary="", **more):
    metadata = {"verdict": verdict, **({"findings": list(findings)} if findings is not None else {}), **more}
    return {"profile": profile, "outcome": "completed", "summary": summary, "metadata": metadata}


class Routes(unittest.TestCase):
    calls = base.KanbanRun.calls
    board_set = base.KanbanRun.board_set
    work = base.KanbanRun.work
    open_pr = base.KanbanRun.open_pr
    setUp = base.KanbanRun.setUp

    def start(self):
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        return s

    def pick(self, taken, role=None):
        self.picked = getattr(self, "picked", []) + [(set(taken), role)]
        return "boss"

    def deliver(self, pick="default", **more):
        return kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                                  open_pr=self.open_pr, pick=self.pick if pick == "default" else pick, **more)

    def verbs(self):
        return [call[1] for call in self.calls()]

    def creates(self):
        return [c for c in self.calls() if c[:2] == ["kanban", "create"]]

    def body(self, create):
        return create[create.index("--body") + 1]

    def escalate(self, task="t_1", findings=FINDINGS):
        self.board_set(task, "done", runs=[completed("reviewer", "escalate", findings)])
        return self.deliver()

    def orchestrator(self, task, verdict, **more):
        self.board_set(task, "done", runs=[completed("boss", verdict, summary="Decided.", **more)])
        return self.deliver()

    def state(self):
        return kanban_run.load(self.state_dir, "nt-7")

    def owner_items(self):
        return json.loads(items.Store(self.state_dir).path("run:nt-7").read_text())

    # ---- the reviewer's escalation reaches the orchestrator as a board task of its own

    def test_a_reviewer_at_the_limit_twice_reaches_the_orchestrator_twice_and_nothing_is_blocked(self):
        self.start()
        self.assertEqual(self.escalate("t_1"), "RUNNING")                  # the orchestrator's task is t_2
        self.assertEqual(self.orchestrator("t_2", "fix_now"), "RUNNING")  # a new worker task, t_3
        self.assertEqual(self.escalate("t_3"), "RUNNING")                  # the second escalation: t_4
        self.assertEqual(self.orchestrator("t_4", "accept"), "PR_OPEN")
        assigned = [c[c.index("--assignee") + 1] for c in self.creates()]
        self.assertEqual(assigned, ["worker", "boss", "worker", "boss"])
        self.assertLessEqual(set(self.verbs()), {"create", "show"})        # no block, unblock or triage
        statuses = {t: json.loads(self.board.read_text())[t]["task"]["status"] for t in ("t_1", "t_2", "t_3", "t_4")}
        self.assertEqual(set(statuses.values()), {"done", "ready"} - {"ready"} | {"done"})
        keys = [c[c.index("--idempotency-key") + 1] for c in self.creates()]
        self.assertEqual(len(set(keys)), len(keys))
        self.assertEqual(len(self.opened), 1)

    def test_the_orchestrators_task_carries_the_run_the_previous_result_and_its_findings(self):
        s = self.start()
        self.assertEqual(self.escalate(), "RUNNING")
        create = self.creates()[-1]
        body = self.body(create)
        self.assertEqual(create[create.index("--assignee") + 1], "boss")
        self.assertEqual(create[create.index("--workspace") + 1], f"dir:{s['worktree']}")
        self.assertEqual(self.picked, [(set(), "orchestrator")])         # pool_rule least_busy: nobody is excluded
        orchestrator = self.project.roles.role("orchestrator")
        self.assertIn(f"- boss: orchestrator, follow {kanban_run.brief_file(orchestrator)}", body)
        self.assertIn(s["ref"], body)
        self.assertIn(s["worktree"], body)
        self.assertIn("t_1", body)
        self.assertIn("verdict `escalate`", body)
        for number, finding in enumerate(FINDINGS, 1):
            self.assertIn(f"{number}. {finding}", body)
        for verdict in ("fix_now", "accept", "separate_card", "ask_owner"):
            self.assertIn(f"`{verdict}`", body)
        self.assertIn("Never block the task", body)
        self.assertEqual(self.opened, [])
        run = self.state()
        self.assertEqual(run["route_wait"]["task"], "t_2")
        self.assertEqual(run["attempts"][-1]["role"], "orchestrator")

    def test_the_orchestrator_is_started_once_per_escalation(self):
        self.start()
        self.escalate()
        self.deliver()
        self.deliver()
        self.assertEqual(len([c for c in self.creates() if "boss" in c]), 1)

    def test_a_pass_while_the_orchestrator_works_waits(self):
        self.start()
        self.escalate()
        self.board_set("t_2", "running")
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.opened, [])

    def test_a_go_with_no_verdict_still_delivers(self):
        self.start()
        self.board_set("t_1", "done", runs=[{"profile": "reviewer", "outcome": "completed",
                                              "metadata": {"approved_commit": "a" * 40}}])
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertEqual(self.picked if hasattr(self, "picked") else [], [])

    def test_a_go_verdict_follows_its_route_to_delivery(self):
        self.start()
        self.board_set("t_1", "done", runs=[completed("reviewer", "go", summary="Fine.")])
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertNotIn("create", self.verbs()[1:])

    def test_a_verdict_that_is_not_the_roles_own_is_a_failed_attempt_of_that_role_not_a_delivery(self):
        self.start()
        self.board_set("t_1", "done", runs=[
            {"profile": "worker", "outcome": "review_requested", "metadata": {"pr_text": PR_TEXT}},
            completed("worker", "escalate", ["x"])])
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.opened, [])
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "worker")         # the worker is asked again

    def test_findings_default_to_the_summary_when_the_reviewer_listed_none(self):
        self.start()
        self.board_set("t_1", "done", runs=[completed("reviewer", "escalate", summary="Two races left.")])
        self.deliver()
        self.assertIn("1. Two races left.", self.body(self.creates()[-1]))

    # ---- the orchestrator's verdicts

    def test_fix_now_makes_a_new_worker_task_with_the_findings_it_names(self):
        self.start()
        self.escalate()
        self.assertEqual(self.orchestrator("t_2", "fix_now", route_findings=[1]), "RUNNING")
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "worker")
        self.assertEqual(create[create.index("--parent") + 1], "t_1")
        body = self.body(create)
        self.assertIn(FINDINGS[0], body)
        self.assertNotIn(FINDINGS[1], body)
        self.assertIn('reviewer "reviewer"', body)
        self.assertIn("Review round limit: 1", body)
        s = self.state()
        self.assertEqual((s["phase"], s["tasks"]), ("RUNNING", ["t_1", "t_3"]))
        self.assertEqual(s["attempts"][-1]["role"], "worker")
        self.assertEqual([x["finding"] for x in s["limitations"]], FINDINGS[1:])

    def test_fix_now_without_route_findings_sends_every_finding(self):
        self.start()
        self.escalate()
        self.orchestrator("t_2", "fix_now")
        body = self.body(self.creates()[-1])
        for finding in FINDINGS:
            self.assertIn(finding, body)

    def test_the_fix_task_carries_the_roles_the_diff_the_card_and_the_languages(self):
        s = self.start()
        self.escalate()
        self.orchestrator("t_2", "fix_now")
        body = self.body(self.creates()[-1])
        repo = kanban_run.config.config_repo()
        self.assertIn("## Who does what", body)
        self.assertIn(f"- reviewer: reviewer, follow {repo / 'roles' / 'reviewer.md'}", body)
        self.assertIn(f"- worker: worker, follow {repo / 'roles' / 'worker.md'}", body)
        self.assertIn("## Languages", body)
        self.assertIn(f"git diff {s['base_sha']}...HEAD", body)

    def test_accept_and_separate_card_go_on_to_the_pr_with_the_findings_in_its_notes(self):
        self.start()
        self.tracker.create = lambda *args, **kwargs: 21        # `separate_card` carries the card it separates
        self.escalate()
        self.assertEqual(self.orchestrator("t_2", "separate_card", card_edits=[CARD]), "PR_OPEN")
        notes = self.opened[0]["body"]
        for finding in FINDINGS:
            self.assertIn(f"- Separate card: {finding}", notes)

    def test_accept_goes_on_to_delivery(self):
        self.start()
        self.escalate()
        self.assertEqual(self.orchestrator("t_2", "accept"), "PR_OPEN")
        self.assertIn(f"- Accept: {FINDINGS[0]}", self.opened[0]["body"])
        self.assertEqual(self.state()["route_wait"], None)

    def test_ask_owner_makes_an_item_and_the_task_stays_completed(self):
        self.start()
        self.escalate()
        self.assertEqual(self.orchestrator("t_2", "ask_owner"), "WAITING_OWNER")
        stored = self.owner_items()
        text = json.dumps(stored, ensure_ascii=False)
        self.assertIn("orchestrator", text)
        self.assertIn("ask_owner", text)
        self.assertEqual(self.opened, [])
        self.assertLessEqual(set(self.verbs()), {"create", "show"})
        self.assertEqual(json.loads(self.board.read_text())["t_2"]["task"]["status"], "done")

    def test_a_worker_that_asks_the_owner_ends_with_a_verdict_not_a_block(self):
        self.start()
        self.board_set("t_1", "done", runs=[completed("worker", "ask_owner", summary="Which API: v1 or v2?")])
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        self.assertIn("Which API", json.dumps(self.owner_items(), ensure_ascii=False))
        self.assertEqual(self.picked if hasattr(self, "picked") else [], [])
        self.assertLessEqual(set(self.verbs()), {"create", "show"})

    # ---- a result with no verdict of its role, and no profile to run a role

    def test_an_orchestrator_with_no_verdict_is_asked_again_then_the_owner(self):
        self.start()
        self.escalate()
        self.board_set("t_2", "done", runs=[{"profile": "boss", "outcome": "completed", "metadata": {}}])
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.creates()[-1][self.creates()[-1].index("--assignee") + 1], "boss")
        self.assertIn("Attempt 2", self.body(self.creates()[-1]))
        self.board_set("t_3", "done", runs=[{"profile": "boss", "outcome": "completed", "metadata": {"verdict": "maybe"}}])
        self.assertEqual(self.deliver(), "RUNNING")
        self.board_set("t_4", "done", runs=[{"profile": "boss", "outcome": "completed", "metadata": {}}])
        self.assertEqual(self.deliver(), "WAITING_OWNER")             # round_limit 3: the third failure goes on_limit
        self.assertLessEqual(set(self.verbs()), {"create", "show"})

    def test_no_profile_for_the_role_gives_the_owner_an_item(self):
        self.start()
        with mock.patch.object(kanban_run.alarms, "report"):
            self.assertEqual(self.escalate_with(lambda taken, role=None: (_ for _ in ()).throw(RuntimeError("no pool"))),
                             "WAITING_OWNER")
        self.assertIn("reviewer", json.dumps(self.owner_items(), ensure_ascii=False))

    def escalate_with(self, pick):
        self.board_set("t_1", "done", runs=[completed("reviewer", "escalate", FINDINGS)])
        return self.deliver(pick=pick)

    # ---- the workflow decides, not the code

    def project_with(self, preset):
        graph = role_data.parse_presets({"lean": preset})["lean"]
        return dataclasses.replace(self.project, role_preset="lean", roles=graph)

    def lean(self, **more):
        return {
            "author": {"brief": "roles/worker.md", "verdicts": [{"name": "written", "effect": "positive"}],
                       "on": {"written": "checker"}},
            "checker": {"brief": "roles/reviewer.md", "after": "author", "pool_rule": "other_account", "round_limit": 2,
                        "verdicts": [{"name": "fine", "effect": "positive"}, {"name": "stuck", "effect": "neutral"}],
                        "on": {"fine": "deliver", "stuck": "lead"}, "on_limit": "lead"},
            "lead": {"brief": "roles/orchestrator.md", "trigger": "route",
                     "verdicts": [{"name": "rework", "effect": "neutral"}, {"name": "ship", "effect": "positive"},
                                  {"name": "wait", "effect": "neutral"}],
                     "on": {"rework": "author", "ship": "deliver", "wait": "owner"}, **more}}

    def test_a_second_preset_with_other_role_names_and_verdicts_runs_end_to_end(self):
        self.project = self.project_with(self.lean())
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        self.work(s)
        self.board_set("t_1", "done", runs=[completed("c1", "stuck", ["y.py:2 a race"])])
        self.assertEqual(self.deliver(), "RUNNING")
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "boss")
        self.assertIn("follow", self.body(create))
        self.assertIn("lead", self.body(create))
        self.assertIn("`rework`", self.body(create))
        self.assertEqual(self.picked, [(set(), "lead")])
        self.board_set("t_2", "done", runs=[completed("boss", "rework", summary="Fix the race.")])
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.state()["tasks"], ["t_1", "t_3"])
        self.assertEqual(self.creates()[-1][self.creates()[-1].index("--assignee") + 1], "w1")
        self.board_set("t_3", "done", runs=[{"profile": "w1", "outcome": "review_requested", "metadata": {"pr_text": PR_TEXT}},
                                             completed("c1", "stuck", ["y.py:2 still racy"])])
        self.assertEqual(self.deliver(), "RUNNING")
        self.board_set("t_4", "done", runs=[completed("boss", "ship")])
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertLessEqual(set(self.verbs()), {"create", "show"})
        self.assertIn("- Ship: y.py:2 still racy", self.opened[0]["body"])

    def test_a_route_to_end_ends_the_run_without_a_delivery(self):
        self.project = self.project_with({**self.lean(), "lead": {**self.lean()["lead"], "on": {
            "rework": "author", "ship": "end", "wait": "owner"}}})
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        self.work(s)
        self.board_set("t_1", "done", runs=[completed("c1", "stuck", ["y.py:2 a race"])])
        self.deliver()
        self.board_set("t_2", "done", runs=[completed("boss", "ship")])
        self.assertEqual(self.deliver(), "DECLINED")
        self.assertEqual(self.opened, [])

    def test_the_reviewers_limit_verdict_is_the_first_neutral_one_of_its_role(self):
        self.project = self.project_with(self.lean())
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        self.assertIn(review_cap.limit_line(2, "stuck"), self.body(self.calls()[0]))

    def test_a_reviewer_with_no_neutral_verdict_is_refused_for_a_card_run(self):
        spec = self.lean()
        spec["checker"]["verdicts"] = [{"name": "fine", "effect": "positive"}, {"name": "bad", "effect": "negative"}]
        spec["checker"]["on"] = {"fine": "deliver", "bad": "author"}
        self.project = self.project_with(spec)
        with self.assertRaisesRegex(kanban_run.KanbanError, "neutral"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")
        self.assertFalse(self.log.exists())                     # nothing was created on the board

    def test_a_preset_without_a_reviewer_is_refused_for_a_card_run(self):
        self.project = self.project_with({"author": self.lean()["author"] | {"on": {"written": "deliver"}}})
        with self.assertRaisesRegex(kanban_run.KanbanError, "reviewer"):
            kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")

    # ---- the roles of the project reach the choice of profiles and the briefs

    def test_the_pool_rules_of_the_projects_roles_reach_the_choice_of_profiles(self):
        from singlepane import cli
        spec = self.lean()
        spec["checker"]["pool_rule"] = "least_busy"
        project = self.project_with(spec)
        machine = mock.Mock(pools={}, limits=None, review_other_account="prefer", projects={})
        args = mock.Mock(worker="w", reviewer="r")
        with mock.patch.object(cli.assign, "pick_pair", return_value=("w", "r")) as pick:
            cli.pick_pair(machine, args, project)
            cli.pick_pair(machine, args, self.project)
        self.assertEqual(pick.call_args_list[0].kwargs["reviewer_rule"], "least_busy")
        self.assertEqual(pick.call_args_list[1].kwargs["reviewer_rule"], "other_account")     # the default preset

    def test_the_default_preset_reproduces_todays_worker_and_reviewer_run(self):
        self.assertEqual(self.project.role_preset, "default")
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="claude-work", reviewer="codex")
        body = self.body(self.calls()[0])
        repo = kanban_run.config.config_repo()
        self.assertIn(f"- claude-work: worker, follow {repo / 'roles' / 'worker.md'}, its section "
                      "\"On the Hermes Kanban board\" included.", body)
        self.assertIn(f"- codex: reviewer, follow {repo / 'roles' / 'reviewer.md'}, its section "
                      "\"On the Hermes Kanban board\" included.", body)
        self.assertIn(review_cap.limit_line(1, "escalate"), body)
        self.assertEqual(role_data.shipped()["default"].role("reviewer").round_limit, review_cap.ROUNDS)

    def test_the_briefs_and_the_round_limit_come_from_the_projects_roles(self):
        spec = self.lean()
        spec["author"]["brief"] = "roles/builder.md"
        spec["checker"]["round_limit"] = 3
        self.project = self.project_with(spec)
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w", reviewer="r")
        body = self.body(self.calls()[0])
        self.assertIn("roles/builder.md", body)
        self.assertNotIn("roles/worker.md", body)
        self.assertEqual(review_cap.limit_in(body), 3)

    def test_a_brief_the_config_repository_lacks_is_the_shipped_default_of_that_file_name(self):
        spec = self.lean()
        spec["author"]["brief"] = "elsewhere/worker.md"
        self.project = self.project_with(spec)
        worker = kanban_run.run_roles(self.project)[0]
        self.assertEqual(kanban_run.brief_file(worker), role_data.BRIEFS / "worker.md")

    def test_a_follow_up_of_the_project_check_carries_the_same_context(self):
        self.start()
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "review_requested", "metadata": {}}])
        self.assertEqual(self.deliver(), "VERIFY_FIX")
        body = self.body(self.calls()[-1])
        self.assertIn("## Who does what", body)
        self.assertIn("## Languages", body)
        self.assertIn(review_cap.limit_line(1, "escalate"), body)

    # ---- a result with no verdict of a chain role is a failed attempt, not a delivery

    def handed(self, task, profile, verdict, findings=None, **more):
        """The task `task` as the real handoff leaves it: the writer's review request, then the reviewer's completion."""
        writer = {"c1": "w1"}.get(profile, "worker" if profile == "reviewer" else "w1")
        self.board_set(task, "done", runs=[
            {"profile": writer, "outcome": "review_requested", "metadata": {"pr_text": PR_TEXT}},
            completed(profile, verdict, findings, **more)])

    def lean_project(self, **more):
        self.project = self.project_with(self.lean(**more))
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        self.work(s)
        return s

    def test_a_reviewer_that_completes_with_no_verdict_or_an_unknown_one_is_not_a_go(self):
        for metadata in ({}, {"verdict": "maybe"}, {"findings": ["x.py:1 a race"]}):
            with self.subTest(metadata=metadata):
                self.setUp()
                self.start()
                self.board_set("t_1", "done", runs=[{"profile": "reviewer", "outcome": "completed",
                                                      "summary": "Looks fine to me.", "metadata": metadata}])
                self.assertEqual(self.deliver(), "RUNNING")                 # round_limit 1: on_limit, the orchestrator
                self.assertEqual(self.opened, [])
                create = self.creates()[-1]
                self.assertEqual(create[create.index("--assignee") + 1], "boss")
                self.assertIn("without a verdict", self.body(create))
                self.assertLessEqual(set(self.verbs()), {"create", "show"})

    def test_a_reviewer_with_rounds_left_is_asked_again_before_the_limit(self):
        self.lean_project()
        self.board_set("t_1", "done", runs=[{"profile": "w1", "outcome": "review_requested",
                                              "metadata": {"pr_text": PR_TEXT}},
                                             {"profile": "c1", "outcome": "completed", "metadata": {}}])
        self.assertEqual(self.deliver(), "RUNNING")
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "c1")
        self.assertIn("Attempt 2", self.body(create))
        self.assertEqual(self.state()["route_wait"]["role"], "checker")
        self.board_set("t_2", "done", runs=[completed("c1", "fine", summary="Fine.")])
        self.assertEqual(self.deliver(), "PR_OPEN")                          # the retried review's verdict follows its route

    def test_a_pending_route_to_a_role_the_graph_lacks_is_dropped_with_one_alarm_and_delivery_goes_on(self):
        s = self.start()
        kanban_run.write(self.state_dir, s, route_wait={"role": "qa", "task": "t_9", "source": "t_1", "origin": "t_1"})
        self.board_set("t_1", "done", runs=[completed("reviewer", "go", summary="Fine.")])
        reports = []
        with mock.patch.object(kanban_run.alarms, "report", reports.append):
            self.assertEqual(self.deliver(), "PR_OPEN")
            self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertEqual(len(reports), 1)
        self.assertIn("nt-7", reports[0])
        self.assertIn("qa", reports[0])
        self.assertIsNone(self.state()["route_wait"])
        self.assertEqual(len(self.opened), 1)

    def test_an_owed_route_to_a_role_the_graph_lacks_is_dropped_with_one_alarm_and_delivery_goes_on(self):
        s = self.start()
        kanban_run.write(self.state_dir, s, route={"role": "reviewer", "verdict": "go", "summary": ""},
                         route_start={"role": "qa", "source": "t_1", "findings": []})
        self.board_set("t_1", "done", runs=[completed("reviewer", "go", summary="Fine.")])
        reports = []
        with mock.patch.object(kanban_run.alarms, "report", reports.append):
            self.assertEqual(self.deliver(), "PR_OPEN")
            self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertEqual(len(reports), 1)
        self.assertIn("nt-7", reports[0])
        self.assertIn("qa", reports[0])
        self.assertIsNone(self.state().get("route_start"))
        self.assertEqual(len(self.opened), 1)

    def test_a_worker_that_completes_with_done_goes_to_the_reviewer_by_its_route(self):
        self.start()
        self.board_set("t_1", "done", runs=[completed("worker", "done", summary="Done.")])
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.opened, [])
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "reviewer")
        self.assertIn("reviewer", self.body(create))
        self.assertEqual(self.state()["route_wait"]["role"], "reviewer")

    def test_a_worker_that_completes_with_no_verdict_is_asked_again(self):
        self.start()
        self.board_set("t_1", "done", runs=[{"profile": "worker", "outcome": "completed", "metadata": {}}])
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.opened, [])
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "worker")
        self.assertEqual(self.state()["tasks"], ["t_1", "t_2"])

    def test_the_real_handoff_review_requested_then_the_reviewers_go_still_delivers(self):
        self.start()
        self.board_set("t_1", "done", runs=[
            {"profile": "worker", "outcome": "review_requested", "metadata": {"pr_text": PR_TEXT}},
            completed("reviewer", "go", summary="Fine.")])
        self.assertEqual(self.deliver(), "PR_OPEN")

    # ---- the chain's own next role runs, whatever it is called

    def three(self):
        spec = self.lean()
        spec["checker"]["on"] = {"fine": "publisher", "stuck": "lead"}
        spec["publisher"] = {"brief": "roles/qa.md", "after": "checker",
                             "verdicts": [{"name": "shipped", "effect": "positive"}, {"name": "held", "effect": "negative"}],
                             "on": {"shipped": "deliver", "held": "author"}}
        self.project = self.project_with(spec)
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        self.work(s)

    def test_a_verdict_that_leads_to_a_third_chain_role_starts_it_and_its_verdict_follows_its_route(self):
        self.three()
        self.handed("t_1", "c1", "fine", summary="Fine.")
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.opened, [])
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "boss")
        self.assertEqual(self.picked[-1][1], "publisher")
        self.assertEqual(self.state()["route_wait"]["role"], "publisher")
        self.board_set("t_2", "done", runs=[completed("boss", "shipped", summary="Shipped.")])
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertLessEqual(set(self.verbs()), {"create", "show"})

    def test_a_negative_verdict_of_the_third_role_goes_back_to_the_worker(self):
        self.three()
        self.handed("t_1", "c1", "fine")
        self.deliver()
        self.board_set("t_2", "done", runs=[completed("boss", "held", ["z.py:3 not ready"], summary="Held.")])
        self.assertEqual(self.deliver(), "RUNNING")
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "w1")
        self.assertIn("z.py:3 not ready", self.body(create))

    # ---- the chain task that led to a route is handled once

    def test_a_pass_that_waits_after_accept_does_not_start_the_orchestrator_again(self):
        self.start()
        self.escalate()
        self.board_set("t_2", "done", runs=[completed("boss", "accept", summary="Decided.")])
        wait = lambda *a, **k: "wait"
        self.assertEqual(self.deliver(gate=wait), "RUNNING")                 # the PR is not opened yet: the gate waits
        self.assertEqual(self.deliver(gate=wait), "RUNNING")
        self.assertEqual(self.deliver(), "PR_OPEN")
        assigned = [c[c.index("--assignee") + 1] for c in self.creates()]
        self.assertEqual(assigned, ["worker", "boss"])
        self.assertEqual(len(self.opened), 1)

    def test_a_pass_repeated_after_a_failure_of_the_delivery_does_not_route_again(self):
        self.start()
        self.escalate()
        self.board_set("t_2", "done", runs=[completed("boss", "accept", summary="Decided.")])

        def broken(**kw):
            raise OSError("forge is down")
        with self.assertRaises(OSError):
            kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append, open_pr=broken,
                               pick=self.pick)
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertEqual([c[c.index("--assignee") + 1] for c in self.creates()], ["worker", "boss"])

    # ---- the decision is on the reviewed head, so the merge condition sees it

    def head(self):
        return base.git(Path(self.state()["worktree"]), "rev-parse", "HEAD")

    def condition_of(self, **merge):
        from singlepane.settings import workflow
        document = workflow.build(project={"merge": {"approver": "run", "on_reset": "owner", **merge}}, project_name="p")
        self.project = dataclasses.replace(self.project, workflow=document)
        from singlepane.core import merge_condition
        return merge_condition.effective(self.project)

    def test_an_accept_is_stored_on_the_reviewed_head_and_meets_the_merge_condition(self):
        self.start()
        self.escalate()
        self.assertEqual(self.orchestrator("t_2", "accept"), "PR_OPEN")
        head = self.head()
        self.assertIn(("orchestrator", "accept", head),
                      [(d["role"], d["verdict"], d["head"]) for d in self.state()["decisions"]])
        flow = self.condition_of(requires=[["orchestrator:accept"]])
        info = {"headRefOid": head, "baseRefName": "master", "reviewDecision": "", "reviews": []}
        self.assertTrue(kanban_run.pr_approved(self.project, self.state_dir, self.state(), info, flow, pick=self.pick))

    def test_a_new_head_after_the_accept_is_not_approved(self):
        s = self.start()
        self.escalate()
        self.orchestrator("t_2", "accept")
        flow = self.condition_of(requires=[["orchestrator:accept"]])
        tree = Path(s["worktree"])
        (tree / "x.py").write_text("x = 3\n")
        base.git(tree, "add", "x.py")
        base.git(tree, *base.ID, "commit", "-q", "-m", "more [NT-7]")
        info = {"headRefOid": self.head(), "baseRefName": "master", "reviewDecision": "", "reviews": []}
        self.assertFalse(kanban_run.pr_approved(self.project, self.state_dir, self.state(), info, flow, pick=self.pick))

    def test_a_route_verdict_that_names_a_head_keeps_it(self):
        self.start()
        self.escalate()
        self.orchestrator("t_2", "accept", head="a" * 40)
        self.assertEqual([d["head"] for d in self.state()["decisions"] if d["role"] == "orchestrator"], ["a" * 40])

    # ---- the owner's answer resumes the run

    def sweep(self):
        return kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                self.sent.append, open_pr=self.open_pr, latest_release=lambda project: "master",
                                pick=self.pick)

    def test_an_owner_route_waits_for_the_owner_and_his_answer_resumes_the_run(self):
        self.start()
        self.escalate()
        self.assertEqual(self.orchestrator("t_2", "ask_owner"), "WAITING_OWNER")
        run = self.state()
        self.assertTrue(run["items_waiting"])
        [item] = self.owner_items()["items"]
        self.assertEqual([q["kind"] for q in item["waiting"]], ["owner_question"])
        self.assertEqual(self.sweep(), {})                                      # no answer: it still waits
        self.assertEqual(self.state()["phase"], "WAITING_OWNER")
        items.Store(self.state_dir).answer("run:nt-7", item["id"], None, "Use v2")
        self.assertEqual(self.sweep(), {"nt-7": "ITEMS_OPEN"})
        self.assertIn("Use v2", self.body(self.creates()[-1]))
        self.assertLessEqual(set(self.verbs()), {"create", "show"})

    def test_a_worker_that_asks_the_owner_gets_the_answer_in_a_new_task(self):
        self.start()
        self.board_set("t_1", "done", runs=[completed("worker", "ask_owner", summary="Which API: v1 or v2?")])
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        [item] = self.owner_items()["items"]
        items.Store(self.state_dir).answer("run:nt-7", item["id"], None, "v2")
        self.assertEqual(self.sweep(), {"nt-7": "ITEMS_OPEN"})

    # ---- the profile follows the role's pool rule

    def test_the_pool_rule_other_account_leaves_out_the_writers_pool_only(self):
        spec = self.lean()
        spec["lead"]["pool_rule"] = "other_account"
        self.project = self.project_with(spec)
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        self.work(s)
        self.board_set("t_1", "done", runs=[completed("c1", "stuck", ["y.py:2 a race"])])
        self.deliver()
        self.assertEqual(self.picked, [({"w1"}, "lead")])

    def test_with_two_open_pools_the_orchestrator_runs_through_the_real_choice(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from singlepane.accounts.governor import Limits
        from singlepane.accounts.usage import Window
        from singlepane.settings.config import Pool
        machine = SimpleNamespace(
            pools={"a": Pool("a", "claude", "claude", profile="worker"), "b": Pool("b", "codex", "codex", profile="reviewer")},
            limits=Limits(five_hour_max=85, weekly_max=95, weekly_buffer=10), projects={})
        self.start()
        now = datetime.now(timezone.utc)
        read = lambda pool, at: (Window(0, at + timedelta(hours=4)), Window(10 if pool.name == "a" else 20, at + timedelta(days=6)))
        with mock.patch("singlepane.settings.config.load", return_value=machine), \
                mock.patch("singlepane.accounts.usage.read_pool", read):
            self.board_set("t_1", "done", runs=[completed("reviewer", "escalate", FINDINGS)])
            self.assertEqual(self.deliver(pick=None), "RUNNING")
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "worker")           # the least busy open pool
        self.assertFalse(self.state().get("items_waiting"))                         # no owner item: a profile was found

    # ---- the GitHub and board bridges follow the role's own verdict names

    def test_a_githubs_approval_is_the_reviewers_positive_verdict_whatever_it_is_called(self):
        self.project = self.project_with(self.lean())
        flow = self.condition_of(approver="github", requires=[["checker:fine"]])
        self.project = dataclasses.replace(self.project, roles=role_data.parse_presets({"lean": self.lean()})["lean"])
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        head = "abc123def456"
        approved = {"headRefOid": head, "baseRefName": "master", "reviewDecision": "APPROVED", "reviews": []}
        self.assertTrue(kanban_run.pr_approved(self.project, self.state_dir, s, approved, flow, pick=self.pick))
        rejected = {**approved, "reviewDecision": "CHANGES_REQUESTED"}
        self.assertFalse(kanban_run.pr_approved(self.project, self.state_dir, s, rejected, flow, pick=self.pick))

    def test_the_runs_approved_commit_is_the_reviewers_positive_verdict_and_a_refusal_cancels_it(self):
        from singlepane.core import merge_condition
        graph = role_data.parse_presets({"lean": self.lean()})["lean"]
        head = "abc123def456"
        runs = [("t_1", {"outcome": "completed", "metadata": {"approved_commit": head}, "at": "1"})]
        found = merge_condition.results_of("checker", runs, graph=graph)
        self.assertEqual([(r["role"], r["verdict"], r["effect"], r["head"]) for r in found],
                         [("checker", "fine", "positive", head)])
        refused = runs + [("t_1", {"outcome": "changes_requested", "metadata": {}, "at": "2"})]
        found = merge_condition.results_of("checker", refused, graph=graph)
        self.assertEqual(found[-1]["effect"], "negative")
        flow = SimpleNamespace(requires=(("checker:fine",),), after_push="reset")
        self.assertTrue(merge_condition.holds(flow, found[:1], [], head, None))
        self.assertFalse(merge_condition.holds(flow, found, [], head, None))

    def test_a_renamed_reviewer_verdict_meets_the_merge_condition_of_the_run(self):
        self.lean_project()
        head = self.head()
        self.handed("t_1", "c1", "fine", head=head)
        self.assertEqual(self.deliver(), "PR_OPEN")
        flow = self.condition_of(requires=[["checker:fine"]])
        info = {"headRefOid": head, "baseRefName": "master", "reviewDecision": "", "reviews": []}
        self.assertTrue(kanban_run.pr_approved(self.project, self.state_dir, self.state(), info, flow, pick=self.pick))
        self.assertTrue(kanban_run.run_approved(self.state(), info, project=self.project))

    def test_a_completion_with_only_the_approved_commit_is_the_reviewers_positive_verdict_for_the_run(self):
        self.lean_project()
        head = self.head()
        self.board_set("t_1", "done", runs=[
            {"profile": "w1", "outcome": "review_requested", "metadata": {"pr_text": PR_TEXT}},
            {"profile": "c1", "outcome": "completed", "metadata": {"approved_commit": head}}])
        self.assertEqual(self.deliver(), "PR_OPEN")
        self.assertEqual([(r["role"], r["verdict"]) for r in self.state()["role_results"]], [("checker", "fine")])
        flow = self.condition_of(requires=[["checker:fine"]])
        info = {"headRefOid": head, "baseRefName": "master", "reviewDecision": "", "reviews": []}
        self.assertTrue(kanban_run.pr_approved(self.project, self.state_dir, self.state(), info, flow, pick=self.pick))

    # ---- an event role starts by the event that names it

    def test_an_event_role_is_started_by_the_event_that_names_it(self):
        spec = self.lean()
        spec["auditor"] = {"brief": "roles/qa.md", "trigger": "event",
                           "verdicts": [{"name": "clean", "effect": "positive"}, {"name": "dirty", "effect": "negative"}],
                           "on": {"clean": "deliver", "dirty": "owner"}}
        self.project = self.project_with(spec)
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        flow = SimpleNamespace(on_reset="auditor:delta")
        kanban_run.reset_review(self.project, self.state_dir, s, flow, "a" * 40, "b" * 40, 1, self.pick)
        create = self.creates()[-1]
        self.assertEqual(create[create.index("--assignee") + 1], "boss")
        self.assertIn("auditor", self.body(create))
        self.assertEqual(self.picked[-1][1], "auditor")
        self.assertEqual(self.state()["attempts"][-1]["role"], "auditor")

    # ---- the result of an event role follows the workflow in the real event path

    def reset_run(self, on_dirty="owner"):
        spec = self.lean()
        spec["auditor"] = {"brief": "roles/qa.md", "trigger": "event", "round_limit": 1,
                           "verdicts": [{"name": "clean", "effect": "positive"}, {"name": "dirty", "effect": "negative"}],
                           "on": {"clean": "deliver", "dirty": on_dirty}, "on_limit": "owner"}
        self.project = self.project_with(spec)
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        kanban_run.write(self.state_dir, s, phase="PR_OPEN", pr={"number": 9, "head": "b" * 40, "url": "https://x/pull/9"})
        flow = SimpleNamespace(on_reset="auditor:delta")
        kanban_run.reset_review(self.project, self.state_dir, self.state(), flow, "a" * 40, "b" * 40, 9, self.pick)
        self.task = self.state()["resets"]["b" * 40]["task"]

    def resume(self):
        from singlepane.core import events, run_events
        info = {"state": "OPEN", "headRefOid": "b" * 40, "baseRefName": "master", "reviewDecision": "", "reviews": []}
        handlers = run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                       self.sent.append, pr_view=lambda repo, url: info, gate=lambda *a, **k: "no",
                                       latest_release=lambda project: "master", pick=self.pick)
        handlers.board_task_done(events.event("test", "board.task_done", "p", "run:nt-7", {"task": self.task},
                                              run="nt-7"))
        handlers.run_resume(events.event("test", "run.resume", "p", "run:nt-7", {}, run="nt-7"))
        return handlers

    def test_an_event_roles_negative_verdict_follows_its_route_to_the_owner(self):
        self.reset_run()
        self.assertEqual(self.state()["route_wait"]["task"], self.task)
        self.resume()                                                       # the task is not done: the run waits
        self.assertEqual(self.state()["phase"], "PR_OPEN")
        self.board_set(self.task, "done", runs=[completed("boss", "dirty", ["x.py:1 leaks"], summary="Dirty.")])
        self.resume()
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]), ("WAITING_OWNER", None))
        self.assertEqual([r["verdict"] for r in s["role_results"]], ["dirty"])
        self.assertIn("route:" + self.task, [i["id"] for i in self.owner_items()["items"]])

    def test_an_event_role_without_a_verdict_is_a_failed_attempt_and_reaches_on_limit(self):
        self.reset_run()
        self.board_set(self.task, "done", runs=[{"profile": "boss", "outcome": "completed", "summary": "Fine.",
                                                  "metadata": {}}])
        self.resume()
        s = self.state()
        self.assertEqual(s["rounds"], {"auditor": 1})
        self.assertEqual(s["phase"], "WAITING_OWNER")                       # round_limit 1, on_limit owner
        self.assertEqual([r["verdict"] for r in s["role_results"]], [None])

    def test_an_event_roles_positive_verdict_is_stored_and_the_run_goes_on(self):
        self.reset_run()
        self.board_set(self.task, "done", runs=[completed("boss", "clean", summary="Clean.")])
        self.resume()
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]), ("PR_OPEN", None))
        self.assertEqual([r["verdict"] for r in s["role_results"]], ["clean"])

    def hook(self, task):
        """The board-done hook for the task: the real `append_board_done` appends the event and the dispatcher handles
        it; no `run.resume` is appended or delivered."""
        from singlepane import cli
        from singlepane.core import events, run_events
        payload = json.dumps({"hook_event_name": "kanban_task_completed", "extra": {"task_id": task}})
        machine = SimpleNamespace(projects={"p": self.project}, event_workers=1, owner_channel=None, language={})
        with mock.patch.object(cli, "state_dir_of", lambda repo: self.state_dir):
            record = cli.append_board_done(payload, machine)
        self.assertIsNotNone(record)                                        # the index finds the run of the task
        self.assertEqual((record["kind"], record["run"], record["data"]["task"]), ("board.task_done", "nt-7", task))
        info = {"state": "OPEN", "headRefOid": "b" * 40, "baseRefName": "master", "reviewDecision": "", "reviews": []}
        handlers = run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                       self.sent.append, pr_view=lambda repo, url: info, gate=lambda *a, **k: "no",
                                       latest_release=lambda project: "master", pick=self.pick)
        run_events.dispatch([self.project], lambda repo: self.state_dir, handlers.table(), self.sent.append)
        self.assertEqual({e["kind"] for e in events.read(self.state_dir)[0]}, {"board.task_done"})
        self.assertTrue(events.is_done(self.state_dir, record["id"]))

    def test_the_hook_event_of_a_reset_task_finds_its_run_and_follows_the_route(self):
        self.reset_run()
        self.board_set(self.task, "done", runs=[completed("boss", "dirty", ["x.py:1 leaks"], summary="Dirty.")])
        self.hook(self.task)
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]), ("WAITING_OWNER", None))
        self.assertIn("route:" + self.task, [i["id"] for i in self.owner_items()["items"]])

    def test_the_hook_event_of_the_route_task_that_a_reset_task_started_continues_the_route(self):
        self.reset_run(on_dirty="lead")
        self.board_set(self.task, "done", runs=[completed("boss", "dirty", ["x.py:1 leaks"], summary="Dirty.")])
        self.hook(self.task)
        s = self.state()
        route_task = s["route_wait"]["task"]
        self.assertNotEqual(route_task, self.task)
        self.assertEqual((s["phase"], s["route_wait"]["role"]), ("PR_OPEN", "lead"))
        self.board_set(route_task, "done", runs=[completed("boss", "ship", summary="Ship it.")])
        self.hook(route_task)                                               # the route task finishes through the hook too
        s = self.state()
        self.assertIsNone(s["route_wait"])
        self.assertEqual([r["verdict"] for r in s["role_results"]], ["dirty", "ship"])


if __name__ == "__main__":
    unittest.main()
