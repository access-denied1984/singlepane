"""The review limit and every other verdict as a route of the workflow: a role finishes its board task with a
`metadata.verdict`, the run follows the role's `on` table, and a `route` role (the orchestrator of `default`) runs on a
board task of its own. No task is blocked, unblocked or reopened. Runs take their roles from the project's preset (the
helpers of test_kanban_run)."""
import dataclasses
import json
import unittest
from pathlib import Path
from unittest import mock

import test_kanban_run as base
from singlepane.core import items, kanban_run, review_cap
from singlepane.settings import roles as role_data

PR_TEXT = "## What changed\n- X is cached now.\n\n## Checks\n- Tests passed."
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

    def deliver(self, pick="default"):
        return kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                                  open_pr=self.open_pr, pick=self.pick if pick == "default" else pick)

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
        self.assertEqual(self.picked, [({"worker", "reviewer"}, "orchestrator")])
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

    def test_the_escalation_of_another_profile_is_not_the_reviewers(self):
        self.start()
        self.board_set("t_1", "done", runs=[
            {"profile": "worker", "outcome": "review_requested", "metadata": {"pr_text": PR_TEXT}},
            completed("worker", "escalate", ["x"])])
        self.assertEqual(self.deliver(), "PR_OPEN")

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
        self.escalate()
        self.assertEqual(self.orchestrator("t_2", "separate_card"), "PR_OPEN")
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
        self.assertEqual(self.picked, [({"w1", "c1"}, "lead")])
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


if __name__ == "__main__":
    unittest.main()
