#!/usr/bin/env python3
"""The run-event handlers evaluate the project's `[[reactions]]` and bind the action bodies (core/run_events.py): with the
`default` preset every outcome is today's; a project's row replaces the rows of its event only."""
import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_run_events as base  # noqa: E402
from singlepane import cli  # noqa: E402
from singlepane.core import events, kanban_run, queue_rule, queue_store, reactions, run_events  # noqa: E402
from singlepane.settings import workflow  # noqa: E402

PR = "https://pr/1"
MERGED = {"state": "MERGED", "baseRefName": "master", "headRefOid": "h1", "number": 1}
CLOSED = {"state": "CLOSED", "baseRefName": "master", "headRefOid": "h1", "number": 1}
OPEN = {"state": "OPEN", "baseRefName": "master", "headRefOid": "h1", "number": 1}


class Reacting(base.Setup):
    def with_rows(self, *tables):
        document = workflow.build(project={"reactions": list(tables)}, project_name="p")
        self.project = replace(self.project, workflow=document)

    def opened_run(self):
        self.start()
        self.board_set("t_1", "done")
        events.append(self.state_dir, self.event("board.task_done", run="nt-7", task="t_1"))
        self.dispatch(self.handlers().table())
        self.assertEqual(self.run_phase(), "PR_OPEN")

    def pr_event(self, kind, **data):
        record = events.event("github", kind, "p", "pr:1", {"number": 1, **data}, run="nt-7")
        events.append(self.state_dir, record)
        return record

    def handle(self, handlers, kind):
        self.dispatch({kind: handlers.table()[kind]})

    def pr_handlers(self, info, **kw):
        return self.handlers(pr_view=lambda repo, url: info, fast_forward=lambda repo, base: ("current", ""), **kw)


class DefaultRows(Reacting):
    def test_board_task_done_in_a_delivery_phase_delivers(self):
        self.start()
        self.board_set("t_1", "done")
        events.append(self.state_dir, self.event("board.task_done", run="nt-7", task="t_1"))
        self.dispatch(self.handlers().table())
        self.assertEqual((self.run_phase(), len(self.opened)), ("PR_OPEN", 1))

    def test_board_task_done_in_another_phase_is_recorded_on_the_run(self):
        self.opened_run()
        record = self.event("board.task_done", run="nt-7", task="t_1", again=1)
        events.append(self.state_dir, record)
        self.dispatch(self.handlers().table())
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], [e["id"] for e in s["ignored_events"]], len(self.opened)),
                         ("PR_OPEN", [record["id"]], 1))

    def test_run_resume_resumes_what_the_run_does_by_itself(self):
        self.start()
        self.board_set("t_1", "done")
        events.append(self.state_dir, self.event("run.resume", run="nt-7"))
        self.dispatch(self.handlers().table())
        self.assertEqual(self.run_phase(), "PR_OPEN")

    def test_reconcile_subject_syncs_the_run_with_its_board_task(self):
        self.start()
        self.board_set("t_1", "done")
        events.append(self.state_dir, events.event("reconcile", "reconcile.subject", "p", "run:nt-7", {"generation": "g"},
                                                   run="nt-7"))
        self.dispatch(self.handlers().table())
        self.assertIn("board.task_done", self.inbox_kinds())

    def test_card_closed_dequeues_the_entry_of_the_subject(self):
        dropped, entry = [], {"kind": "card", "project": "p", "number": 9}
        handlers = self.handlers(entry_closed=lambda project, e: True, drop_entry=dropped.append)
        events.append(self.state_dir, events.event("reconcile", "reconcile.subject", "p", "queue:card:9",
                                                   {"generation": "g", "entry": entry}))
        self.dispatch(handlers.table())
        self.assertEqual(dropped, [entry])

    def test_a_card_closed_event_with_an_entry_dequeues_it(self):
        dropped, entry = [], {"kind": "card", "project": "p", "number": 9}
        handlers = self.handlers(drop_entry=dropped.append)
        events.append(self.state_dir, events.event("poll", "card.closed", "p", "card:9", {"entry": entry}))
        self.dispatch(handlers.table())
        self.assertEqual(dropped, [entry])

    def test_pr_merged_follows_the_pr_to_its_outcome(self):
        self.opened_run()
        self.pr_event("pr.merged", merge_commit="m1")
        self.handle(self.pr_handlers(MERGED), "pr.merged")
        self.assertEqual(self.run_phase(), "MERGED")

    def test_pr_merged_of_a_pr_that_is_not_merged_is_only_recorded(self):
        self.opened_run()
        self.pr_event("pr.merged", merge_commit="m1")
        self.handle(self.pr_handlers(OPEN), "pr.merged")
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], [e["kind"] for e in s["ignored_events"]]), ("PR_OPEN", ["pr.merged"]))

    def test_pr_closed_without_a_merge_declines_the_run(self):
        self.opened_run()
        self.pr_event("pr.closed")
        self.handle(self.pr_handlers(CLOSED), "pr.closed")
        self.assertEqual(self.run_phase(), "DECLINED")

    def test_an_event_with_no_row_is_recorded_on_the_run_and_nothing_changes(self):
        self.opened_run()
        self.pr_event("pr.opened")
        self.handle(self.pr_handlers(OPEN), "pr.opened")
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], [e["kind"] for e in s["ignored_events"]]), ("PR_OPEN", ["pr.opened"]))


class ProjectRows(Reacting):
    def test_a_project_row_replaces_decline_for_that_project_only(self):
        self.with_rows({"event": "pr.closed", "do": ["enqueue(pr_fix)"]})
        self.opened_run()
        queued = []
        self.pr_event("pr.closed")
        self.handle(self.pr_handlers(CLOSED, enqueue=lambda project, kind, ref: queued.append((project.name, kind, ref))),
                    "pr.closed")
        self.assertEqual((queued, self.run_phase()), ([("p", "pr_fix", 1)], "PR_OPEN"))

    def test_the_other_events_keep_their_default_rows(self):
        self.with_rows({"event": "pr.closed", "do": ["enqueue(pr_fix)"]})
        self.start()
        self.board_set("t_1", "done")
        events.append(self.state_dir, self.event("board.task_done", run="nt-7", task="t_1"))
        self.dispatch(self.handlers().table())
        self.assertEqual(self.run_phase(), "PR_OPEN")

    def test_a_project_without_a_row_for_the_event_only_records_it(self):
        self.with_rows({"event": "pr.closed", "when": ["human_change"], "do": ["decline"]})
        self.opened_run()
        self.pr_event("pr.closed")
        self.addCleanup(reactions.bind_predicate, "human_change", reactions.PREDICATES["human_change"].body)
        reactions.bind_predicate("human_change", lambda ctx: False)
        self.handle(self.pr_handlers(CLOSED), "pr.closed")
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], [e["kind"] for e in s["ignored_events"]]), ("PR_OPEN", ["pr.closed"]))

    def test_the_route_of_a_verdict_goes_before_the_rows(self):
        self.opened_run()
        self.with_rows({"event": "board.task_done", "do": ["record"]})
        s = kanban_run.load(self.state_dir, "nt-7")
        kanban_run.write(self.state_dir, s, route_wait={"role": "x"})
        followed = []
        handlers = self.pr_handlers(OPEN)
        handlers.watch_pr = lambda *a, **kw: followed.append(a)
        events.append(self.state_dir, self.event("board.task_done", run="nt-7", task="t_1", again=2))
        self.dispatch(handlers.table())
        self.assertEqual(len(followed), 1)
        self.assertNotIn("ignored_events", kanban_run.load(self.state_dir, "nt-7"))

    def test_a_failing_action_raises_so_the_inbox_retries(self):
        self.with_rows({"event": "pr.closed", "do": ["enqueue(pr_fix)"]})
        self.opened_run()
        record = self.pr_event("pr.closed")

        def down(project, kind, ref):
            raise OSError("queue down")
        self.handle(self.pr_handlers(CLOSED, enqueue=down), "pr.closed")
        self.assertIn("queue down", events.retries(self.state_dir)[record["id"]]["error"])


class Predicates(Reacting):
    def context(self, handlers, kind="pr.merged", **data):
        record = self.pr_event(kind, **data)
        project, state_dir, notify, s = handlers.start(record)
        return run_events.Context(handlers, record, project, state_dir, notify, s)

    def test_merged_reads_the_pr_of_the_run(self):
        self.opened_run()
        self.assertTrue(run_events.is_merged(self.context(self.pr_handlers(MERGED))))
        self.assertFalse(run_events.is_merged(self.context(self.pr_handlers(OPEN))))

    def test_a_forge_that_does_not_answer_is_no_answer_about_the_merge(self):
        self.opened_run()

        def down(repo, url):
            raise OSError("down")
        with self.assertRaises(kanban_run.KanbanError):
            run_events.is_merged(self.context(self.handlers(pr_view=down)))

    def test_merge_final_is_a_merge_with_no_stacked_merge_owed(self):
        self.opened_run()
        self.assertTrue(run_events.is_merge_final(self.context(self.pr_handlers(MERGED))))
        self.assertFalse(run_events.is_merge_final(self.context(self.pr_handlers(OPEN))))

    def test_base_equals_head(self):
        self.opened_run()
        base_commit = kanban_run.git(self.repo, "rev-parse", "origin/master")
        self.assertTrue(run_events.base_equals_head(self.context(self.pr_handlers({**OPEN, "headRefOid": base_commit}))))
        self.assertFalse(run_events.base_equals_head(self.context(self.pr_handlers(OPEN))))
        self.assertFalse(run_events.base_equals_head(self.context(self.pr_handlers({**OPEN, "baseRefName": "nope",
                                                                                   "headRefOid": base_commit}))))

    def test_card_has_new_pr_is_false_when_a_run_of_the_card_holds_it(self):
        self.opened_run()
        handlers = self.pr_handlers(OPEN)
        self.assertFalse(run_events.card_has_new_pr(self.context(handlers, number=1)))
        self.assertTrue(run_events.card_has_new_pr(self.context(handlers, "pr.opened", number=2)))

    def test_unanswered_threads_compares_the_count_of_the_event(self):
        self.opened_run()
        context = self.context(self.pr_handlers(OPEN), "pr.review_activity", unanswered=2)
        self.assertTrue(run_events.unanswered_threads(context, 2))
        self.assertFalse(run_events.unanswered_threads(context, 3))

    def test_live_run_is_a_run_of_the_kind_that_is_not_over(self):
        self.opened_run()
        context = self.context(self.pr_handlers(OPEN))
        self.assertTrue(run_events.live_run(context, "card"))
        self.assertFalse(run_events.live_run(context, "fix"))
        kanban_run.write(self.state_dir, context.s, phase="MERGED")
        self.assertFalse(run_events.live_run(context, "card"))


class ForgeEvents(Reacting):
    """The events the GitHub poll appends name a PR and no run (adapters/github/pr_events.py): the handlers find the run."""

    def forge_event(self, kind, number=1, **data):
        record = events.event("github", kind, "p", f"pr:{number}", {"number": number, **data})
        events.append(self.state_dir, record)
        return record

    def two_open_runs(self):
        self.start(7)
        self.start(8)
        self.board_set("t_1", "done")
        self.board_set("t_2", "done")
        events.append(self.state_dir, self.event("board.task_done", task="t_1"))
        events.append(self.state_dir, self.event("board.task_done", task="t_2"))
        self.dispatch(self.handlers().table())
        self.assertEqual((self.run_phase("nt-7"), self.run_phase("nt-8")), ("PR_OPEN", "PR_OPEN"))

    def test_a_closed_pr_with_no_run_in_the_event_declines_the_run_that_holds_it(self):
        self.opened_run()
        self.forge_event("pr.closed")
        self.handle(self.pr_handlers(CLOSED), "pr.closed")
        self.assertEqual(self.run_phase(), "DECLINED")

    def test_a_merged_pr_with_no_run_in_the_event_is_followed(self):
        self.opened_run()
        self.forge_event("pr.merged", merge_commit="m1")
        self.handle(self.pr_handlers(MERGED), "pr.merged")
        self.assertEqual(self.run_phase(), "MERGED")

    def test_of_several_runs_the_one_that_holds_the_pr_reacts(self):
        self.two_open_runs()
        self.forge_event("pr.closed", number=2)
        self.handle(self.pr_handlers(CLOSED), "pr.closed")
        self.assertEqual((self.run_phase("nt-7"), self.run_phase("nt-8")), ("PR_OPEN", "DECLINED"))

    def test_an_event_with_no_row_is_recorded_on_the_run_that_holds_the_pr(self):
        self.two_open_runs()
        record = self.forge_event("pr.opened", number=1)
        self.handle(self.pr_handlers(OPEN), "pr.opened")
        self.assertEqual(([e["id"] for e in kanban_run.load(self.state_dir, "nt-7")["ignored_events"]],
                          "ignored_events" in kanban_run.load(self.state_dir, "nt-8")), ([record["id"]], False))

    def test_a_pr_no_run_holds_changes_nothing(self):
        self.opened_run()
        self.forge_event("pr.closed", number=99)
        self.handle(self.pr_handlers(CLOSED), "pr.closed")
        self.assertEqual(self.run_phase(), "PR_OPEN")

    def test_a_forge_that_does_not_answer_leaves_the_closed_pr_to_the_retry(self):
        self.opened_run()
        record = self.forge_event("pr.closed")

        def down(repo, url):
            raise OSError("forge down")
        self.handle(self.handlers(pr_view=down), "pr.closed")
        self.assertEqual((self.run_phase(), "forge down" in events.retries(self.state_dir)[record["id"]]["error"]),
                         ("PR_OPEN", True))


class Isolated(Reacting):
    """An action performs only its named operation."""

    def test_follow_pr_of_an_open_pr_neither_retargets_nor_offers_the_merge(self):
        self.with_rows({"event": "pr.merged", "do": ["follow_pr"]})
        self.opened_run()
        self.pr_event("pr.merged")
        moved, asked = [], []
        handlers = self.pr_handlers({**OPEN, "baseRefName": "release-1"}, retarget=lambda *a: moved.append(a),
                                    is_ancestor=lambda *a: True, gate=lambda *a, **k: asked.append(a) or False)
        self.handle(handlers, "pr.merged")
        self.assertEqual((moved, asked, self.run_phase()), ([], [], "PR_OPEN"))

    def test_follow_pr_of_a_merged_pr_leaves_the_roles_after_the_merge_to_start_role(self):
        self.with_rows({"event": "pr.merged", "do": ["follow_pr"]})
        self.opened_run()
        self.pr_event("pr.merged")
        handlers, started = self.pr_handlers(MERGED), []
        handlers.after_merge_step = lambda *a: started.append(a)
        self.handle(handlers, "pr.merged")
        self.assertEqual((self.run_phase(), started), ("MERGED", []))

    def test_retarget_only_moves_the_pr_and_tells_nothing_else(self):
        self.opened_run()
        self.project = replace(self.project, target="release-*")
        self.with_rows({"event": "pr.review_activity", "do": ["retarget"]})
        record = self.pr_event("pr.review_activity", unanswered=1)
        moved = []
        handlers = self.pr_handlers({**OPEN, "baseRefName": "release-1"}, retarget=lambda *a: moved.append(a),
                                    is_ancestor=lambda *a: False, gate=lambda *a, **k: self.fail("asked"))
        handlers.latest = lambda project, notify: "release-2"
        self.sent.clear()
        self.handle(handlers, "pr.review_activity")
        self.assertEqual((moved, self.sent, "release_warned" in kanban_run.load(self.state_dir, "nt-7")), ([], [], False))
        self.assertNotIn(record["id"], [e["id"] for e in kanban_run.load(self.state_dir, "nt-7").get("ignored_events", [])])

    def test_retarget_moves_a_pr_to_the_newest_release(self):
        self.opened_run()
        self.project = replace(self.project, target="release-*")
        self.with_rows({"event": "pr.review_activity", "do": ["retarget"]})
        self.pr_event("pr.review_activity", unanswered=1)
        moved = []
        handlers = self.pr_handlers({**OPEN, "baseRefName": "release-1"}, retarget=lambda *a: moved.append(a),
                                    is_ancestor=lambda *a: True)
        handlers.latest = lambda project, notify: "release-2"
        self.handle(handlers, "pr.review_activity")
        self.assertEqual([(a[1], a[2]) for a in moved], [(1, "release-2")])


class QueueEntries(Reacting):
    """The closed-card dequeue and the action `enqueue` over the queue's kinds and its real store."""

    def reconcile(self, handlers, entry):
        events.append(self.state_dir, events.event("reconcile", "reconcile.subject", "p", run_events.queue_subject(entry),
                                                   {"generation": "g", "entry": entry}))
        self.dispatch(handlers.table())

    def test_the_subject_of_an_entry_of_any_kind_is_named_by_what_it_holds(self):
        subjects = [run_events.queue_subject(e) for e in (
            {"kind": "card", "number": 9}, {"kind": "epic", "name": "e"}, {"kind": "card", "ref": 4},
            {"kind": "pr_fix", "ref": 5}, {"kind": "epic", "ref": "e#3"})]
        self.assertEqual(subjects, ["queue:card:9", "queue:epic:e", "queue:card:4", "queue:pr_fix:5", "queue:epic:e#3"])

    def test_every_kind_of_the_queue_has_a_subject(self):
        for kind in queue_rule.KIND_NAMES:
            self.assertTrue(run_events.queue_subject({"kind": kind, "ref": 1}).startswith(f"queue:{kind}:"))

    def test_a_card_entry_of_the_store_with_a_ref_is_checked_by_its_number(self):
        asked, dropped = [], []
        entry = {"kind": "card", "project": "p", "ref": 9}
        self.reconcile(self.handlers(entry_closed=lambda project, e: asked.append(e["number"]) or True,
                                     drop_entry=dropped.append), entry)
        self.assertEqual((asked, dropped), ([9], [entry]))

    def test_an_open_card_stays_queued(self):
        dropped = []
        self.reconcile(self.handlers(entry_closed=lambda project, e: False, drop_entry=dropped.append),
                       {"kind": "card", "project": "p", "number": 9})
        self.assertEqual(dropped, [])

    def test_the_entries_that_name_no_card_are_not_asked_about_a_closed_card(self):
        asked = []
        handlers = self.handlers(entry_closed=lambda project, e: asked.append(e) or True, drop_entry=lambda e: asked.append(e))
        for entry in ({"kind": "epic", "project": "p", "name": "e"}, {"kind": "pr_fix", "project": "p", "ref": 5},
                      {"kind": "epic", "project": "p", "ref": "e#3"}, {"kind": "card", "project": "p"}):
            self.reconcile(handlers, entry)
        self.assertEqual(asked, [])

    def test_a_card_that_cannot_be_read_changes_nothing(self):
        def down(project, entry):
            raise OSError("tracker down")
        dropped = []
        self.reconcile(self.handlers(entry_closed=down, drop_entry=dropped.append),
                       {"kind": "card", "project": "p", "number": 9})
        self.assertEqual(dropped, [])

    def test_a_card_entry_with_no_way_to_read_the_card_is_left_to_the_retry(self):
        entry = {"kind": "card", "project": "p", "number": 9}
        self.reconcile(self.handlers(), entry)
        self.assertEqual(len(events.retries(self.state_dir)), 1)

    def test_a_closed_card_of_the_poll_drops_the_entry_it_finds_in_the_queue(self):
        queued, dropped = {"kind": "card", "project": "p", "number": 9}, []
        other = {"kind": "card", "project": "p", "number": 8}
        events.append(self.state_dir, events.event("poll", "card.closed", "p", "card:9", {"number": 9}))
        self.dispatch(self.handlers(queue_entries=lambda name: [other, queued], drop_entry=dropped.append).table())
        self.assertEqual(dropped, [queued])

    def test_a_closed_card_that_is_not_queued_drops_nothing(self):
        dropped = []
        events.append(self.state_dir, events.event("poll", "card.closed", "p", "card:9", {"number": 9}))
        self.dispatch(self.handlers(queue_entries=lambda name: [], drop_entry=dropped.append).table())
        self.assertEqual((dropped, events.retries(self.state_dir)), ([], {}))

    def test_a_closed_card_with_no_queue_to_read_or_drop_from_stays_in_the_inbox_for_the_retry(self):
        record = events.event("poll", "card.closed", "p", "card:9", {"number": 9})
        events.append(self.state_dir, record)
        self.dispatch(self.handlers().table())
        self.assertIn("cannot be read", events.retries(self.state_dir)[record["id"]]["error"])
        again = events.event("poll", "card.closed", "p", "card:7", {"number": 7, "entry": {"kind": "card", "number": 7}})
        events.append(self.state_dir, again)
        self.dispatch(self.handlers().table())
        self.assertIn("no queue to drop from", events.retries(self.state_dir)[again["id"]]["error"])

    def test_an_enqueued_entry_survives_the_sync_of_the_sources_and_a_retry_adds_it_once(self):
        controls_file = self.state_dir / "controls.json"
        self.with_rows({"event": "pr.closed", "do": ["enqueue(pr_fix)"]})
        self.opened_run()
        record = self.pr_event("pr.closed")
        self.handle(self.pr_handlers(CLOSED), "pr.closed")                      # no queue wired: the event waits
        self.assertIn("no queue to add to", events.retries(self.state_dir)[record["id"]]["error"])
        hooks = cli.queue_hooks(controls_file)
        later = lambda: 10 ** 12
        self.dispatch({"pr.closed": self.pr_handlers(CLOSED, enqueue=hooks["enqueue"]).table()["pr.closed"]}, now=later)
        store = queue_store.Store(queue_store.path_of(controls_file))
        self.assertEqual([(e["kind"], e["ref"], e["state"]) for e in store.entries()], [("pr_fix", 1, "queued")])
        store.add("pr_fix", "p", 2, now=1)                                      # a source's own entry
        queue_rule.sync(store, queue_rule.Settings(**queue_rule.DEFAULTS), "p", [], now=2)
        self.assertEqual([(e["kind"], e["ref"]) for e in store.entries()], [("pr_fix", 1)])
        hooks["enqueue"](self.project, "pr_fix", 1)
        self.assertEqual(len(store.entries()), 1)

    def test_a_closed_card_leaves_the_queue_store_and_the_owner_s_queue(self):
        from singlepane.core import queue_intents
        controls_file = self.state_dir / "controls.json"
        store = queue_store.Store(queue_store.path_of(controls_file))
        queue_intents.save(queue_intents.of_machine(controls_file), [{"kind": "card", "project": "p", "number": 9},
                                                                    {"kind": "card", "project": "p", "number": 8}], now=0.0)
        for number in (9, 8):
            store.add("card", "p", number, {"origin": queue_store.REACTION}, now=1.0)
        store.add("card", "q", 9, now=1.0)
        events.append(self.state_dir, events.event("poll", "card.closed", "p", "card:9", {"number": 9}))
        self.dispatch(self.handlers(**cli.queue_hooks(controls_file)).table())
        self.assertEqual([e["id"] for e in store.entries() if e["kind"] == "card"], ["card:p:8", "card:q:9"])
        self.assertEqual([e["number"] for e in queue_intents.load(store)], [8])

    def test_a_closed_card_of_a_queue_entry_leaves_the_store_too(self):
        from singlepane.core import queue_intents
        controls_file = self.state_dir / "controls.json"
        entry = {"kind": "card", "project": "p", "number": 9}
        store = queue_store.Store(queue_store.path_of(controls_file))
        queue_intents.save(queue_intents.of_machine(controls_file), [entry], now=0.0)
        store.add("card", "p", 9, {"number": 9}, now=1.0)
        self.reconcile(self.handlers(**{**cli.queue_hooks(controls_file), "entry_closed": lambda project, e: True}), entry)
        self.assertEqual((store.entries(), queue_intents.load(store)), ([], []))

    def test_a_closed_card_that_holds_a_slot_keeps_its_reservation(self):
        controls_file = self.state_dir / "controls.json"
        store = queue_store.Store(queue_store.path_of(controls_file))
        store.add("card", "p", 9, now=1.0)
        store.reserve("card:p:9", now=1.0, machine_limit=1, project_limit=None)
        events.append(self.state_dir, events.event("poll", "card.closed", "p", "card:9", {"number": 9}))
        self.dispatch(self.handlers(**cli.queue_hooks(controls_file)).table())
        self.assertEqual([(e["id"], e["state"]) for e in store.entries()], [("card:p:9", "running")])
        self.assertEqual(events.retries(self.state_dir), {})

    def test_enqueue_of_a_kind_the_event_does_not_name_raises(self):
        self.with_rows({"event": "pr.closed", "do": ["enqueue(epic)"]})
        self.opened_run()
        record = self.pr_event("pr.closed")
        self.handle(self.pr_handlers(CLOSED, enqueue=lambda *a: self.fail("queued")), "pr.closed")
        self.assertIn("names nothing to queue", events.retries(self.state_dir)[record["id"]]["error"])

    def test_every_dispatch_of_the_command_is_given_the_queue(self):
        self.assertEqual(sorted(cli.queue_hooks(self.state_dir / "controls.json")),
                         ["drop_entry", "enqueue", "entry_closed", "queue_entries"])


class Bound(unittest.TestCase):
    def test_every_name_the_handlers_own_is_bound(self):
        for name in ("merged", "merge_final", "card_has_new_pr", "base_equals_head", "unanswered_threads", "live_run"):
            self.assertIsNotNone(reactions.PREDICATES[name].body, name)
        for name in ("deliver", "record", "resume", "sync", "follow_pr", "decline", "retarget", "cleanup", "enqueue",
                     "dequeue", "start_role"):
            self.assertIsNotNone(reactions.ACTIONS[name].body, name)


if __name__ == "__main__":
    unittest.main()
