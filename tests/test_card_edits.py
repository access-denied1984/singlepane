"""Card edits in role results (`metadata.card_edits`): their shape, the verdicts that require them, the settings that
default them and the owner's gate, and the role graph of `default` that uses them (worker `split` -> architect)."""
import dataclasses
import json
import shutil
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import test_kanban_run as base
import test_review_limit as limit
from singlepane.core import card_edits, controls, items, kanban_run, queue_intents, queue_place
from singlepane.settings import card_edits as edit_data, config, roles as role_data, workflow as workflow_doc

POOL = '[pools.c]\nclient = "claude"\n'

CREATE = {"op": "create", "title": "NT-8 The rest", "body": "## Goal\nThe rest."}
NARROW = {"op": "narrow", "card": 7, "title": "NT-7 The first part", "body": "## Goal\nThe first part."}


class Shape(unittest.TestCase):
    def parse(self, edits):
        return edit_data.parse({"card_edits": edits})

    def test_no_edits_is_an_empty_list(self):
        self.assertEqual(edit_data.parse({}), [])
        self.assertEqual(edit_data.parse(None), [])
        self.assertEqual(self.parse([]), [])

    def test_the_four_operations_are_read(self):
        edits = self.parse([NARROW, {**CREATE, "labels": ["backend"], "blocked_by": [7], "queue": "end"},
                            {"op": "link", "card": 9, "blocked_by": [7, 8]},
                            {"op": "close", "card": 9, "reason": "not_planned"}])
        self.assertEqual([e["op"] for e in edits], ["narrow", "create", "link", "close"])
        self.assertEqual(edits[1]["labels"], ["backend"])

    def test_a_create_leaves_blocked_by_and_queue_unset_when_omitted(self):
        edit = self.parse([CREATE])[0]
        self.assertNotIn("blocked_by", edit)
        self.assertNotIn("queue", edit)

    def test_a_malformed_edit_is_refused(self):
        for bad in ("x", [CREATE, "x"], [{"op": "delete", "card": 1}], [{"op": "narrow", "card": 7}],
                    [{"op": "narrow", "card": "7", "body": "b"}], [{"op": "create", "title": "t"}],
                    [{**CREATE, "queue": "later"}], [{**CREATE, "blocked_by": "7"}],
                    [{"op": "link", "card": 7, "blocked_by": []}], [{"op": "close", "card": 7, "reason": "done"}],
                    [{**CREATE, "extra": 1}], [{"op": "narrow", "card": True, "body": "b"}]):
            with self.assertRaises(edit_data.CardEditError, msg=repr(bad)):
                self.parse(bad)

    def test_missing_lists_the_operations_a_verdict_needs_and_the_result_lacks(self):
        edits = self.parse([CREATE])
        self.assertEqual(edit_data.missing(("narrow", "create"), edits), ["narrow"])
        self.assertEqual(edit_data.missing(("create",), edits), [])
        self.assertEqual(edit_data.missing(("create",), []), ["create"])


ROLES = """
[roles.writer]
brief = "roles/worker.md"
verdicts = [{ name = "done", effect = "positive" }, { name = "split", effect = "neutral" }]
on = { done = "deliver", split = "boss" }
[roles.boss]
brief = "roles/worker.md"
trigger = "route"
verdicts = [{ name = "cut", effect = "neutral" }, { name = "keep", effect = "neutral" }]
on = { cut = "writer", keep = "writer" }
requires_edits = { cut = ["narrow", "create"] }
"""


class RolesSettings(unittest.TestCase):
    def graph(self, text=ROLES):
        return role_data.parse_graph("p", __import__("tomllib").loads(text)["roles"])

    def test_requires_edits_is_read_per_verdict(self):
        boss = self.graph().role("boss")
        self.assertEqual(boss.requires, {"cut": ("narrow", "create")})

    def test_a_bad_requires_edits_is_refused(self):
        for bad in ('{ ghost = ["create"] }', '{ cut = ["delete"] }', '{ cut = [] }', '{ cut = "create" }', '"cut"'):
            with self.assertRaises(role_data.RoleError, msg=bad):
                self.graph(ROLES.replace('{ cut = ["narrow", "create"] }', bad))

    def test_a_verdict_without_its_required_edits_fails_the_attempt(self):
        graph = self.graph()
        outcome = role_data.decide(graph, "boss", {"verdict": "cut", "card_edits": [CREATE]})
        self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("retry", "boss", True))
        outcome = role_data.decide(graph, "boss", {"verdict": "cut"})
        self.assertEqual((outcome.kind, outcome.failed), ("retry", True))

    def test_a_failed_attempt_at_the_limit_follows_on_limit(self):
        outcome = role_data.decide(self.graph(), "boss", {"verdict": "cut"}, failures=2)
        self.assertEqual((outcome.kind, outcome.failed), ("owner", True))

    def test_a_verdict_with_its_edits_routes_by_the_graph(self):
        outcome = role_data.decide(self.graph(), "boss", {"verdict": "cut", "card_edits": [NARROW, CREATE]})
        self.assertEqual((outcome.kind, outcome.role, outcome.failed), ("route", "writer", False))

    def test_a_verdict_that_requires_nothing_needs_no_edits(self):
        outcome = role_data.decide(self.graph(), "boss", {"verdict": "keep"})
        self.assertEqual((outcome.kind, outcome.role), ("route", "writer"))

    def test_a_malformed_card_edits_fails_the_attempt_of_any_verdict(self):
        outcome = role_data.decide(self.graph(), "boss", {"verdict": "keep", "card_edits": [{"op": "?"}]})
        self.assertEqual((outcome.kind, outcome.failed), ("retry", True))

    def test_the_shipped_default_has_the_architect_and_the_split_verdict(self):
        graph = role_data.shipped()["default"]
        self.assertEqual(graph.role("worker").on["split"], "architect")
        architect = graph.role("architect")
        self.assertEqual((architect.trigger, architect.on), ("route", {"split_done": "worker", "refuse_split": "worker"}))
        self.assertEqual(architect.requires, {"split_done": ("narrow", "create")})
        self.assertEqual(graph.role("orchestrator").requires, {"separate_card": ("create",)})
        self.assertEqual(graph.role("reviewer").verdicts, ("go", "no_go", "escalate"))


class Settings(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="card-edits-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "projects").mkdir()

    def load(self, project=""):
        (self.dir / "projects" / "a.toml").write_text(project)
        path = self.dir / "machine.toml"
        path.write_text(POOL + '[projects.a]\nrepo = "/r/a"\nkey = "A"\n')
        return config.load(shared=None, projects_dir=self.dir / "projects", path=path).projects["a"].workflow

    def test_the_shipped_defaults(self):
        document = self.load()
        self.assertEqual(document.split.mode, "ask")
        self.assertEqual((document.card_edits.blocked_by, document.card_edits.queue), ("current", "after_current"))

    def test_a_project_overrides_them(self):
        document = self.load('[workflow.split]\nmode = "auto"\n[workflow.card_edits]\nblocked_by = "none"\nqueue = "end"\n')
        self.assertEqual(document.split.mode, "auto")
        self.assertEqual((document.card_edits.blocked_by, document.card_edits.queue), ("none", "end"))
        self.assertEqual(document.layer("split.mode"), "project a")

    def test_an_unknown_value_stops_the_load(self):
        for table, key in (('[workflow.split]\nmode = "maybe"\n', "split.mode"),
                           ('[workflow.card_edits]\nqueue = "later"\n', "card_edits.queue"),
                           ('[workflow.card_edits]\nblocked_by = "all"\n', "card_edits.blocked_by")):
            with self.assertRaisesRegex(config.ConfigError, key):
                self.load(table)


# ---- a run through the graph -------------------------------------------------------------------------------------

class EditTracker(base.FakeTracker):
    """The port's writes as the adapters make them: `create` returns the new number, `block(blocker, blocked)`."""

    def __init__(self):
        super().__init__()
        self.writes, self.next = [], 20

    def edit(self, number, body=None, title=None):
        self.writes.append(("edit", number, body, title))

    def create(self, title, body, epic=None, labels=(), assignee=None, status=None, blocked_by=()):
        self.next += 1
        self.writes.append(("create", self.next, title, body, tuple(labels), tuple(blocked_by)))
        return self.next

    def block(self, blocker, blocked):
        self.writes.append(("block", blocker, blocked))

    def close(self, number, reason="completed"):
        self.writes.append(("close", number, reason))


def with_workflow(project, **tables):
    document = workflow_doc.build(project={key: value for key, value in tables.items()}, project_name=project.name)
    return dataclasses.replace(project, workflow=document)


class Split(unittest.TestCase):
    """worker `split` -> architect -> `split_done` -> worker (the shipped `default`)."""
    calls = base.KanbanRun.calls
    board_set = base.KanbanRun.board_set
    work = base.KanbanRun.work
    open_pr = base.KanbanRun.open_pr
    pick = limit.Routes.pick
    start = limit.Routes.start
    creates = limit.Routes.creates
    verbs = limit.Routes.verbs
    body = limit.Routes.body
    state = limit.Routes.state
    escalate = limit.Routes.escalate

    def setUp(self):
        base.KanbanRun.setUp(self)
        self.tracker = EditTracker()
        self.project = with_workflow(self.project, split={"mode": "auto"})
        self.asked, self.placed = [], []

    def gate(self, answer="go"):
        def ask(project, action, subject, **question):
            self.asked.append((project, action, subject, question))
            return answer
        return ask

    def place(self, project, number, placement, current):
        self.placed.append((project, number, placement, current))

    def deliver(self, pick="default", gate=None, **more):
        return limit.Routes.deliver(self, pick=pick, gate=gate or self.gate(), place=self.place, **more)

    run_pass = deliver

    def split_then_architect(self, verdict="split_done", edits=(), **more):
        self.board_set("t_1", "done", runs=[limit.completed("worker", "split", summary="Two mechanisms: A and B.")])
        self.assertEqual(self.run_pass(), "RUNNING")                 # the architect's task t_2
        self.board_set("t_2", "done", runs=[limit.completed("boss", verdict, summary="Cut in two.",
                                                            card_edits=list(edits), **more)])
        return self.run_pass()

    def test_auto_a_split_narrows_the_card_creates_the_next_and_queues_it_after_the_current(self):
        self.start()
        self.assertEqual(self.split_then_architect(edits=[NARROW, CREATE]), "RUNNING")
        creates = self.creates()
        self.assertEqual([c[c.index("--assignee") + 1] for c in creates], ["worker", "boss", "worker"])
        self.assertIn("architect", self.body(creates[1]))
        self.assertEqual(self.tracker.writes, [
            ("edit", 7, "## Goal\nThe first part.", "NT-7 The first part"),
            ("create", 21, "NT-8 The rest", "## Goal\nThe rest.", (), (7,))])
        self.assertEqual(self.placed, [("p", 21, "after_current", 7)])
        self.assertEqual(self.asked[-1][3].get("mode"), "auto")
        # the worker goes on with the narrowed card
        self.assertIn("split_done", self.body(creates[2]))
        self.assertEqual(self.state()["phase"], "RUNNING")

    def test_auto_writes_no_owner_item_and_no_corkboard_entry(self):
        self.start()
        pinned = []
        from singlepane.core import approvals
        gate = lambda project, action, subject, **question: approvals.gate(
            str(self.dir / "controls.json"), project, action, subject, pin=pinned.append, db=self.dir / "none.db", **question)
        self.board_set("t_1", "done", runs=[limit.completed("worker", "split", summary="Two.")])
        self.run_pass(gate=gate)
        self.board_set("t_2", "done", runs=[limit.completed("boss", "split_done", summary="Cut.",
                                                            card_edits=[NARROW, CREATE])])
        self.run_pass(gate=gate)
        self.assertEqual(pinned, [])
        self.assertEqual(len(self.tracker.writes), 2)
        stored = items.Store(self.state_dir).path("run:nt-7")
        self.assertTrue(not stored.exists() or json.loads(stored.read_text())["items"] == [])

    def test_ask_waits_for_the_owners_yes_and_writes_after_it(self):
        self.project = with_workflow(self.project, split={"mode": "ask"})
        self.start()
        self.board_set("t_1", "done", runs=[limit.completed("worker", "split", summary="Two.")])
        self.run_pass()
        self.board_set("t_2", "done", runs=[limit.completed("boss", "split_done", summary="Cut.",
                                                            card_edits=[NARROW, CREATE])])
        self.assertEqual(self.run_pass(gate=self.gate("wait")), "RUNNING")
        self.assertEqual(self.tracker.writes, [])
        self.assertEqual(self.asked[-1][3]["mode"], "ask")
        self.assertEqual(self.run_pass(gate=self.gate("wait")), "RUNNING")      # still waiting; nothing started twice
        self.assertEqual(len(self.creates()), 2)
        self.assertEqual(self.run_pass(gate=self.gate("go")), "RUNNING")
        self.assertEqual(len(self.tracker.writes), 2)
        self.assertEqual(len(self.creates()), 3)

    def test_ask_with_a_no_writes_nothing_and_the_owner_decides(self):
        self.project = with_workflow(self.project, split={"mode": "ask"})
        self.start()
        self.board_set("t_1", "done", runs=[limit.completed("worker", "split", summary="Two.")])
        self.run_pass()
        self.board_set("t_2", "done", runs=[limit.completed("boss", "split_done", summary="Cut.",
                                                            card_edits=[NARROW, CREATE])])
        self.assertEqual(self.run_pass(gate=self.gate("stop")), "WAITING_OWNER")
        self.assertEqual(self.tracker.writes, [])

    def test_an_edit_that_was_written_is_not_written_again_after_a_failure_later_in_the_list(self):
        self.start()
        real, calls = self.tracker.create, []

        def failing(*args, **kwargs):
            calls.append(args)
            raise kanban_run.KanbanError("tracker down")
        self.tracker.create = failing
        self.board_set("t_1", "done", runs=[limit.completed("worker", "split", summary="Two.")])
        self.run_pass()
        self.board_set("t_2", "done", runs=[limit.completed("boss", "split_done", summary="Cut.",
                                                            card_edits=[NARROW, CREATE])])
        with self.assertRaises(kanban_run.KanbanError):
            self.run_pass()
        self.tracker.create = real
        self.run_pass()
        self.assertEqual([w[0] for w in self.tracker.writes], ["edit", "create"])

    def test_split_done_without_a_create_is_a_failed_attempt_and_the_architect_runs_again(self):
        self.start()
        self.assertEqual(self.split_then_architect(edits=[NARROW]), "RUNNING")
        self.assertEqual(self.tracker.writes, [])
        creates = self.creates()
        self.assertEqual([c[c.index("--assignee") + 1] for c in creates], ["worker", "boss", "boss"])
        self.assertEqual(self.state()["rounds"], {"architect": 1})

    def test_split_done_without_a_narrow_is_a_failed_attempt(self):
        self.start()
        self.split_then_architect(edits=[CREATE])
        self.assertEqual(self.tracker.writes, [])
        self.assertEqual(self.state()["rounds"], {"architect": 1})

    def test_separate_card_without_a_create_is_a_failed_attempt_and_with_one_goes_on_to_the_pr(self):
        self.start()
        self.escalate()
        self.assertEqual(self.orchestrator("t_2", "separate_card"), "RUNNING")
        self.assertEqual(self.state()["rounds"], {"orchestrator": 1})
        self.assertEqual(self.tracker.writes, [])
        self.assertEqual(self.orchestrator("t_3", "separate_card", card_edits=[CREATE]), "PR_OPEN")
        self.assertEqual([w[0] for w in self.tracker.writes], ["create"])

    def orchestrator(self, task, verdict, **more):
        self.board_set(task, "done", runs=[limit.completed("boss", verdict, summary="Decided.", **more)])
        return self.run_pass()

    def test_refuse_split_needs_no_edits_and_goes_back_to_the_worker(self):
        self.start()
        self.assertEqual(self.split_then_architect(verdict="refuse_split"), "RUNNING")
        self.assertEqual(self.tracker.writes, [])
        self.assertEqual(self.asked, [])        # nothing to write, nothing to ask

    def test_a_create_without_blocked_by_and_queue_takes_the_project_settings(self):
        self.start()
        self.split_then_architect(edits=[NARROW, CREATE])
        self.assertEqual(self.tracker.writes[1][5], (7,))
        self.assertEqual(self.placed[0][2], "after_current")

    def test_the_project_settings_change_the_defaults(self):
        self.project = with_workflow(self.project, split={"mode": "auto"},
                                     card_edits={"blocked_by": "none", "queue": "end"})
        self.start()
        self.split_then_architect(edits=[NARROW, CREATE])
        self.assertEqual(self.tracker.writes[1][5], ())
        self.assertEqual(self.placed[0][2], "end")

    def test_a_create_that_names_blocked_by_and_queue_keeps_them(self):
        self.start()
        self.split_then_architect(edits=[NARROW, {**CREATE, "blocked_by": [3, 4], "queue": "none", "labels": ["x"]}])
        self.assertEqual(self.tracker.writes[1][4:], (("x",), (3, 4)))
        self.assertEqual(self.placed[0][2], "none")

    def test_link_and_close_go_through_the_port(self):
        self.start()
        self.split_then_architect(edits=[NARROW, CREATE, {"op": "link", "card": 9, "blocked_by": [7, 8]},
                                         {"op": "close", "card": 5, "reason": "not_planned"}])
        self.assertEqual(self.tracker.writes[2:], [("block", 7, 9), ("block", 8, 9), ("close", 5, "not_planned")])

    def test_the_architects_brief_names_the_edits_and_what_the_verdict_requires(self):
        self.start()
        self.board_set("t_1", "done", runs=[limit.completed("worker", "split", summary="Two.")])
        self.run_pass()
        body = self.body(self.creates()[1])
        self.assertIn("card_edits", body)
        self.assertIn("`split_done`", body)
        self.assertIn("narrow", body)
        self.assertIn("Never block the task", body)


class Place(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="card-place-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / "controls.json"
        queue_intents.save(queue_intents.of_machine(self.path),
                           [{"kind": "card", "project": "p", "number": n} for n in (3, 7, 9)]
                           + [{"kind": "card", "project": "q", "number": 7}], now=1.0)

    def numbers(self, project="p"):
        return [e["number"] for e in queue_intents.load(queue_intents.of_machine(self.path))
                if e["project"] == project]

    def test_after_current_puts_the_card_behind_the_current_one(self):
        queue_place.place(self.path, "p", 21, "after_current", 7)
        self.assertEqual(self.numbers(), [3, 7, 21, 9])
        self.assertEqual(self.numbers("q"), [7])

    def test_after_current_with_no_current_in_the_queue_goes_to_the_end(self):
        queue_place.place(self.path, "p", 21, "after_current", 99)
        self.assertEqual(self.numbers(), [3, 7, 9, 21])

    def test_end_appends(self):
        queue_place.place(self.path, "p", 21, "end", 7)
        self.assertEqual(self.numbers(), [3, 7, 9, 21])

    def test_none_changes_nothing(self):
        queue_place.place(self.path, "p", 21, "none", 7)
        self.assertEqual(self.numbers(), [3, 7, 9])

    def test_a_card_already_queued_keeps_its_place(self):
        queue_place.place(self.path, "p", 9, "after_current", 3)
        self.assertEqual(self.numbers(), [3, 7, 9])

    def test_parallel_places_keep_every_card(self):
        import threading
        import time
        real = controls.load

        def slow(*args, **kwargs):      # widens the gap between a read and the write that follows it
            out = real(*args, **kwargs)
            time.sleep(0.05)
            return out
        threads = [threading.Thread(target=queue_place.place, args=(self.path, "p", n, "end", 7)) for n in (21, 22, 23)]
        with mock.patch.object(controls, "load", slow):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(self.numbers()), [3, 7, 9, 21, 22, 23])


if __name__ == "__main__":
    unittest.main()
