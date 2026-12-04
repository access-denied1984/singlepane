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
verdicts = [{{ name = "done", effect = "positive" }}]
on = {{ done = "deliver" }}
'''
REVIEWER = '''
[role_presets.{p}.reviewer]
brief = "roles/reviewer.md"
after = "worker"
pool_rule = "other_account"
verdicts = [{{ name = "go", effect = "positive" }}, {{ name = "no_go", effect = "negative" }},
            {{ name = "escalate", effect = "neutral" }}]
on = {{ go = "deliver", no_go = "worker", escalate = "boss" }}
round_limit = 1
on_limit = "boss"
'''
BOSS = '''
[role_presets.{p}.boss]
brief = "roles/worker.md"
trigger = "route"
verdicts = [{{ name = "again", effect = "neutral" }}, {{ name = "ship", effect = "positive" }},
            {{ name = "ask", effect = "neutral" }}]
on = {{ again = "worker", ship = "deliver", ask = "owner" }}
'''
FULL = WORKER.replace('on = {{ done = "deliver" }}', 'on = {{ done = "reviewer" }}')


def preset(p="p"):
    return FULL.format(p=p) + REVIEWER.format(p=p) + BOSS.format(p=p)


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
        self.assertEqual((graph.name, [r.name for r in graph.enabled()]), ("default", ["worker", "reviewer", "qa"]))
        self.assertIs(graph, machine.role_presets["default"])

    def test_the_default_preset_has_the_routes_of_the_workflow(self):
        graph = self.machine().projects["a"].roles
        worker, reviewer, orchestrator = graph.role("worker"), graph.role("reviewer"), graph.role("orchestrator")
        self.assertEqual((graph.first().name, graph.successor("worker").name, graph.successor("reviewer").name,
                          graph.successor("qa")), ("worker", "reviewer", "qa", None))
        self.assertEqual((worker.verdicts, worker.pool_rule), (("done", "ask_owner", "split"), "least_busy"))
        self.assertEqual(worker.on, {"done": "reviewer", "ask_owner": "owner", "split": "architect"})
        self.assertEqual((reviewer.verdicts, reviewer.pool_rule), (("go", "no_go", "escalate"), "other_account"))
        self.assertEqual(reviewer.on, {"go": "qa", "no_go": "worker", "escalate": "orchestrator"})
        self.assertEqual(reviewer.round_limit, review_cap.ROUNDS)
        self.assertEqual((reviewer.after, reviewer.on_limit, reviewer.enabled), ("worker", "orchestrator", True))
        self.assertEqual(orchestrator.trigger, "route")
        self.assertEqual(orchestrator.on, {"fix_now": "worker", "accept": "qa", "separate_card": "deliver",
                                           "ask_owner": "owner"})
        self.assertEqual([reviewer.effect(v) for v in reviewer.verdicts], ["positive", "negative", "neutral"])

    def test_the_default_preset_has_the_role_qa_that_takes_a_stand(self):
        qa = self.machine().projects["a"].roles.role("qa")
        self.assertEqual((qa.trigger, qa.after, qa.stand), ("chain", "reviewer", True))
        self.assertEqual(qa.verdicts, ("pass", "fail"))
        self.assertEqual([qa.effect(v) for v in qa.verdicts], ["positive", "negative"])
        self.assertEqual(qa.on, {"pass": "deliver", "fail": "worker"})

    def test_the_other_default_roles_take_no_stand(self):
        graph = self.machine().projects["a"].roles
        self.assertEqual([graph.role(n).stand for n in ("worker", "reviewer", "orchestrator")], [False] * 3)

    def test_stand_is_true_or_false(self):
        self.refused(WORKER.format(p="p").replace('on = { done = "deliver" }', 'on = { done = "deliver" }\nstand = "yes"'), "stand is true or false")

    def test_the_default_preset_is_in_the_roles_table_of_workflow_toml(self):
        with (ROOT / "singlepane" / "defaults" / "workflow.toml").open("rb") as handle:
            table = tomllib.load(handle)["roles"]
        self.assertEqual(set(table["default"]), {"worker", "reviewer", "qa", "orchestrator", "architect"})
        self.assertFalse((ROOT / "singlepane" / "defaults" / "role_presets.toml").exists())

    def test_the_shipped_briefs_exist_and_resolve_when_the_config_repository_has_none(self):
        empty = self.dir / "empty"
        empty.mkdir()
        for name in ("worker", "reviewer", "qa", "orchestrator", "architect"):
            role = self.machine().projects["a"].roles.role(name)
            found = roles.brief_path(role, empty)
            self.assertEqual(found.parent, ROOT / "singlepane" / "defaults" / "roles")
            self.assertTrue(found.read_text().strip())

    def test_the_shipped_briefs_say_finish_with_a_verdict_and_never_block(self):
        for name in ("worker", "reviewer", "qa", "orchestrator", "architect"):
            text = (ROOT / "singlepane" / "defaults" / "roles" / f"{name}.md").read_text()
            self.assertIn("verdict", text)
            self.assertNotIn("block the task with", text)

    def test_the_shipped_defaults_ship_with_the_package(self):
        with (ROOT / "pyproject.toml").open("rb") as handle:
            data = tomllib.load(handle)["tool"]["setuptools"]["package-data"]["singlepane"]
        self.assertIn("defaults/roles/*.md", data)
        self.assertIn("defaults/*.toml", data)

    def test_a_brief_in_the_config_repository_wins_over_the_shipped_one(self):
        role = self.machine().projects["a"].roles.role("worker")
        self.assertEqual(roles.brief_path(role, CONFIG_REPO), CONFIG_REPO / "roles" / "worker.md")

    # --- presets from settings ---

    def test_a_second_preset_with_other_role_names_and_verdicts_loads(self):
        graph = self.graph(preset())
        self.assertEqual([r.name for r in graph.enabled()], ["worker", "reviewer"])
        self.assertEqual(graph.role("boss").trigger, "route")
        self.assertEqual([graph.role("boss").effect(v) for v in ("again", "ship", "ask")],
                         ["neutral", "positive", "neutral"])

    def test_a_route_reaches_a_role_deliver_end_or_owner(self):
        graph = self.graph(preset())
        self.assertEqual((graph.route("reviewer", "escalate").kind, graph.route("reviewer", "escalate").role),
                         ("route", "boss"))
        self.assertEqual(graph.route("reviewer", "go").kind, "deliver")
        self.assertEqual(graph.route("boss", "ask").kind, "owner")
        self.assertEqual(graph.route("boss", "again").role, "worker")
        ending = self.graph(preset().replace('ship = "deliver"', 'ship = "end"'))
        self.assertEqual(ending.route("boss", "ship").kind, "end")

    def test_an_extra_chain_role_follows_its_predecessor(self):
        graph = self.graph(preset() + '''
[role_presets.p.docs]
brief = "roles/worker.md"
after = "reviewer"
verdicts = [{ name = "done", effect = "positive" }]
on = { done = "deliver" }
'''.replace("go = \"deliver\"", ""))
        self.assertEqual([r.name for r in graph.enabled()], ["worker", "reviewer", "docs"])
        self.assertEqual(graph.successor("reviewer").name, "docs")

    def test_a_project_without_a_reviewer(self):
        graph = self.graph(WORKER.format(p="p"))
        self.assertEqual([r.name for r in graph.enabled()], ["worker"])
        self.assertEqual(graph.route("worker", "done").kind, "deliver")

    def test_a_disabled_chain_role_is_skipped_to_its_successor(self):
        text = preset() + '''
[role_presets.p.docs]
brief = "roles/worker.md"
after = "reviewer"
verdicts = [{ name = "done", effect = "positive" }]
on = { done = "deliver" }
'''
        graph = self.graph(text.replace('round_limit = 1', 'round_limit = 1\nenabled = false'))
        self.assertEqual([r.name for r in graph.enabled()], ["worker", "docs"])
        self.assertEqual(graph.route("worker", "done").role, "docs")

    def test_a_disabled_last_role_ends_the_chain_and_a_disabled_first_role_is_not_first(self):
        graph = self.graph(FULL.format(p="p") + REVIEWER.format(p="p").replace("round_limit = 1", "enabled = false") + BOSS.format(p="p"))
        self.assertEqual(graph.route("worker", "done").kind, "end")
        graph = self.graph(FULL.format(p="p").replace('verdicts', 'enabled = false\nverdicts') + REVIEWER.format(p="p") + BOSS.format(p="p"))
        self.assertEqual(graph.first().name, "reviewer")

    def test_a_machine_preset_named_default_replaces_the_shipped_one(self):
        machine = self.machine(WORKER.format(p="default"))
        self.assertEqual([r.name for r in machine.projects["a"].roles.enabled()], ["worker"])

    def test_a_machine_preset_replaces_the_shared_one_of_the_same_name_whole(self):
        shared = self.dir / "harness.toml"
        shared.write_text(preset() + WORKER.format(p="other"))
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
verdicts = [{ name = "done", effect = "positive" }]
on = { done = "deliver" }
''')
        self.assertEqual([r.name for r in machine.projects["a"].roles.enabled()], ["worker"])
        self.assertEqual(machine.projects["a"].roles.name, "a")

    # --- refused at load ---

    def test_an_unknown_preset_is_refused(self):
        with self.assertRaises(config.ConfigError) as caught:
            self.machine(project='role_preset = "nope"\n')
        self.assertIn("nope", str(caught.exception))

    def test_a_cycle_outside_on_is_refused(self):
        self.refused(FULL.format(p="p").replace('brief', 'after = "reviewer"\nbrief') + REVIEWER.format(p="p") + BOSS.format(p="p"),
                     "p", "cycle")

    def test_a_loop_through_on_is_not_a_cycle(self):
        self.assertEqual(self.graph(preset()).route("reviewer", "no_go").role, "worker")

    def test_a_role_that_names_a_missing_predecessor_is_refused(self):
        self.refused(preset().replace('after = "worker"', 'after = "ghost"'), "ghost")

    def test_an_unknown_target_is_refused_at_load(self):
        self.refused(preset().replace('no_go = "worker"', 'no_go = "ghost"'), "ghost", "on.no_go")
        self.refused(preset().replace('on_limit = "boss"', 'on_limit = "ghost"'), "ghost", "on_limit")
        self.refused(preset().replace('ask = "owner"', 'ask = "nobody"'), "nobody")

    def test_a_target_is_a_role_deliver_end_or_owner_and_next_is_gone(self):
        self.refused(preset().replace('done = "reviewer"', 'done = "next"'), "next")

    def test_a_role_may_not_be_named_like_a_target(self):
        self.refused(preset() + WORKER.format(p="p").replace("worker", "owner"), "owner")

    def test_a_target_that_is_a_disabled_route_role_is_refused(self):
        self.refused(preset().replace('trigger = "route"', 'trigger = "route"\nenabled = false'), "disabled", "boss")

    def test_several_chain_roles_after_the_same_predecessor_are_refused(self):
        self.refused(preset() + '''
[role_presets.p.qa]
brief = "roles/worker.md"
after = "worker"
verdicts = [{ name = "pass", effect = "positive" }]
on = { pass = "deliver" }
''', "worker", "same")

    def test_several_first_roles_are_refused(self):
        self.refused(preset() + '''
[role_presets.p.other]
brief = "roles/worker.md"
verdicts = [{ name = "done", effect = "positive" }]
on = { done = "deliver" }
''', "first")

    def test_a_preset_with_no_enabled_role_is_refused(self):
        self.refused(WORKER.format(p="p").replace('verdicts', 'enabled = false\nverdicts'), "enabled")

    def test_a_preset_without_a_chain_role_is_refused(self):
        self.refused(BOSS.format(p="p").replace("again = \"worker\"", "again = \"deliver\""), "chain")

    def test_a_verdict_with_no_route_is_refused(self):
        self.refused(preset().replace('no_go = "worker", ', ''), "no_go")

    def test_an_on_key_that_is_not_one_of_the_roles_verdicts_is_refused(self):
        self.refused(WORKER.format(p="p").replace('on = { done = "deliver" }', 'on = { done = "deliver", go = "deliver" }'),
                     "go")

    def test_verdicts_are_tables_with_an_effect(self):
        self.refused(WORKER.format(p="p").replace('{ name = "done", effect = "positive" }', '"done"'), "verdicts")
        self.refused(WORKER.format(p="p").replace('effect = "positive"', 'effect = "great"'), "great")
        self.refused(WORKER.format(p="p").replace('{ name = "done", effect = "positive" }',
                                                  '{ name = "done", effect = "positive" }, { name = "done", effect = "neutral" }'),
                     "twice")

    def test_a_trigger_is_chain_route_or_event(self):
        self.refused(WORKER.format(p="p").replace('verdicts', 'trigger = "whenever"\nverdicts'), "whenever")
        self.refused(preset().replace('trigger = "route"', 'trigger = "event"\nafter = "worker"'), "after")

    def test_an_event_role_loads(self):
        graph = self.graph(preset().replace('trigger = "route"', 'trigger = "event"'))
        self.assertEqual(graph.role("boss").trigger, "event")

    def test_a_brief_found_nowhere_is_refused(self):
        self.refused(WORKER.format(p="p").replace("roles/worker.md", "roles/nowhere.md"), "nowhere.md")

    def test_an_unknown_pool_rule_or_key_is_refused(self):
        self.refused(WORKER.format(p="p").replace('verdicts', 'pool_rule = "luck"\nverdicts'), "luck")
        self.refused(WORKER.format(p="p").replace('verdicts', 'colour = "red"\nverdicts'), "colour")

    def test_a_round_limit_is_a_positive_integer(self):
        for bad in ("0", "-1", '"two"', "true"):
            self.refused(WORKER.format(p="p").replace('verdicts', f'round_limit = {bad}\nverdicts'), "round_limit")

    def test_no_verdict_name_is_known_to_the_code(self):
        source = (ROOT / "singlepane" / "settings" / "roles.py").read_text()
        for name in ("escalate", "no_go", "\"go\"", "\"done\"", "\"pass\"", "\"fail\""):
            self.assertNotIn(name, source.split('"""', 2)[2], name)

    # --- the decision on a role's result ---

    def decide(self, role, metadata, failures=0, graph=None):
        return roles.decide(graph or self.graph(preset()), role, metadata, failures)

    def test_a_missing_verdict_fails_the_attempt_and_the_role_runs_again(self):
        for metadata in (None, {}, {"verdict": None}, {"summary": "done"}):
            outcome = self.decide("worker", metadata)
            self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("retry", "worker", True), metadata)

    def test_another_verdict_than_the_roles_own_fails_the_attempt(self):
        outcome = self.decide("worker", {"verdict": "go"})
        self.assertEqual((outcome.kind, outcome.failed), ("retry", True))
        self.assertEqual(self.decide("reviewer", {"verdict": "done"}, failures=1).kind, "route")

    def test_a_failed_attempt_at_the_round_limit_follows_on_limit(self):
        graph = self.graph(preset().replace('on = { done = "reviewer" }', 'on = { done = "reviewer" }\nround_limit = 3\non_limit = "boss"'))
        self.assertEqual(roles.decide(graph, "worker", {}, 0).kind, "retry")
        self.assertEqual(roles.decide(graph, "worker", {}, 1).kind, "retry")
        outcome = roles.decide(graph, "worker", {}, 2)
        self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("route", "boss", True))

    def test_the_default_on_limit_is_the_owner(self):
        graph = self.graph(WORKER.format(p="p").replace("verdicts", "round_limit = 1\nverdicts"))
        outcome = roles.decide(graph, "worker", {}, 0)
        self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("owner", None, True))

    def test_a_good_verdict_routes_by_the_graph(self):
        outcome = self.decide("worker", {"verdict": "done"})
        self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("route", "reviewer", False))
        outcome = self.decide("reviewer", {"verdict": "go"})
        self.assertEqual((outcome.kind, outcome.role), ("deliver", None))

    def test_a_negative_verdict_routes_on_until_the_round_limit_then_follows_on_limit(self):
        outcome = self.decide("reviewer", {"verdict": "no_go"})
        self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("route", "worker", True))
        limit = self.decide("reviewer", {"verdict": "no_go"}, failures=review_cap.ROUNDS)
        self.assertEqual((limit.kind, limit.role), ("route", "boss"))

    def test_a_neutral_verdict_follows_its_route_at_any_count(self):
        for failures in (0, 5):
            outcome = self.decide("reviewer", {"verdict": "escalate"}, failures=failures)
            self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("route", "boss", False))

    def test_the_route_is_the_tables_whatever_the_verdict_is_called(self):
        graph = self.graph(preset().replace("escalate", "stuck"))
        self.assertEqual(roles.decide(graph, "reviewer", {"verdict": "stuck"}).role, "boss")


if __name__ == "__main__":
    unittest.main()
