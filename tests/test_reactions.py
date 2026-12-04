"""The reactions of a workflow: `[[reactions]]` rows, the predicate and action registries, the load refusals, the
evaluation order and the `default` preset."""
import unittest

from singlepane.core import events, kanban_run, reactions
from singlepane.core.reactions import ACTIONS, PREDICATES, Call
from singlepane.settings import workflow


def table(event="pr.closed", **more):
    return {"event": event, "do": ["decline"], **more}


class Refused(unittest.TestCase):
    def refuse(self, rows, pattern):
        with self.assertRaisesRegex(workflow.WorkflowError, pattern):
            workflow.build(project={"reactions": rows}, project_name="p")

    def test_unknown_predicate(self):
        self.refuse([table(when=["nonsense"])], r"project p.*row 1 \(pr\.closed\).*unknown predicate 'nonsense'")

    def test_unknown_action(self):
        self.refuse([table(), table(do=["explode"])], r"row 2.*unknown action 'explode'")

    def test_wrong_argument_types(self):
        self.refuse([table(do=["enqueue(1)"])], r"row 1.*action 'enqueue'.*not 1")
        self.refuse([table(do=["enqueue(nothing)"])], r"action 'enqueue'")
        self.refuse([table(when=["unanswered_threads(many)"])], r"predicate 'unanswered_threads'.*an integer")
        self.refuse([table(do=["status(frobnicate)"])], r"action 'status'")
        self.refuse([table(do=["owner_item(5)"])], r"action 'owner_item'")

    def test_wrong_argument_count(self):
        self.refuse([table(when=["merged(1)"])], r"takes 0 argument")
        self.refuse([table(when=["unanswered_threads"])], r"takes 1 argument")

    def test_unknown_event_and_phase(self):
        self.refuse([table(event="pr.exploded")], r"unknown event 'pr\.exploded'")
        self.refuse([table(phases=["SLEEPING"])], r"unknown phase 'SLEEPING'")

    def test_an_action_is_not_negated_and_a_row_needs_an_action(self):
        self.refuse([table(do=["not decline"])], r"cannot be negated")
        self.refuse([{"event": "pr.closed", "do": []}], r"at least one action")
        self.refuse([{"event": "pr.closed"}], r"at least one action")

    def test_unknown_key_and_not_a_list(self):
        self.refuse([table(extra=1)], r"unknown key extra")
        self.refuse({"event": "pr.closed"}, r"must be a list")

    def test_every_event_and_phase_loads(self):
        rows = [{"event": kind, "phases": [reactions.ANY], "do": ["record"]} for kind in events.KINDS]
        self.assertEqual(len(workflow.build(project={"reactions": rows}, project_name="p").reactions), len(events.KINDS))
        for phase in reactions.PHASES:
            workflow.build(project={"reactions": [table(phases=[phase])]}, project_name="p")

    def test_the_phases_cover_the_run_phases(self):
        self.assertLessEqual(set(kanban_run.PHASES), set(reactions.PHASES))


class Evaluated(unittest.TestCase):
    def setUp(self):
        saved = {name: entry.body for name, entry in {**PREDICATES, **ACTIONS}.items()}
        self.addCleanup(self.restore, saved)
        self.seen = []
        for name in ("merged", "human_change"):
            reactions.bind_predicate(name, lambda ctx, name=name: ctx[name])
        reactions.bind_predicate("unanswered_threads", lambda ctx, least: ctx["threads"] >= least)
        for name in ("deliver", "record", "decline", "follow_pr", "dequeue"):
            reactions.bind_action(name, lambda ctx, name=name: self.seen.append(name))
        reactions.bind_action("enqueue", lambda ctx, kind: self.seen.append(f"enqueue:{kind}"))

    def restore(self, saved):
        for name, body in saved.items():
            (PREDICATES if name in PREDICATES else ACTIONS)[name].body = body

    def rows(self, *tables):
        return reactions.parse(list(tables), "test")

    def test_the_first_matching_row_wins_in_file_order(self):
        rows = self.rows({"event": "pr.opened", "do": ["record"]}, {"event": "pr.opened", "do": ["deliver"]})
        reactions.react(rows, "pr.opened", "RUNNING", {})
        self.assertEqual(self.seen, ["record"])

    def test_an_empty_when_matches_and_all_predicates_must_hold(self):
        rows = self.rows({"event": "pr.closed", "when": ["merged", "unanswered_threads(2)"], "do": ["follow_pr"]},
                         {"event": "pr.closed", "do": ["decline"]})
        reactions.react(rows, "pr.closed", "PR_OPEN", {"merged": True, "threads": 1})
        reactions.react(rows, "pr.closed", "PR_OPEN", {"merged": True, "threads": 2})
        self.assertEqual(self.seen, ["decline", "follow_pr"])

    def test_negation_and_phases(self):
        rows = self.rows({"event": "pr.closed", "phases": ["PR_OPEN"], "when": ["not merged"], "do": ["decline"]})
        self.assertIsNone(reactions.match(rows, "pr.closed", "RUNNING", {"merged": False}))
        self.assertIsNone(reactions.match(rows, "pr.closed", "PR_OPEN", {"merged": True}))
        self.assertIsNotNone(reactions.match(rows, "pr.closed", "PR_OPEN", {"merged": False}))

    def test_no_row_changes_nothing(self):
        rows = self.rows({"event": "pr.closed", "do": ["decline"]})
        self.assertIsNone(reactions.react(rows, "pr.merged", "PR_OPEN", {}))
        self.assertEqual(self.seen, [])

    def test_actions_run_in_order_with_their_arguments(self):
        rows = self.rows({"event": "slot.free", "do": ["enqueue(pr_fix)", "record", 'enqueue("card")']})
        reactions.react(rows, "slot.free", "RUNNING", {})
        self.assertEqual(self.seen, ["enqueue:pr_fix", "record", "enqueue:card"])
        self.assertEqual(rows[0].do[0], Call("enqueue", ("pr_fix",)))

    def test_an_unbound_entry_fails_loudly(self):
        PREDICATES["live_run"].body = None
        rows = self.rows({"event": "pr.closed", "when": ["live_run(card)"], "do": ["record"]})
        with self.assertRaisesRegex(reactions.ReactionError, "live_run"):
            reactions.match(rows, "pr.closed", "RUNNING", {})


class Layers(unittest.TestCase):
    def test_a_project_event_replaces_only_that_events_preset_rows(self):
        base = workflow.build().reactions
        mine = workflow.build(project={"reactions": [table(event="pr.closed", when=["human_change"], do=["record"])]},
                              project_name="p").reactions
        self.assertEqual([r for r in mine if r.event != "pr.closed"], [r for r in base if r.event != "pr.closed"])
        closed = [r for r in mine if r.event == "pr.closed"]
        self.assertEqual([(r.when, r.do) for r in closed], [((Call("human_change"),), (Call("record"),))])
        self.assertEqual([r.event for r in mine], [r.event for r in base])        # the row stays where it stood

    def test_a_new_event_is_added_and_the_machine_layer_works_too(self):
        mine = workflow.build(machine={"reactions": [{"event": "slot.free", "do": ["record"]}]}).reactions
        self.assertEqual(mine[-1].event, "slot.free")
        self.assertEqual(workflow.build(machine={"reactions": []}).reactions, workflow.build().reactions)

    def test_the_layer_of_the_rows_is_known(self):
        document = workflow.build(project={"reactions": [table()]}, project_name="p")
        self.assertEqual(document.layer("reactions"), "project p")
        self.assertEqual(workflow.build().layer("reactions"), "preset default")


class DefaultPreset(unittest.TestCase):
    def test_default_holds_exactly_these_rows(self):
        shown = [(r.event, list(r.phases), [c.text() for c in r.when], [c.text() for c in r.do])
                 for r in workflow.build().reactions]
        self.assertEqual(shown, [
            ("board.task_done", ["RUNNING", "VERIFY_FIX", "ITEMS_OPEN", "STATUS_PENDING"], [], ["deliver"]),
            ("board.task_done", ["*"], [], ["record"]),
            ("run.resume", ["*"], [], ["resume"]),
            ("reconcile.subject", ["DECLINED", "NO_CHANGES", "PREPARE_FAILED"], ["not merged"], ["status(restore_intent)"]),
            ("reconcile.subject", ["*"], [], ["sync"]),
            ("card.changed", ["*"], ["human_change", "status_is(intent)"], ["owner_item(stop_run)", "status(hold)"]),
            ("card.changed", ["*"], ["human_change", "status_is(closed)"], ["owner_item(stop_run)", "status(hold)"]),
            ("card.changed", ["*"], ["human_change"], ["status(recompute)"]),
            ("card.closed", ["*"], [], ["dequeue"]),
            ("card.deleted", ["*"], [], ["orphans"]),
            ("pr.merged", ["*"], ["merged"], ["follow_pr"]),
            ("pr.closed", ["*"], ["not merged"], ["decline"]),
        ])

    def test_the_registries_hold_the_named_entries(self):
        self.assertEqual(set(PREDICATES), {"unanswered_threads", "live_run", "status_is", "merged", "merge_final",
                                           "card_has_new_pr", "base_equals_head", "human_change"})
        self.assertEqual(set(ACTIONS), {"deliver", "record", "follow_pr", "decline", "enqueue", "dequeue", "owner_item",
                                        "cleanup", "orphans", "resume", "retarget", "sync", "start_role", "status"})
        self.assertEqual(PREDICATES["unanswered_threads"].args, ("int",))
        self.assertEqual(ACTIONS["status"].args, ("op",))

    def test_a_workflow_file_loads_through_the_config(self):
        from singlepane.settings import config
        with self.assertRaisesRegex(config.ConfigError, r"project a.*row 1.*unknown predicate"):
            import tempfile
            from pathlib import Path
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "machine.toml"
                path.write_text('[pools.c]\nclient = "claude"\n[projects.a]\nrepo = "/r"\nkey = "A"\n'
                                '[[projects.a.workflow.reactions]]\nevent = "pr.closed"\nwhen = ["bogus"]\ndo = ["decline"]\n')
                config.load(shared=None, projects_dir=Path(tmp), path=path)


if __name__ == "__main__":
    unittest.main()
