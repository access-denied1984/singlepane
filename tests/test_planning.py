"""`harness tick` plans from a neutral port: the same graph behind a Forgejo adapter and a neutral fake tracker gives the same
order and the same reason for every card that waits. The planner never sees a status, a label scheme or a PR."""
import dataclasses
import json
import tempfile
import unittest

import pytest
from pathlib import Path
from unittest import mock

import tomllib
from collections import Counter
from types import SimpleNamespace

from conftest import CONFIG_REPO
from singlepane.adapters.forgejo import client as forgejo_client
from singlepane import cli
from singlepane.settings import config, workflow as workflow_doc
from singlepane.core import controls, delivery, planning, queue_intents
from singlepane.ports import tracker
from singlepane.adapters.forgejo.forgejo_plan import ForgejoPort
from fakes.acme_tracker import Acme, AcmePort
from test_forgejo_workflow import FlowCase

ENTRIES = [{"kind": "epic", "project": "p", "name": "E"}]
SKIP, BUSY = {5}, {6}

# one graph, written once; (number, state, blockers, kind)
#   2 free      3 after 2      4 after the open outside card 9      5 skipped by the owner     6 has a run
#   7 <-> 8 a cycle            10 not ready     11 held by someone else   12 carries the skip label
#   13 finished     14 after 13
EXPECTED = planning.Plan(
    order=[2, 3, 4, 6, 10, 11, 13, 14],
    ready=[2, 14],
    waiting={3: planning.Wait("blocked", (2,)), 4: planning.Wait("external-blocker", (9,)),
             5: planning.Wait("skipped"), 6: planning.Wait("busy"), 7: planning.Wait("cycle"),
             8: planning.Wait("cycle"), 10: planning.Wait("not-ready"), 11: planning.Wait("owned"),
             12: planning.Wait("skipped")},
    cycles={"E": [7, 8]}, denied=None)


class ForgejoGraph(FlowCase):
    """The same graph as issues, relations and labels of the acme process."""

    def setUp(self):
        super().setUp()
        self.server.add_label("модуль/frontend")
        epic = self.add("E-0", "idea")                                  # #1
        self.assertEqual(epic, 1)
        numbers = {}
        spec = [(2, "ready"), (3, "ready"), (4, "ready"), (5, "ready"), (6, "ready"), (7, "ready"), (8, "ready"),
                (9, None), (10, "idea"), (11, "ready"), (12, "ready"), (13, "done"), (14, "ready")]
        for number, status in spec:
            body = None
            if number == 11:
                body = self.body("\n").replace("\n\n", "\nИсполнитель: hermes:other\n\n", 1)
            made = self.add(f"C-{number}", status or "ready", body=body, parent=None if number == 9 else epic,
                            state="closed" if number == 13 else "open")
            self.assertEqual(made, number)
        self.server.issues[12]["labels"].append(self.server.labels["модуль/frontend"])
        self.server.deps[3] = [2]
        self.server.deps[4] = [9]
        self.server.deps[7] = [8]
        self.server.deps[8] = [7]
        self.server.deps[14] = [13]

    def port(self):
        return ForgejoPort(self.flow(), watch=("модуль/frontend",))

    def entries(self):
        return [{"kind": "epic", "project": "p", "name": "1"}]


class SamePlan(ForgejoGraph):
    def test_one_graph_two_ports_one_plan(self):
        forgejo = planning.plan(self.port(), self.entries(), skip=SKIP, busy=BUSY, skip_tags={"модуль/frontend"})
        acme = planning.plan(AcmePort(watch=("frontend",)), ENTRIES, skip=SKIP, busy=BUSY,
                              skip_tags={"frontend"})
        self.assertEqual(list(forgejo.cycles), ["1"])      # an epic is named as its tracker names it
        self.assertEqual(sorted(forgejo.titles), sorted(acme.titles))       # titles are each tracker's own text
        self.assertEqual(dataclasses.replace(forgejo, cycles={"E": forgejo.cycles["1"]}, titles={}), EXPECTED)
        self.assertEqual(dataclasses.replace(acme, titles={}), EXPECTED)

    def test_an_open_blocker_whose_work_is_in_the_batch_branch_does_not_hold_a_card(self):
        self.server.deps[3] = [2]
        port = ForgejoPort(self.flow(probe=lambda flow, task, tasks=None: task.number == 2), watch=("модуль/frontend",))
        plan = planning.plan(port, self.entries())
        self.assertIn(3, plan.ready)
        self.assertNotIn(3, plan.waiting)

    def test_a_denied_read_is_one_normalized_reason_and_plans_nothing(self):
        self.server.refusals[("GET", "/issues")] = (403, "token has no issue read")
        forgejo = planning.plan(self.port(), self.entries())
        acme = planning.plan(AcmePort(deny=403), ENTRIES)
        self.assertEqual(forgejo, acme)
        self.assertEqual(forgejo, planning.Plan([], [], {}, {}, denied="scope"))

    def test_a_card_listed_twice_is_tried_once_at_its_first_place(self):
        entries = [{"kind": "card", "project": "p", "number": 14}, *self.entries(),
                   {"kind": "card", "project": "p", "number": 2}]
        plan = planning.plan(self.port(), entries)
        self.assertEqual(plan.order[0], 14)
        self.assertEqual(sorted(plan.order), sorted(set(plan.order)))

    def test_a_skipped_card_still_holds_the_cards_it_blocks(self):
        plan = planning.plan(self.port(), self.entries(), skip={2})
        self.assertEqual(plan.waiting[3], planning.Wait("blocked", (2,)))

    def test_a_card_whose_start_failed_is_told_apart_from_one_with_a_run(self):
        plan = planning.plan(self.port(), self.entries(), busy={6}, failed={2})
        self.assertEqual((plan.waiting[6], plan.waiting[2]), (planning.Wait("busy"), planning.Wait("failed")))

    def test_the_reason_does_not_depend_on_which_queue_entry_names_the_card_first(self):
        card = {"kind": "card", "project": "p", "number": 3}
        first = planning.plan(self.port(), [card, *self.entries()]).waiting[3]
        second = planning.plan(self.port(), [*self.entries(), card]).waiting[3]
        self.assertEqual(first, second)
        self.assertEqual(first, planning.Wait("blocked", (2,)))

    def test_a_delivery_that_admits_an_open_blocker_lifts_the_wait_and_hands_back_what_it_prepared(self):
        class Stacks:
            def admit(self, number, held):
                return planning.Admission(True, ["a stack"]) if held == (2,) else planning.Admission(not held)
        plan = planning.plan(self.port(), self.entries(), Stacks())
        self.assertIn(3, plan.ready)
        self.assertEqual(plan.prepared[3], ["a stack"])

    def test_a_delivery_that_refuses_with_its_own_reason_is_the_reason_shown(self):
        class Refuses:
            def admit(self, number, held):
                return planning.Admission(False, reason="stack") if held else planning.Admission(True)
        self.assertEqual(planning.plan(self.port(), self.entries(), Refuses()).waiting[3], planning.Wait("stack", (2,)))

    def test_every_card_is_read_from_the_port_once(self):
        port = self.port()
        reads = Counter()
        real = port.card
        port.card = lambda number: reads.update([number]) or real(number)
        entries = [{"kind": "card", "project": "p", "number": 3}, *self.entries(),
                   {"kind": "card", "project": "p", "number": 14}]
        planning.plan(port, entries)
        self.assertEqual({n: c for n, c in reads.items() if c > 1}, {})
        self.assertIn(3, reads)


class Picker(ForgejoGraph):
    """The owner's queue picker reads the same port: its epics (named as the queue names them) and its open cards."""

    def test_the_epics_and_open_cards_of_a_forgejo_project(self):
        port = self.port()
        self.assertEqual(port.epics(), [{"name": "1", "title": "E-0 — e-0", "total": 12, "completed": 1}])
        cards = port.open_cards()
        self.assertEqual([c["number"] for c in cards], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14])
        self.assertEqual(cards[0], {"number": 1, "title": "E-0 — e-0", "status": "idea"})

    def test_a_closed_card_with_subtasks_is_not_offered_as_an_epic(self):
        closed = self.add("E-closed", "done", state="closed")
        self.add("C-under-closed", "done", parent=closed, state="closed")
        self.assertEqual([e["name"] for e in self.port().epics()], ["1"])

    def test_a_neutral_project_keeps_its_picker_rows(self):
        port = AcmePort()
        port.epic_rows = [{"name": "E", "total": 3, "completed": 1}]
        port.card_rows = [{"number": 2, "title": "t", "status": "to-do"}]
        self.assertEqual(port.epics(), [{"name": "E", "total": 3, "completed": 1}])
        self.assertEqual(port.open_cards(), [{"number": 2, "title": "t", "status": "to-do"}])

    def test_the_tracker_command_prints_the_port_rows(self):
        machine = config.Machine({}, {}, None, {"acme": config.Project(name="acme", repo="/r", key="ACME")})
        out = []
        with mock.patch.object(cli.planning, "build_port", return_value=self.port()), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(a[0])):
            cli.run_tracker_command(machine, "acme", "epics", True)
        self.assertEqual(json.loads(out[0])[0]["name"], "1")


class Order(unittest.TestCase):
    def test_a_card_comes_after_the_cards_that_block_it_and_ties_go_by_number(self):
        cards = [{"number": 3, "deps": [2]}, {"number": 1, "deps": []}, {"number": 2, "deps": [1]},
                 {"number": 5, "deps": []}]
        self.assertEqual(planning.order(cards), ([1, 2, 3, 5], []))

    def test_ties_go_by_the_order_the_project_asks_for(self):
        cards = [{"number": 1, "deps": [], "order": "2026-02-01"}, {"number": 2, "deps": [], "order": "2026-01-01"},
                 {"number": 3, "deps": [2], "order": "2025-01-01"}]
        self.assertEqual(planning.order(cards), ([2, 3, 1], []))

    def test_a_card_with_no_order_is_placed_by_its_number(self):
        self.assertEqual(planning.order([{"number": 2, "deps": []}, {"number": 1, "deps": [], "order": None}]),
                         ([1, 2], []))

    def test_a_cycle_is_reported_and_its_cards_are_left_out(self):
        cards = [{"number": 1, "deps": [2]}, {"number": 2, "deps": [1]}, {"number": 3, "deps": []}]
        self.assertEqual(planning.order(cards), ([3], [1, 2]))


class Assembly(unittest.TestCase):
    """The port comes from the tracker client the existing registry builds; what a project may do is its delivery."""

    def project(self, **fields):
        return config.Project(name="p", repo="/r", key="P", **fields)

    def test_the_port_comes_from_the_tracker_the_registry_builds(self):
        class Client:
            def planning_port(self, project):
                return ("port", project.name)
        tracker.FACTORIES["fake-tracker"] = lambda project: Client()
        self.addCleanup(tracker.FACTORIES.pop, "fake-tracker")
        self.assertEqual(planning.build_port(self.project(tracker="fake-tracker")), ("port", "p"))

    def test_a_tracker_that_cannot_plan_has_no_port(self):
        tracker.FACTORIES["mute-tracker"] = lambda project: object()
        self.addCleanup(tracker.FACTORIES.pop, "mute-tracker")
        with self.assertRaises(planning.PortError):
            planning.build_port(self.project(tracker="mute-tracker"))

    def test_the_forgejo_tracker_builds_its_own_port(self):
        project = self.project(skip_labels=("x",), statuses={"merged": "done"})
        statuses = tomllib.loads((CONFIG_REPO / "projects" / "acme.toml").read_text())["statuses"]
        flow = forgejo_client.WorkflowForgejo("http://127.0.0.1:1/api/v1/repos/o/r", "t", None, statuses, "/r")
        self.assertIsInstance(flow.planning_port(project), ForgejoPort)
        by_creation = dataclasses.replace(project, workflow=workflow_doc.build(
            project={"limits": {"queue": {"order_fallback": "created"}}}, project_name="p"))
        self.assertEqual(flow.planning_port(project).order_fallback, "number")
        self.assertEqual(flow.planning_port(by_creation).order_fallback, "created")
        with self.assertRaises(planning.PortError):                # a flat Forgejo project has no card process to plan
            planning.build_port(self.project(tracker="forgejo", token_file=self.token(), api="http://127.0.0.1:1/api/v1/repos/o/r"))

    def token(self):
        path = Path(tempfile.mkdtemp()) / "token"
        path.write_text("t\n")
        self.addCleanup(path.unlink)
        return str(path)

    def test_what_a_project_may_do_is_its_delivery_not_its_tracker_or_process(self):
        self.assertFalse(delivery.acts(self.project(tracker="acme", delivery="preview")))
        self.assertFalse(delivery.acts(self.project(tracker="forgejo", delivery="ship")))      # unknown: not acted on
        self.assertTrue(delivery.acts(self.project(tracker="forgejo", statuses={"events": {}, "definitions": {}, "form": {}},
                                                    delivery="pr")))
        self.assertTrue(delivery.acts(self.project(tracker="acme")))                           # the old default stays
        self.assertFalse(delivery.acts(self.project(tracker="acmetrack", delivery="preview")))
        self.assertTrue(delivery.acts(self.project(tracker="acmetrack")))

    def test_the_shipped_acme_project_only_previews(self):
        directory = Path(tempfile.mkdtemp())
        machine = directory / "machine.toml"
        machine.write_text('[pools.c]\nclient = "claude"\n[projects.acme]\nrepo = "/r"\nkey = "ACME"\n')
        loaded = config.load(path=machine, shared=None, projects_dir=CONFIG_REPO / "projects")
        self.assertEqual(loaded.projects["acme"].delivery, "preview")
        self.assertFalse(delivery.acts(loaded.projects["acme"]))

    def test_a_missing_pr_list_is_no_permission(self):
        for prs in ([], [{"number": 1, "title": "x", "headRefName": "feat/noo-2/x", "baseRefName": "m"}]):
            ways = delivery.for_project(self.project(delivery="preview"), prs)
            self.assertEqual(ways.admit(3, (2,)), planning.Admission(False))
            self.assertEqual(ways.busy(), frozenset())


class Adapters(unittest.TestCase):
    def test_nothing_depends_on_what_it_must_not(self):
        root = Path(planning.__file__).parent.parent
        for name, banned in (("adapters/forgejo/forgejo_plan.py", ("delivery",)),
                             ("core/planning.py", ("forgejo", "delivery", "gh ", "pull")),
                             ("core/delivery.py", ("tracker", "forgejo", "forgejo_plan"))):
            code = [line for line in (root / name).read_text().splitlines()
                    if line.startswith(("import ", "from "))]
            for word in banned:
                self.assertFalse([line for line in code if word in line.lower()], (name, word))

    def test_the_planner_carries_no_pull_request_data(self):
        text = (Path(planning.__file__)).read_text()
        for word in ("headRefName", "baseRefName", "pr_cards", "top_of_chain", "subprocess"):
            self.assertNotIn(word, text)


class Tick(ForgejoGraph):
    """The existing `run_tick` over a acme-shaped project: it shows the plan and does nothing else."""

    def run_tick(self, dry_run, as_json=True, port=None, keep_port=False):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(work, ignore_errors=True))
        mode, controls_file = work / "mode.json", work / "controls.json"
        queue_intents.save(queue_intents.of_machine(controls_file), [{"kind": "epic", "project": "acme", "name": "1"}], now=0.0)
        controls.update(controls_file,
                        jobs={"comments_to_me": True, "stack_sync": True}, skip=[
            {"project": "acme", "number": 5}])
        project = config.Project(name="acme", repo=str(work), key="ACME", tracker="forgejo", api=self.api,
                                 statuses={"events": {}}, token_file=None, delivery="preview",
                                 skip_labels=("модуль/frontend",))
        machine = config.Machine({}, {}, None, {"acme": project})
        calls = []
        tracker_flow = self.flow()
        forbidden = mock.Mock(side_effect=AssertionError("effect"))
        with mock.patch.object(cli, "controls_path_of_mode", return_value=controls_file), \
                mock.patch.object(cli, "state_dir_of", return_value=work / "state"), \
                mock.patch.object(cli.planning, "build_port", **(
                    {"wraps": planning.build_port} if keep_port
                    else {"return_value": port or ForgejoPort(tracker_flow, watch=project.skip_labels)})), \
                mock.patch.object(cli.workers, "reconcile"), \
                mock.patch.object(cli.kanban_run, "sweep", forbidden), \
                mock.patch.object(cli.kanban_run, "start", forbidden), \
                mock.patch.object(cli, "pin_comments", forbidden), \
                mock.patch.object(cli.subprocess, "run", forbidden), \
                mock.patch.object(cli.modes, "load", return_value={"kind": "nonstop"}), \
                mock.patch.object(cli.modes, "allowed", return_value=(3, "")), \
                mock.patch.object(cli.modes, "last_start", return_value=None), \
                mock.patch.object(cli.modes, "describe", return_value="mode"), \
                mock.patch.object(cli, "active_runs", return_value=0), \
                mock.patch.object(cli, "doctor_pass", return_value={"problems": [], "stop": False}), \
                mock.patch.object(cli, "collect_pr_fixes", return_value=[]), \
                mock.patch.object(cli, "sync_stacks", forbidden), \
                mock.patch.object(cli.stack_sync, "run", forbidden), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: calls.append(a[0] if a else "")):
            cli.run_tick(machine, calls.append, dry_run, mode, as_json=as_json)
        return calls, work

    def test_a_queued_epic_the_tracker_does_not_have_stops_only_its_project(self):
        port = ForgejoPort(self.flow())
        with mock.patch.object(port, "epic", side_effect=planning.PortError("no epic '1'")):
            calls, _ = self.run_tick(dry_run=True, as_json=False, port=port)
        self.assertIn("acme: nothing planned (no epic '1')", calls)

    def test_a_project_with_no_port_stops_only_itself(self):
        with mock.patch.dict(tracker.FACTORIES, {"forgejo": lambda project: object()}):
            calls, _ = self.run_tick(dry_run=True, as_json=False, port=None, keep_port=True)
        self.assertIn("acme: nothing planned (project acme: its tracker has no planning port)", calls)

    def test_a_dry_tick_names_the_reviewer_on_the_writers_account(self):
        with mock.patch.object(cli, "pick_pair", return_value=("p", "p")):
            calls, _ = self.run_tick(dry_run=True, as_json=False)
        self.assertIn("acme: reviewer on the writer's account: no other pool open", calls)

    def test_a_dry_tick_with_two_pools_says_nothing_of_the_reviewer(self):
        with mock.patch.object(cli, "pick_pair", return_value=("p", "w")):
            calls, _ = self.run_tick(dry_run=True, as_json=False)
        self.assertFalse([c for c in calls if "reviewer on the writer's account" in str(c)])

    def test_a_dry_tick_says_when_no_pair_can_be_chosen(self):
        with mock.patch.object(cli, "pick_pair", side_effect=cli.assign.AssignError("no open pool for the worker (x)")):
            calls, _ = self.run_tick(dry_run=True, as_json=False)
        self.assertIn("acme: no pair of pools for a start: no open pool for the worker (x)", calls)

    def test_a_real_tick_pauses_the_cron_job_nobody_wants_and_a_dry_one_does_not(self):
        jobs = Path(tempfile.mkdtemp()) / "jobs.json"
        jobs.write_text(json.dumps({"jobs": [{"name": "pr-review-colleagues", "enabled": True, "state": "scheduled"}]}))
        switched = []
        with mock.patch.object(cli, "CRON_JOBS_FILE", jobs), \
                mock.patch.object(cli, "switch_cron", side_effect=lambda name, on: switched.append((name, on))):
            self.run_tick(dry_run=True)
            self.assertEqual(switched, [])
            self.run_tick(dry_run=False)
        self.assertEqual(switched, [("pr-review-colleagues", False)])

    def test_a_real_tick_of_a_preview_project_only_shows_the_plan(self):
        before = list(self.server.log)
        calls, work = self.run_tick(dry_run=False)
        shown = json.loads(calls[-1])
        self.assertEqual([item["ref"] for item in shown["queue"]], ["ACME-2", "ACME-6", "ACME-14"])
        self.assertEqual({item["ref"]: item["reason"] for item in shown["waiting"]}["ACME-3"],
                         {"kind": "blocked", "cards": [2]})
        self.assertEqual([entry for entry in self.server.log[len(before):] if entry[0] != "GET"], [])
        self.assertFalse((work / "state").exists())


@pytest.mark.usefixtures("acme_tracker")
class PullRequestQueue(unittest.TestCase):
    """The queue of a project that delivers by pull requests keeps its meaning: an open PR of a blocker is enough,
    the card is stacked on it. The decision is the delivery's (delivery.py), asked by the planner."""

    def run_tick(self, prs, dry_run=True, fake=None, queue=None, project_limit=None, active=0, budget=3):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(work, ignore_errors=True))
        controls_file = self.controls_file = work / "controls.json"
        queue_intents.save(queue_intents.of_machine(controls_file), queue or [{"kind": "epic", "project": "acmes", "name": "E"}], now=0.0)
        if project_limit is not None:
            controls.update(controls_file, project='acmes', max_active=project_limit)
        project = config.Project(name="acmes", repo=str(work), key="NOO", tracker="acme", delivery="pr")
        machine = config.Machine({}, {}, None, {"acmes": project})
        fake, shown = fake or AcmePort(), []
        fake.epic_members = [2, 3, 4]
        (work / "state").mkdir()
        started = []
        gh = mock.Mock(return_value=mock.Mock(stdout=json.dumps(prs)))     # `gh` answers only `pr list`: the comments to the owner (`new_replies`) are not read here
        with mock.patch.object(cli, "controls_path_of_mode", return_value=controls_file), \
                mock.patch.object(cli, "state_dir_of", return_value=work / "state"), \
                mock.patch.object(cli.planning, "build_port", return_value=fake), \
                mock.patch.object(cli, "tracker_for", return_value=Acme(project, port=fake)), \
                mock.patch.object(cli.subprocess, "run", gh), \
                mock.patch.object(cli.modes, "load", return_value={"kind": "nonstop"}), \
                mock.patch.object(cli.modes, "allowed", return_value=(budget, "")), \
                mock.patch.object(cli.modes, "last_start", return_value=None), \
                mock.patch.object(cli, "active_runs", return_value=active), \
                mock.patch.object(cli, "doctor_pass", return_value={"problems": [], "stop": False}), \
                mock.patch.object(cli, "collect_pr_fixes", return_value=[]), \
                mock.patch.object(cli, "new_replies", return_value=[]), \
                mock.patch.object(cli.workers, "reconcile"), \
                mock.patch.object(cli.kanban_run, "sweep", return_value={}), \
                mock.patch.object(cli.kanban_run, "start", side_effect=lambda *a, **k: started.append((a[1], k["on_prs"]))), \
                mock.patch.object(cli, "pick_pair", return_value=("w", "r")), \
                mock.patch.object(cli.modes, "started"), \
                mock.patch.object(cli.modes, "describe", return_value="mode"), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: shown.append(a[0])):
            cli.run_tick(machine, shown.append, dry_run, work / "mode.json", as_json=dry_run)
        return (json.loads(shown[-1]) if dry_run else started), gh

    def test_project_limit_moves_ready_cards_to_waiting(self):
        shown, _ = self.run_tick([], project_limit=1, active=1)
        self.assertEqual(shown['may_start'], 3)
        self.assertEqual(shown['may_start_by_project']['acmes'], 0)
        self.assertNotIn('NOO-2', [item['ref'] for item in shown['queue']])
        self.assertEqual({item['ref']: item['reason'] for item in shown['waiting']}['NOO-2'],
                         {'kind': 'project-limit', 'cards': []})

    def test_project_limit_reason_wins_even_if_machine_is_full(self):
        shown, _ = self.run_tick([], project_limit=1, active=1, budget=0)
        self.assertEqual(shown['may_start'], 0)
        self.assertEqual(shown['may_start_by_project']['acmes'], 0)
        self.assertEqual({item['ref']: item['reason']['kind'] for item in shown['waiting']}['NOO-2'], 'project-limit')

    def test_an_open_pr_of_the_blocker_stacks_the_card_on_it(self):
        pr = {"number": 455, "title": "feat: two", "headRefName": "feat/noo-2/two", "baseRefName": "release"}
        shown, gh = self.run_tick([pr])
        self.assertEqual([(q["ref"], q["on_prs"]) for q in shown["queue"]], [("NOO-3", [455])])
        self.assertEqual(gh.call_args.args[0][:3], ["gh", "pr", "list"])

    def test_a_card_with_its_own_open_pr_is_shown_as_busy_not_dropped(self):
        pr = {"number": 455, "title": "feat: two", "headRefName": "feat/noo-2/two", "baseRefName": "release"}
        shown, _ = self.run_tick([pr])
        self.assertEqual({w["ref"]: w["reason"]["kind"] for w in shown["waiting"]}["NOO-2"], "busy")

    def test_the_tracker_is_read_once_per_card_by_a_dry_and_by_a_real_tick(self):
        pr = {"number": 455, "title": "feat: two", "headRefName": "feat/noo-2/two", "baseRefName": "release"}
        for dry in (True, False):
            fake = AcmePort()
            result, _ = self.run_tick([pr], dry_run=dry, fake=fake)
            self.assertEqual({key: n for key, n in fake.reads.items() if n > 1}, {}, f"dry={dry}")
            self.assertTrue(fake.reads)
            self.assertNotIn("issue", {key[0] for key in fake.reads})      # the title came with the card
        self.assertEqual(result, [(3, [455])])     # the real tick started what the planner prepared, on its PR stack

    def test_a_stack_of_blockers_in_one_chain_starts_on_its_top_and_an_incomplete_one_waits(self):
        base = {"title": "x", "baseRefName": "release"}
        chain = [dict(base, number=455, headRefName="feat/noo-2/a"),
                 dict(base, number=467, headRefName="feat/noo-4/b", baseRefName="feat/noo-2/a")]
        fake = AcmePort()
        fake.cards[3] = ("to-do", True, [2, 4], [])
        fake.cards[4] = ("to-do", True, [], [])
        shown, _ = self.run_tick(chain, fake=fake)
        self.assertEqual([(q["ref"], q["on_prs"]) for q in shown["queue"]], [("NOO-3", [467])])
        side = [dict(base, number=455, headRefName="feat/noo-2/a"), dict(base, number=467, headRefName="feat/noo-4/b")]
        shown, _ = self.run_tick(side, fake=fake)
        self.assertEqual([q["ref"] for q in shown["queue"]], [])
        self.assertEqual({w["ref"]: w["reason"] for w in shown["waiting"]}["NOO-3"], {"kind": "stack", "cards": [2, 4]})

    def test_without_a_pr_the_blocker_holds_the_card_and_the_reason_is_shown(self):
        shown, _ = self.run_tick([])
        self.assertEqual([q["ref"] for q in shown["queue"]], ["NOO-2"])
        self.assertEqual({w["ref"]: w["reason"] for w in shown["waiting"]}["NOO-3"], {"kind": "blocked", "cards": [2]})

    QUEUE = [{"kind": "card", "project": "acmes", "number": 13}, {"kind": "card", "project": "acmes", "number": 3},
             {"kind": "epic", "project": "acmes", "name": "E"}]

    def test_a_real_tick_drops_a_card_closed_in_the_tracker_from_the_queue(self):
        self.run_tick([], dry_run=False, queue=self.QUEUE)
        self.assertEqual(queue_intents.load(queue_intents.of_machine(self.controls_file)), self.QUEUE[1:])

    def test_a_dry_tick_leaves_the_queue_as_it_is(self):
        self.run_tick([], dry_run=True, queue=self.QUEUE)
        self.assertEqual(queue_intents.load(queue_intents.of_machine(self.controls_file)), self.QUEUE)

    def test_a_dry_tick_gives_the_title_of_every_queued_card(self):
        shown, _ = self.run_tick([], dry_run=True, queue=self.QUEUE)
        self.assertIn({"project": "acmes", "number": 3, "title": "Card 3"}, shown["titles"])
        self.assertIn({"project": "acmes", "number": 13, "title": "Card 13"}, shown["titles"])


if __name__ == "__main__":
    unittest.main()


class CreationOrder(FlowCase):
    """`queue.order_fallback = created` over the Forgejo adapter: the issue answer, through the issue cache, to the plan."""

    def build(self, fallback):
        epic = self.add("E-0", "idea")
        stamps = []
        for task_id, created in (("C-1", "2026-03-01T00:00:00Z"), ("C-2", "2026-01-01T00:00:00Z"),
                                 ("C-3", "2026-02-01T00:00:00Z")):
            number = self.add(task_id, "ready", parent=epic)
            self.server.issues[number]["created_at"] = created
            stamps.append(created)
        return ForgejoPort(self.flow(), order_fallback=fallback), epic, stamps

    def test_cards_are_queued_by_creation_time(self):
        port, epic, stamps = self.build("created")
        self.assertEqual([m.order for m in port.epic(str(epic))], stamps)
        plan = planning.plan(port, [{"kind": "epic", "project": "p", "name": str(epic)}])
        self.assertEqual(plan.order, [3, 4, 2])

    def test_cards_are_queued_by_number_by_default(self):
        port, epic, _ = self.build("number")
        self.assertEqual([m.order for m in port.epic(str(epic))], [2, 3, 4])
