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
from singlepane.core import events, kanban_run, reactions, run_events  # noqa: E402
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
        reactions.bind_predicate("human_change", lambda ctx: False)
        self.addCleanup(reactions.bind_predicate, "human_change", None)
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

    def test_merged_is_false_when_the_forge_does_not_answer(self):
        self.opened_run()

        def down(repo, url):
            raise OSError("down")
        self.assertFalse(run_events.is_merged(self.context(self.handlers(pr_view=down))))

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


class Bound(unittest.TestCase):
    def test_every_name_the_handlers_own_is_bound(self):
        for name in ("merged", "merge_final", "card_has_new_pr", "base_equals_head", "unanswered_threads", "live_run"):
            self.assertIsNotNone(reactions.PREDICATES[name].body, name)
        for name in ("deliver", "record", "resume", "sync", "follow_pr", "decline", "retarget", "cleanup", "enqueue",
                     "dequeue", "start_role"):
            self.assertIsNotNone(reactions.ACTIONS[name].body, name)


if __name__ == "__main__":
    unittest.main()
