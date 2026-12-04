"""`[merge] after_merge`: the roles it names run, in order, on the merged target once a PR of a run is merged, and a negative
result follows the role's route. An unknown role (or one that no event starts) is refused when the configuration loads."""
import dataclasses
import shutil
import tempfile
import unittest
from pathlib import Path

from unittest import mock

import test_kanban_run as base
import test_local_delivery as local
import test_review_limit as limit
from singlepane.core import events, items, kanban_run, run_events, run_steps
from singlepane.settings import config, workflow as workflow_doc

git = base.git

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

    def test_a_chain_role_is_refused_at_load(self):
        with self.assertRaisesRegex(config.ConfigError, r"merge\.after_merge.*'checker'.*chain"):
            self.load(ROLES + '[workflow.merge]\nafter_merge = ["checker"]\n')

    def test_a_route_role_is_accepted_at_load(self):
        routed = ROLES.replace('trigger = "event"', 'trigger = "route"')
        a = self.load(routed + '[workflow.merge]\nafter_merge = ["auditor"]\n')
        self.assertEqual(a.workflow.merge.after_merge, ("auditor",))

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
    project_with, lean, sweep = limit.Routes.project_with, limit.Routes.lean, limit.Routes.sweep

    def run_with(self, after_merge, on_dirty="owner"):
        spec = self.lean()
        for name in ("auditor", "linter"):
            spec[name] = {"brief": "roles/reviewer.md", "trigger": "event", "round_limit": 1,
                          "verdicts": [{"name": "clean", "effect": "positive"}, {"name": "dirty", "effect": "negative"}],
                          "on": {"clean": "deliver", "dirty": on_dirty}, "on_limit": "owner"}
        project = self.project_with(spec)
        document = project.workflow
        document = workflow_doc.Workflow(document.preset, {**document.values, "merge.after_merge": tuple(after_merge),
                                                 "reactions": document.reactions}, document.layers)
        self.project = dataclasses.replace(project, workflow=document)
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="w1", reviewer="c1")
        self.work(s)
        self.head = base.git(s["worktree"], "rev-parse", "HEAD")
        kanban_run.write(self.state_dir, s, phase="PR_OPEN", pr={"number": 9, "head": self.head, "url": "https://x/pull/9"})

    def merge(self, **info):
        """The PR is merged on the remote (a real merge commit on `master`), then the run is resumed."""
        s = self.state()
        base.git(self.repo, *base.ID, "merge", "-q", "--no-ff", "-m", "Merge #9", s["branch"])
        base.git(self.repo, "push", "-q", "origin", "master")
        self.at = base.git(self.repo, "rev-parse", "master")
        base.git(self.repo, "reset", "-q", "--hard", "HEAD~1")        # the clone has not seen the merge yet
        base.git(self.repo, "update-ref", "-d", "refs/remotes/origin/master")
        found = {"state": "MERGED", "headRefOid": self.head, "baseRefName": "master", "reviewDecision": "",
                 "reviews": [], **info}
        self.handlers = run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                            self.sent.append, pr_view=lambda repo, url: found, gate=lambda *a, **k: "no",
                                            latest_release=lambda project: "master", pick=self.pick,
                                            fast_forward=lambda repo, branch: ("done", ""))
        self.resume()

    def resume(self):
        self.handlers.run_resume(events.event("test", "run.resume", "p", "run:nt-7", {}, run="nt-7"))

    def done(self, task, verdict, **more):
        self.board_set(task, "done", runs=[limit.completed("boss", verdict, summary="Checked.", **more)])
        self.handlers.board_task_done(events.event("test", "board.task_done", "p", "run:nt-7", {"task": task}, run="nt-7"))

    def test_an_empty_list_changes_nothing(self):
        self.run_with([])
        before = len(self.creates())
        self.merge()
        s = self.state()
        self.assertEqual((s["phase"], s.get("route_wait"), s.get("after_merge")), ("MERGED", None, None))
        self.assertEqual(len(self.creates()), before)

    def test_the_role_starts_on_the_merged_target_when_the_pr_is_merged(self):
        self.run_with(["auditor"])
        self.merge()
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]["role"]), ("MERGED", "auditor"))
        create = self.creates()[-1]
        body = self.body(create)
        self.assertEqual(create[create.index("--assignee") + 1], "boss")
        self.assertIn(self.at, body)
        self.assertIn(self.head, body)
        self.assertIn('"clean" | "dirty"', body)
        self.assertEqual(self.picked[-1][1], "auditor")
        self.assertEqual(s["attempts"][-1]["role"], "auditor")

    def test_the_role_works_in_a_checkout_of_the_merged_target_not_of_the_cards_branch(self):
        self.run_with(["auditor"])
        self.merge()
        create = self.creates()[-1]
        workdir = Path(create[create.index("--workspace") + 1].removeprefix("dir:"))
        s = self.state()
        self.assertNotEqual(workdir, Path(s["worktree"]))
        self.assertEqual(base.git(workdir, "rev-parse", "HEAD"), self.at)       # what the role reads is the merge
        self.assertEqual((workdir / "x.py").read_text(), "x = 2\n")
        self.assertEqual(base.git(workdir, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertIn(str(workdir), self.body(create))
        self.assertEqual(s["after_merge"]["at"], self.at)

    def test_a_merge_that_the_clone_has_not_fetched_is_fetched_first(self):
        self.run_with(["auditor"])
        self.merge()
        self.assertEqual(self.state()["after_merge"]["at"], self.at)       # `merge` removed the clone's view of it

    def test_the_role_is_started_once(self):
        self.run_with(["auditor"])
        self.merge()
        count = len(self.creates())
        self.resume()
        self.assertEqual(len(self.creates()), count)

    def test_a_merge_reply_with_no_head_still_starts_the_role_on_the_head_the_run_knows(self):
        self.run_with(["auditor"])
        self.merge(headRefOid=None)
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]["role"], s["after_merge"]["head"]), ("MERGED", "auditor", self.head))

    def test_a_start_that_failed_is_made_by_the_next_pass_once(self):
        self.run_with(["auditor"])
        real, before = kanban_run.kanban, len(self.creates())

        def broken(*args):
            if args[0] == "create":
                raise OSError("the board is down")
            return real(*args)
        with mock.patch.object(kanban_run, "kanban", broken):
            self.merge()
        s = self.state()
        self.assertEqual((s["phase"], s.get("route_wait")), ("MERGED", None))
        self.assertEqual((s["after_merge"]["index"], s["after_merge"]["head"]), (0, self.head))     # owed, in the record
        self.assertEqual(len(self.creates()), before)
        self.resume()
        self.assertEqual(self.state()["route_wait"]["role"], "auditor")
        self.assertEqual(len(self.creates()), before + 1)
        self.assertEqual(run_steps.row(self.state(), "p")["expect"], "board.task_done")      # status names the event awaited
        count = len(self.creates())
        self.resume()
        self.assertEqual(len(self.creates()), count)

    def test_the_reconcile_resumes_a_merged_run_whose_role_was_not_started(self):
        self.run_with(["auditor"])
        real = kanban_run.kanban

        def broken(*args):
            if args[0] == "create":
                raise OSError("the board is down")
            return real(*args)
        with mock.patch.object(kanban_run, "kanban", broken):
            self.merge()
        self.handlers.reconcile_subject({"kind": "reconcile.subject", "subject": "run:nt-7", "project": "p",
                                         "run": "nt-7", "data": {}})
        self.assertIn("run.resume", [e["kind"] for e in events.read(self.state_dir)[0]])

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

    def test_a_route_task_that_failed_to_start_is_made_by_the_next_pass_not_the_first_role_again(self):
        self.run_with(["auditor", "linter"], on_dirty="lead")
        self.merge()
        task = self.state()["route_wait"]["task"]
        real = kanban_run.kanban

        def broken(*args):
            if args[0] == "create":
                raise OSError("the board is down")
            return real(*args)
        with mock.patch.object(kanban_run, "kanban", broken):
            self.done(task, "dirty", findings=["x.py:1 leaks"])
        s = self.state()
        self.assertEqual((s["phase"], s.get("route_wait"), s["after_merge"]["index"]), ("MERGED", None, 0))
        self.assertEqual(s["route_start"]["role"], "lead")                 # the route is still owed
        count = len(self.creates())
        self.resume()
        s = self.state()
        self.assertEqual((s["route_wait"]["role"], s.get("route_start")), ("lead", None))
        self.assertEqual(run_steps.row(s, "p")["expect"], "board.task_done")
        self.assertEqual(len(self.creates()), count + 1)
        self.assertEqual(self.picked[-1][1], "lead")
        self.resume()
        self.assertEqual(len(self.creates()), count + 1)

    def test_a_route_with_no_profile_stays_owed_until_the_owner_holds_the_item(self):
        self.run_with(["auditor", "linter"], on_dirty="lead")
        self.merge()
        task = self.state()["route_wait"]["task"]
        real_profile = kanban_run.role_profile

        def nobody(project, s, role, pick=None):
            return None if role == "lead" else real_profile(project, s, role, pick)

        def down(*args, **kw):
            raise OSError("the disk is full")
        with mock.patch.object(kanban_run, "role_profile", nobody), mock.patch.object(kanban_run, "owner_item", down):
            self.done(task, "dirty", findings=["x.py:1 leaks"])      # the handler reports the failure and goes on
        s = self.state()
        self.assertEqual((s["phase"], s["route_start"]["role"], s["after_merge"]["index"]), ("MERGED", "lead", 0))
        with mock.patch.object(kanban_run, "role_profile", nobody):
            self.resume()
        s = self.state()
        self.assertEqual((s["phase"], s.get("route_start"), s.get("route_wait")), ("WAITING_OWNER", None, None))
        self.assertIn("route:" + task, [i["id"] for i in self.owner_items()["items"]])
        self.assertEqual(s["after_merge"]["index"], 0)

    def test_a_route_with_no_profile_interrupted_while_the_run_goes_to_the_owner_is_not_lost(self):
        self.run_with(["auditor", "linter"], on_dirty="lead")
        self.merge()
        task = self.state()["route_wait"]["task"]
        real_profile, real_save = kanban_run.role_profile, kanban_run.save

        def nobody(project, s, role, pick=None):
            return None if role == "lead" else real_profile(project, s, role, pick)

        def stopped(state_dir, record):
            if record.get("phase") == "WAITING_OWNER":
                raise OSError("the process stopped on the way to the owner")
            return real_save(state_dir, record)
        with mock.patch.object(kanban_run, "role_profile", nobody), mock.patch.object(kanban_run, "save", stopped):
            self.done(task, "dirty", findings=["x.py:1 leaks"])      # the handler reports the failure and goes on
        s = self.state()
        self.assertEqual((s["phase"], s["route_start"]["role"], s["after_merge"]["index"]), ("MERGED", "lead", 0))
        with mock.patch.object(kanban_run, "role_profile", nobody):
            self.resume()
        s = self.state()
        self.assertEqual((s["phase"], s.get("route_start"), s.get("route_wait")), ("WAITING_OWNER", None, None))
        self.assertEqual(s["after_merge"]["index"], 0)

    def test_a_direct_route_to_the_owner_interrupted_while_the_run_goes_to_the_owner_is_not_lost(self):
        self.run_with(["auditor", "linter"])
        self.merge()
        task = self.state()["route_wait"]["task"]
        real_save = kanban_run.save

        def stopped(state_dir, record):
            if record.get("phase") == "WAITING_OWNER":
                raise OSError("the process stopped on the way to the owner")
            return real_save(state_dir, record)
        with mock.patch.object(kanban_run, "save", stopped):
            self.done(task, "dirty", findings=["x.py:1 leaks"])      # the handler reports the failure and goes on
        count = len(self.creates())
        self.resume()
        s = self.state()
        self.assertEqual((s["phase"], s.get("route_wait")), ("WAITING_OWNER", None))
        self.assertEqual(len(self.creates()), count)        # the first role did not start again
        self.assertIn("route:" + task, [i["id"] for i in self.owner_items()["items"]])

    def test_a_checkout_made_before_the_commit_was_stored_does_not_stop_the_start(self):
        self.run_with(["auditor"])
        real = kanban_run.merged_checkout

        def interrupted(project, s, due):
            real(project, s, due)
            raise OSError("the process stopped after the checkout was made")
        with mock.patch.object(kanban_run, "merged_checkout", interrupted):
            self.merge()
        s = self.state()
        self.assertEqual(s["after_merge"]["at"], self.at)                  # fixed before the side effect
        base.git(self.repo, "fetch", "-q", "origin", "master")
        base.git(self.repo, "reset", "-q", "--hard", "FETCH_HEAD")
        base.git(self.repo, *base.ID, "commit", "-q", "--allow-empty", "-m", "Another merge")
        base.git(self.repo, "push", "-q", "origin", "master")
        base.git(self.repo, "reset", "-q", "--hard", "HEAD~1")             # the target moved on before the resume
        base.git(self.repo, "update-ref", "-d", "refs/remotes/origin/master")
        self.resume()
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]["role"], s["after_merge"]["at"]), ("MERGED", "auditor", self.at))
        self.assertEqual(base.git(s["after_merge"]["workdir"], "rev-parse", "HEAD"), self.at)

    def test_a_negative_verdict_routed_to_the_writer_starts_a_fix_task(self):
        self.run_with(["auditor"], on_dirty="author")
        self.merge()
        task = self.state()["route_wait"]["task"]
        self.done(task, "dirty", findings=["x.py:1 leaks"])
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"], s.get("after_merge")), ("RUNNING", None, None))
        self.assertEqual(s["attempts"][-1]["role"], "worker")

    def test_a_positive_verdict_leaves_the_run_merged_and_starts_nothing_more(self):
        self.run_with(["auditor"])
        self.merge()
        task = self.state()["route_wait"]["task"]
        count = len(self.creates())
        self.done(task, "clean")
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"], s.get("after_merge")), ("MERGED", None, None))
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
        self.assertEqual(self.state()["after_merge"]["at"], self.at)        # the same merged target
        self.done(second["task"], "clean")
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"], s.get("after_merge")), ("MERGED", None, None))
        self.assertEqual([r["role"] for r in s["role_results"]], ["linter", "auditor"])

    def test_a_next_role_that_failed_to_start_is_made_by_the_next_pass(self):
        self.run_with(["linter", "auditor"])
        self.merge()
        first = self.state()["route_wait"]
        real = kanban_run.kanban

        def broken(*args):
            if args[0] == "create":
                raise OSError("the board is down")
            return real(*args)
        with mock.patch.object(kanban_run, "kanban", broken):
            self.done(first["task"], "clean")
        s = self.state()
        self.assertEqual((s["phase"], s.get("route_wait"), s["after_merge"]["index"]), ("MERGED", None, 1))
        self.resume()
        self.assertEqual(self.state()["route_wait"]["role"], "auditor")

    def test_a_negative_first_role_stops_the_second_from_starting(self):
        self.run_with(["linter", "auditor"])
        self.merge()
        task = self.state()["route_wait"]["task"]
        count = len(self.creates())
        self.done(task, "dirty")
        self.assertEqual(self.state()["phase"], "WAITING_OWNER")
        self.assertEqual(len(self.creates()), count)

    def test_the_owner_who_dismisses_the_result_lets_the_list_go_on_on_the_same_target(self):
        self.run_with(["linter", "auditor"])
        self.merge()
        task = self.state()["route_wait"]["task"]
        self.done(task, "dirty", findings=["x.py:1 leaks"])
        items.Store(self.state_dir).mark("run:nt-7", "route:" + task, "not_doing", "a false alarm")
        self.resume()
        s = self.state()
        self.assertEqual((s["phase"], s["route_wait"]["role"], s["after_merge"]["at"]), ("MERGED", "auditor", self.at))
        self.assertFalse(s.get("items_waiting"))
        self.done(s["route_wait"]["task"], "clean")
        self.assertEqual((self.state()["phase"], self.state().get("after_merge")), ("MERGED", None))

    def test_an_owner_answer_that_asks_for_work_drops_the_list_and_the_work_is_a_task(self):
        self.run_with(["linter", "auditor"])
        self.merge()
        task = self.state()["route_wait"]["task"]
        self.done(task, "dirty", findings=["x.py:1 leaks"])
        [item] = self.owner_items()["items"]
        items.Store(self.state_dir).answer("run:nt-7", item["id"], None, "Fix the leak")
        self.resume()
        s = self.state()
        self.assertEqual((s["phase"], s.get("after_merge")), ("ITEMS_OPEN", None))
        self.assertIn("Fix the leak", self.body(self.creates()[-1]))

    def test_the_sweep_finds_a_merged_run_with_roles_left(self):
        self.run_with(["auditor"])
        self.merge()
        self.assertEqual(self.sweep(), {})        # waits for the role's verdict, nothing else changes
        self.assertEqual(self.state()["phase"], "MERGED")


class LocalMerged(local.LocalCase):
    """A local delivery merges into the target of the repository itself: the roles run on that merge as well."""
    pick = limit.Routes.pick
    project_with, lean = limit.Routes.project_with, limit.Routes.lean

    def setUp(self):
        super().setUp()
        spec = self.lean()
        spec["auditor"] = {"brief": "roles/reviewer.md", "trigger": "event", "round_limit": 1,
                           "verdicts": [{"name": "clean", "effect": "positive"}, {"name": "dirty", "effect": "negative"}],
                           "on": {"clean": "deliver", "dirty": "owner"}, "on_limit": "owner"}
        project = self.project_with(spec)
        document = workflow_doc.Workflow(project.workflow.preset, {**project.workflow.values,
                                                                   "merge.after_merge": ("auditor",),
                                                                   "reactions": project.workflow.reactions},
                                         project.workflow.layers)
        self.project = dataclasses.replace(project, workflow=document)

    def handlers(self):
        return run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                   self.sent.append, gate=self.gate, latest_release=lambda project: None,
                                   pick=self.pick, qa=self.check_for)

    def test_the_merge_owes_the_roles_in_the_same_write_as_the_phase(self):
        self.finish_work()
        self.assertEqual(self.deliver(), "MERGED")
        s = self.run_state()
        self.assertEqual((s["after_merge"]["at"], s["after_merge"]["head"], s["after_merge"]["index"]),
                         (s["merged"], s["merged_head"], 0))
        self.assertEqual(s["after_merge"]["base"], "master")

    def test_the_handler_starts_the_role_on_a_checkout_of_the_local_merge(self):
        self.finish_work()
        self.handlers().board_task_done(events.event("test", "board.task_done", "p", "run:acme-7", {"task": "t_1"},
                                                     run="acme-7"))
        s = self.run_state()
        self.assertEqual((s["phase"], s["route_wait"]["role"]), ("MERGED", "auditor"))
        create = self.created()[-1]
        workdir = Path(create[create.index("--workspace") + 1].removeprefix("dir:"))
        self.assertEqual(git(workdir, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "master"))
        self.assertEqual((workdir / "x.py").read_text(), "x = 2\nline = 1\n")
        self.assertNotEqual(workdir, self.repo)
        self.assert_remote_untouched()

    def test_an_interrupted_start_is_made_by_the_resume(self):
        self.finish_work()
        self.assertEqual(self.deliver(), "MERGED")                      # the process stopped before the role started
        self.assertIsNone(self.run_state().get("route_wait"))
        self.handlers().run_resume(events.event("test", "run.resume", "p", "run:acme-7", {}, run="acme-7"))
        self.assertEqual(self.run_state()["route_wait"]["role"], "auditor")


if __name__ == "__main__":
    unittest.main()
