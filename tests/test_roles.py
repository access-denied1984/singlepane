#!/usr/bin/env python3
"""Roles as data: the role graph a project runs, its presets, its load-time checks and the decision on a role result."""
import shutil
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import CONFIG_REPO  # noqa: E402
from singlepane.core import review_cap  # noqa: E402
from singlepane.settings import config, roles  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

WORKER = '''
[role_presets.{p}.worker]
brief = "roles/worker.md"
verdicts = ["done"]
'''
REVIEWER = '''
[role_presets.{p}.reviewer]
brief = "roles/reviewer.md"
after = "worker"
pool_rule = "other_account"
verdicts = ["go", "no_go", "escalate"]
on = {{ no_go = "worker" }}
round_limit = 1
'''


class Roles(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-roles-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def machine(self, text="", project="", project_toml=None):
        projects = self.dir / "projects"
        projects.mkdir(exist_ok=True)
        if project_toml is not None:
            (projects / "a.toml").write_text(project_toml)
        path = self.dir / "machine.toml"
        path.write_text(f'[pools.c]\nclient = "claude"\n{text}\n[projects.a]\nrepo = "/x"\nkey = "A"\n{project}\n')
        return config.load(shared=None, projects_dir=projects, path=path)

    def graph(self, text, preset="p"):
        return self.machine(text).role_presets[preset]

    def refused(self, text, *words, preset="p"):
        with self.assertRaises(config.ConfigError) as caught:
            self.machine(text, project=f'role_preset = "{preset}"\n')
        for word in words:
            self.assertIn(word, str(caught.exception))

    # --- the shipped default ---

    def test_a_project_with_no_preset_table_and_no_role_presets_uses_the_shipped_default(self):
        machine = self.machine()
        graph = machine.projects["a"].roles
        self.assertEqual((graph.name, [r.name for r in graph.enabled()]), ("default", ["worker", "reviewer"]))
        self.assertIs(graph, machine.role_presets["default"])

    def test_the_default_is_the_flow_of_today(self):
        graph = self.machine().projects["a"].roles
        worker, reviewer = graph.role("worker"), graph.role("reviewer")
        self.assertEqual((graph.first().name, graph.successor("worker").name, graph.successor("reviewer")),
                         ("worker", "reviewer", None))
        self.assertEqual((worker.verdicts, worker.pool_rule), (("done", "split"), "least_busy"))
        self.assertEqual((reviewer.verdicts, reviewer.pool_rule), (("go", "no_go", "escalate"), "other_account"))
        self.assertEqual(reviewer.round_limit, review_cap.ROUNDS)
        self.assertEqual((reviewer.after, reviewer.on_limit, reviewer.enabled), ("worker", "owner_item", True))
        self.assertEqual(graph.route("worker", "done").name, "reviewer")
        self.assertEqual(graph.route("reviewer", "no_go").name, "worker")
        self.assertIsNone(graph.route("reviewer", "go"))

    def test_the_shipped_briefs_exist_and_resolve_when_the_config_repository_has_none(self):
        empty = self.dir / "empty"
        empty.mkdir()
        for name in ("worker", "reviewer"):
            role = self.machine().projects["a"].roles.role(name)
            found = roles.brief_path(role, empty)
            self.assertEqual(found.parent, ROOT / "singlepane" / "defaults" / "roles")
            self.assertTrue(found.read_text().strip())

    def test_the_shipped_defaults_ship_with_the_package(self):
        with (ROOT / "pyproject.toml").open("rb") as handle:
            data = tomllib.load(handle)["tool"]["setuptools"]["package-data"]["singlepane"]
        self.assertIn("defaults/roles/*.md", data)
        self.assertIn("defaults/*.toml", data)

    def test_a_brief_in_the_config_repository_wins_over_the_shipped_one(self):
        role = self.machine().projects["a"].roles.role("worker")
        self.assertEqual(roles.brief_path(role, CONFIG_REPO), CONFIG_REPO / "roles" / "worker.md")

    # --- presets from settings ---

    def test_a_project_names_a_machine_preset(self):
        machine = self.machine(WORKER.format(p="p") + REVIEWER.format(p="p") + '''
[role_presets.p.docs]
brief = "roles/worker.md"
after = "reviewer"
verdicts = ["done"]
''', project='role_preset = "p"\n')
        self.assertEqual([r.name for r in machine.projects["a"].roles.enabled()], ["worker", "reviewer", "docs"])

    def test_an_extra_role_follows_its_predecessor_and_takes_over_its_go(self):
        graph = self.graph(WORKER.format(p="p") + REVIEWER.format(p="p") + '''
[role_presets.p.docs]
brief = "roles/worker.md"
after = "reviewer"
verdicts = ["done"]
''')
        self.assertEqual(graph.route("reviewer", "go").name, "docs")
        self.assertIsNone(graph.route("docs", "done"))

    def test_a_project_without_a_reviewer(self):
        graph = self.graph(WORKER.format(p="p"))
        self.assertEqual([r.name for r in graph.enabled()], ["worker"])
        self.assertIsNone(graph.route("worker", "done"))

    def test_a_disabled_role_is_skipped_to_its_successor(self):
        text = WORKER.format(p="p") + REVIEWER.format(p="p") + '''
[role_presets.p.docs]
brief = "roles/worker.md"
after = "reviewer"
verdicts = ["done"]
'''
        graph = self.graph(text.replace('round_limit = 1', 'round_limit = 1\nenabled = false'))
        self.assertEqual([r.name for r in graph.enabled()], ["worker", "docs"])
        self.assertEqual(graph.route("worker", "done").name, "docs")

    def test_a_disabled_last_role_ends_the_graph_and_a_disabled_first_role_is_not_first(self):
        graph = self.graph(WORKER.format(p="p") + REVIEWER.format(p="p").replace("round_limit = 1", "enabled = false"))
        self.assertIsNone(graph.route("worker", "done"))
        graph = self.graph(WORKER.format(p="p").replace('verdicts', 'enabled = false\nverdicts') + REVIEWER.format(p="p"))
        self.assertEqual(graph.first().name, "reviewer")

    def test_a_route_into_a_disabled_role_goes_on_to_its_successor(self):
        graph = self.graph(WORKER.format(p="p") + REVIEWER.format(p="p").replace('"worker" }', '"fix" }') + '''
[role_presets.p.fix]
brief = "roles/worker.md"
after = "reviewer"
enabled = false
verdicts = ["done"]
on = { done = "reviewer" }
''')
        self.assertIsNone(graph.route("reviewer", "no_go"))

    def test_a_machine_preset_named_default_replaces_the_shipped_one(self):
        machine = self.machine(WORKER.format(p="default"))
        self.assertEqual([r.name for r in machine.projects["a"].roles.enabled()], ["worker"])

    def test_a_machine_preset_replaces_the_shared_one_of_the_same_name_whole(self):
        shared = self.dir / "harness.toml"
        shared.write_text(WORKER.format(p="p") + REVIEWER.format(p="p") + WORKER.format(p="other"))
        projects = self.dir / "projects"
        projects.mkdir(exist_ok=True)
        path = self.dir / "machine.toml"
        path.write_text('[pools.c]\nclient = "claude"\n' + WORKER.format(p="p")
                        + '\n[projects.a]\nrepo = "/x"\nkey = "A"\nrole_preset = "p"\n')
        machine = config.load(shared=shared, projects_dir=projects, path=path)
        self.assertEqual([r.name for r in machine.projects["a"].roles.enabled()], ["worker"])
        self.assertIn("other", machine.role_presets)

    def test_the_project_file_may_hold_its_own_role_table(self):
        machine = self.machine(project_toml='''
[roles.worker]
brief = "roles/worker.md"
verdicts = ["done"]
''')
        self.assertEqual([r.name for r in machine.projects["a"].roles.enabled()], ["worker"])
        self.assertEqual(machine.projects["a"].roles.name, "a")

    # --- refused at load ---

    def test_an_unknown_preset_is_refused(self):
        with self.assertRaises(config.ConfigError) as caught:
            self.machine(project='role_preset = "nope"\n')
        self.assertIn("nope", str(caught.exception))

    def test_a_cycle_outside_on_is_refused(self):
        self.refused(WORKER.format(p="p").replace('brief', 'after = "reviewer"\nbrief') + REVIEWER.format(p="p"),
                     "p", "cycle")

    def test_a_role_that_names_a_missing_predecessor_is_refused(self):
        self.refused(WORKER.format(p="p") + REVIEWER.format(p="p").replace('"worker"\npool', '"ghost"\npool'), "ghost")

    def test_an_on_target_that_names_a_missing_role_is_refused(self):
        self.refused(WORKER.format(p="p") + REVIEWER.format(p="p").replace('no_go = "worker"', 'no_go = "ghost"'),
                     "ghost")

    def test_several_roles_after_the_same_predecessor_are_refused(self):
        self.refused(WORKER.format(p="p") + REVIEWER.format(p="p") + '''
[role_presets.p.qa]
brief = "roles/worker.md"
after = "worker"
verdicts = ["pass", "fail"]
on = { fail = "worker" }
''', "worker", "same")

    def test_several_first_roles_are_refused(self):
        self.refused(WORKER.format(p="p") + '''
[role_presets.p.other]
brief = "roles/worker.md"
verdicts = ["done"]
''', "first")

    def test_a_preset_with_no_enabled_role_is_refused(self):
        self.refused(WORKER.format(p="p").replace('verdicts', 'enabled = false\nverdicts'), "enabled")

    def test_a_negative_verdict_with_no_route_is_refused(self):
        self.refused(WORKER.format(p="p") + REVIEWER.format(p="p").replace('on = { no_go = "worker" }', ''), "no_go")

    def test_an_on_key_that_is_not_one_of_the_roles_verdicts_is_refused(self):
        self.refused(WORKER.format(p="p").replace('verdicts = ["done"]', 'verdicts = ["done"]\non = { go = "next" }'),
                     "go")

    def test_an_unknown_verdict_is_refused(self):
        self.refused(WORKER.format(p="p").replace('"done"', '"maybe"'), "maybe")

    def test_escalate_has_no_route(self):
        self.refused(WORKER.format(p="p") + REVIEWER.format(p="p").replace(
            'no_go = "worker"', 'no_go = "worker", escalate = "worker"'), "escalate")

    def test_a_brief_found_nowhere_is_refused(self):
        self.refused(WORKER.format(p="p").replace("roles/worker.md", "roles/nowhere.md"), "nowhere.md")

    def test_an_unknown_pool_rule_or_key_or_on_limit_is_refused(self):
        self.refused(WORKER.format(p="p").replace('verdicts', 'pool_rule = "luck"\nverdicts'), "luck")
        self.refused(WORKER.format(p="p").replace('verdicts', 'colour = "red"\nverdicts'), "colour")
        self.refused(WORKER.format(p="p").replace('verdicts', 'on_limit = "shrug"\nverdicts'), "shrug")

    def test_a_round_limit_is_a_positive_integer(self):
        for bad in ("0", "-1", '"two"', "true"):
            self.refused(WORKER.format(p="p").replace('verdicts', f'round_limit = {bad}\nverdicts'), "round_limit")

    # --- the decision on a role's result ---

    def decide(self, role, metadata, failures=0, graph=None):
        return roles.decide(graph or self.machine().projects["a"].roles, role, metadata, failures)

    def test_a_missing_verdict_fails_the_attempt_and_the_role_runs_again(self):
        for metadata in (None, {}, {"verdict": None}, {"summary": "done"}):
            outcome = self.decide("worker", metadata)
            self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("retry", "worker", True), metadata)

    def test_another_verdict_than_the_roles_own_fails_the_attempt(self):
        outcome = self.decide("worker", {"verdict": "go"})
        self.assertEqual((outcome.kind, outcome.failed), ("retry", True))
        self.assertEqual(self.decide("reviewer", {"verdict": "done"}).kind, "owner_item")

    def test_a_missing_verdict_reaching_the_round_limit_is_an_owner_item(self):
        graph = self.graph(WORKER.format(p="p").replace("verdicts", "round_limit = 3\nverdicts"))
        self.assertEqual(roles.decide(graph, "worker", {}, 0).kind, "retry")
        self.assertEqual(roles.decide(graph, "worker", {}, 1).kind, "retry")
        outcome = roles.decide(graph, "worker", {}, 2)
        self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("owner_item", None, True))

    def test_a_round_limit_of_one_makes_the_first_missing_verdict_an_owner_item(self):
        graph = self.graph(WORKER.format(p="p").replace("verdicts", "round_limit = 1\nverdicts"))
        self.assertEqual(roles.decide(graph, "worker", {}, 0).kind, "owner_item")

    def test_a_good_verdict_routes_by_the_graph(self):
        outcome = self.decide("worker", {"verdict": "done"})
        self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("route", "reviewer", False))
        outcome = self.decide("reviewer", {"verdict": "go"})
        self.assertEqual((outcome.kind, outcome.role), ("done", None))

    def test_no_go_sends_the_work_back_until_the_round_limit_then_it_is_an_owner_item(self):
        outcome = self.decide("reviewer", {"verdict": "no_go"})
        self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("route", "worker", True))
        limit = self.decide("reviewer", {"verdict": "no_go"}, failures=review_cap.ROUNDS)
        self.assertEqual((limit.kind, limit.role), ("owner_item", None))

    def test_escalate_wakes_the_orchestrator_at_any_count(self):
        for failures in (0, 5):
            outcome = self.decide("reviewer", {"verdict": "escalate"}, failures=failures)
            self.assertEqual((outcome.kind, outcome.role), ("escalate", None))

    # --- the architect: started by a split result, outside the chain ---

    ARCHITECT = '''
[role_presets.p.architect]
brief = "roles/architect.md"
trigger = "split"
pool_rule = "other_account"
verdicts = ["done", "no_go"]
on = { no_go = "worker" }
round_limit = 2
'''
    SPLITTING_WORKER = WORKER.format(p="p").replace('["done"]', '["done", "split"]')

    def test_the_default_has_an_architect_outside_the_chain_and_a_worker_that_can_split(self):
        graph = self.machine().projects["a"].roles
        architect = graph.role("architect")
        self.assertEqual(list(graph.roles), ["worker", "reviewer"])
        self.assertEqual([r.name for r in graph.enabled()], ["worker", "reviewer"])
        self.assertEqual((architect.trigger, architect.after, architect.verdicts), ("split", None, ("done", "no_go")))
        self.assertEqual(graph.role("worker").verdicts, ("done", "split"))
        self.assertEqual(graph.route("architect", "no_go").name, "worker")
        self.assertIsNone(graph.route("architect", "done"))
        self.assertIsNone(graph.successor("architect"))
        self.assertEqual(graph.triggered("split").name, "architect")

    def test_the_shipped_architect_brief_resolves(self):
        found = roles.brief_path(self.machine().projects["a"].roles.role("architect"), self.dir)
        self.assertEqual(found, ROOT / "singlepane" / "defaults" / "roles" / "architect.md")
        self.assertTrue(found.read_text().strip())

    def test_a_split_result_leads_to_the_architect_at_any_count(self):
        for failures in (0, 5):
            outcome = self.decide("worker", {"verdict": "split", "parts": ["a", "b"]}, failures=failures)
            self.assertEqual((outcome.kind, outcome.role), ("split", "architect"))

    def test_the_architects_verdicts_route_by_the_graph(self):
        self.assertEqual(self.decide("architect", {"verdict": "done"}).kind, "done")
        refused = self.decide("architect", {"verdict": "no_go"})
        self.assertEqual((refused.kind, refused.role, refused.failed), ("route", "worker", True))
        self.assertEqual(self.decide("architect", {"verdict": "no_go"}, failures=2).kind, "owner_item")
        self.assertEqual(self.decide("architect", {}).kind, "retry")

    def test_a_preset_may_have_a_triggered_role_next_to_the_chain(self):
        graph = self.graph(self.SPLITTING_WORKER + REVIEWER.format(p="p") + self.ARCHITECT)
        self.assertEqual(list(graph.roles), ["worker", "reviewer"])
        self.assertEqual(graph.triggered("split").name, "architect")

    def test_split_has_no_route_in_on(self):
        self.refused(WORKER.format(p="p").replace('verdicts = ["done"]', 'verdicts = ["done", "split"]\non = { split = "worker" }'),
                     "split")

    def test_a_trigger_names_a_known_trigger_and_no_predecessor(self):
        self.refused(self.SPLITTING_WORKER + REVIEWER.format(p="p") + self.ARCHITECT.replace('"split"\npool', '"always"\npool'),
                     "trigger")
        self.refused(self.SPLITTING_WORKER + REVIEWER.format(p="p") + self.ARCHITECT.replace(
            'trigger = "split"', 'trigger = "split"\nafter = "worker"'), "after")

    def test_a_preset_whose_worker_splits_needs_a_role_triggered_by_it(self):
        self.refused(self.SPLITTING_WORKER + REVIEWER.format(p="p"), "split")

    def test_a_brief_of_a_triggered_role_found_nowhere_is_refused(self):
        self.refused(self.SPLITTING_WORKER + REVIEWER.format(p="p") + self.ARCHITECT.replace("architect.md", "nowhere.md"),
                     "nowhere.md")


if __name__ == "__main__":
    unittest.main()
