"""`[merge] after_merge`: the roles it names run, in order, on the merged target once a PR of a run is merged, and a negative
result follows the role's route. An unknown role (or one that no event starts) is refused when the configuration loads."""
import dataclasses
import shutil
import tempfile
import unittest
from pathlib import Path

import test_kanban_run as base
import test_review_limit as limit
from singlepane.core import events, kanban_run, run_events
from singlepane.settings import config, workflow as workflow_doc

POOL = '[pools.c]\nclient = "claude"\n'
ROLES = """
[roles.writer]
brief = "roles/worker.md"
verdicts = [{ name = "done", effect = "positive" }]
on = { done = "checker" }
[roles.checker]
brief = "roles/reviewer.md"
after = "writer"
verdicts = [{ name = "go", effect = "positive" }]
on = { go = "deliver" }
[roles.auditor]
brief = "roles/reviewer.md"
trigger = "event"
verdicts = [{ name = "clean", effect = "positive" }, { name = "dirty", effect = "negative" }]
on = { clean = "deliver", dirty = "owner" }
"""


class Loaded(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="after-merge-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "projects").mkdir()

    def load(self, project):
        (self.dir / "projects" / "a.toml").write_text(project)
        path = self.dir / "machine.toml"
        path.write_text(POOL + '[projects.a]\nrepo = "/r/a"\nkey = "A"\n')
        return config.load(shared=None, projects_dir=self.dir / "projects", path=path).projects["a"]

    def test_the_default_runs_no_role_after_a_merge(self):
        self.assertEqual(self.load("").workflow.merge.after_merge, ())

    def test_the_roles_are_kept_in_order(self):
        a = self.load(ROLES + '[workflow.merge]\nafter_merge = ["auditor"]\n')
        self.assertEqual(a.workflow.merge.after_merge, ("auditor",))

    def test_an_unknown_role_is_refused_at_load(self):
        with self.assertRaisesRegex(config.ConfigError, r"project a.*merge\.after_merge.*'ghost'"):
            self.load(ROLES + '[workflow.merge]\nafter_merge = ["auditor", "ghost"]\n')

    def test_a_role_that_no_event_starts_is_refused_at_load(self):
        with self.assertRaisesRegex(config.ConfigError, r"merge\.after_merge.*'checker'.*event"):
            self.load(ROLES + '[workflow.merge]\nafter_merge = ["checker"]\n')

    def test_a_disabled_role_is_refused_at_load(self):
        off = ROLES.replace('trigger = "event"', 'trigger = "event"\nenabled = false')
        with self.assertRaisesRegex(config.ConfigError, r"merge\.after_merge.*'auditor'.*disabled"):
            self.load(off + '[workflow.merge]\nafter_merge = ["auditor"]\n')

    def test_the_value_is_a_list_of_names(self):
        for value in ('"auditor"', "[1]", '[""]'):
            with self.subTest(value=value):
                with self.assertRaisesRegex(config.ConfigError, r"project a.*merge\.after_merge"):
                    self.load(ROLES + f"[workflow.merge]\nafter_merge = {value}\n")

    def test_the_document_lists_the_key(self):
        self.assertIn("merge.after_merge", workflow_doc.PATHS)


class Merged(unittest.TestCase):
    """A PR of the run is merged; the roles of `after_merge` run on the merged target."""
    calls, board_set, work, open_pr, setUp = (base.KanbanRun.calls, base.KanbanRun.board_set, base.KanbanRun.work,
                                              base.KanbanRun.open_pr, base.KanbanRun.setUp)
    pick, creates, body, state, owner_items = (limit.Routes.pick, limit.Routes.creates, limit.Routes.body,
                                               limit.Routes.state, limit.Routes.owner_items)
    project_with, lean = limit.Routes.project_with, limit.Routes.lean

    def run_with(self, after_merge, on_dirty="owner"):
        spec = self.lean()
        for name in ("auditor", "linter"):
            spec[name] = {"brief": "roles/reviewer.md", "trigger": "event", "round_limit": 1,
                          "verdicts": [{"name": "clean", "effect": "positive"}, {"name": "dirty", "effect": "negative"}],
                          "on": {"clean": "deliver", "dirty": on_dirty}, "on_limit": "owner"}
        project = self.project_with(spec)
        document = project.workflow
        document = workflow_doc.Workflow(document.preset, {**document.values, "merge.after_merge": tuple(after_merge)},
                                         document.layers)
        self.project = dataclasses.replace(project, workflow=document)
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        kanban_run.write(self.state_dir, s, phase="PR_OPEN", pr={"number": 9, "head": "b" * 40, "url": "https://x/pull/9"})

    def merge(self):
        info = {"state": "MERGED", "headRefOid": "b" * 40, "baseRefName": "master", "reviewDecision": "", "reviews": []}
        self.handlers = run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                            self.sent.append, pr_view=lambda repo, url: info, gate=lambda *a, **k: "no",
                                            latest_release=lambda project: "master", pick=self.pick,
                                            fast_forward=lambda repo, branch: ("done", ""))
        self.handlers.run_resume(events.event("test", "run.resume", "p", "run:nt-7", {}, run="nt-7"))

    def done(self, task, verdict, **more):
        self.board_set(task, "done", runs=[limit.completed("boss", verdict, summary="Checked.", **more)])
        self.handlers.board_task_done(events.event("test", "board.task_done", "p", "run:nt-7", {"task": task}, run="nt-7"))

    def test_an_empty_list_changes_nothing(self):
        self.run_with([])
        before = len(self.creates())
        self.merge()
        s = self.state()
        self.assertEqual((s["phase"], s.get("route_wait")), ("MERGED", None))
        self.assertEqual(len(self.creates()), before)

    def test_the_role_starts_on_the_merged_target_when_the_pr_is_merged(self):
        self.run_with(["auditor"])
        self.merge()
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]["role"]), ("MERGED", "auditor"))
        create = self.creates()[-1]
        body = self.body(create)
        self.assertEqual(create[create.index("--assignee") + 1], "boss")
        self.assertIn("origin/master", body)
        self.assertIn("b" * 40, body)
        self.assertIn('"clean" | "dirty"', body)
        self.assertEqual(self.picked[-1][1], "auditor")
        self.assertEqual(s["attempts"][-1]["role"], "auditor")

    def test_the_role_is_started_once(self):
        self.run_with(["auditor"])
        self.merge()
        count = len(self.creates())
        self.handlers.run_resume(events.event("test", "run.resume", "p", "run:nt-7", {}, run="nt-7"))
        self.assertEqual(len(self.creates()), count)

    def test_a_negative_verdict_follows_the_roles_route_to_the_owner(self):
        self.run_with(["auditor"])
        self.merge()
        task = self.state()["route_wait"]["task"]
        self.done(task, "dirty", findings=["x.py:1 leaks"])
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]), ("WAITING_OWNER", None))
        self.assertEqual([r["verdict"] for r in s["role_results"]], ["dirty"])
        self.assertIn("route:" + task, [i["id"] for i in self.owner_items()["items"]])

    def test_a_negative_verdict_follows_the_roles_route_to_another_role(self):
        self.run_with(["auditor"], on_dirty="lead")
        self.merge()
        task = self.state()["route_wait"]["task"]
        self.done(task, "dirty", findings=["x.py:1 leaks"])
        s = self.state()
        self.assertEqual(s["route_wait"]["role"], "lead")
        self.assertNotEqual(s["route_wait"]["task"], task)
        self.assertEqual(self.picked[-1][1], "lead")

    def test_a_negative_verdict_routed_to_the_writer_starts_a_fix_task(self):
        self.run_with(["auditor"], on_dirty="author")
        self.merge()
        task = self.state()["route_wait"]["task"]
        self.done(task, "dirty", findings=["x.py:1 leaks"])
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]), ("RUNNING", None))
        self.assertEqual(s["attempts"][-1]["role"], "worker")

    def test_a_positive_verdict_leaves_the_run_merged_and_starts_nothing_more(self):
        self.run_with(["auditor"])
        self.merge()
        task = self.state()["route_wait"]["task"]
        count = len(self.creates())
        self.done(task, "clean")
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]), ("MERGED", None))
        self.assertEqual([r["verdict"] for r in s["role_results"]], ["clean"])
        self.assertEqual(len(self.creates()), count)

    def test_the_roles_run_one_after_another_in_the_listed_order(self):
        self.run_with(["linter", "auditor"])
        self.merge()
        first = self.state()["route_wait"]
        self.assertEqual(first["role"], "linter")
        self.done(first["task"], "clean")
        second = self.state()["route_wait"]
        self.assertEqual(second["role"], "auditor")
        self.assertNotEqual(second["task"], first["task"])
        self.done(second["task"], "clean")
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]), ("MERGED", None))
        self.assertEqual([r["role"] for r in s["role_results"]], ["linter", "auditor"])

    def test_a_negative_first_role_stops_the_second_from_starting(self):
        self.run_with(["linter", "auditor"])
        self.merge()
        task = self.state()["route_wait"]["task"]
        count = len(self.creates())
        self.done(task, "dirty")
        self.assertEqual(self.state()["phase"], "WAITING_OWNER")
        self.assertEqual(len(self.creates()), count)


if __name__ == "__main__":
    unittest.main()
