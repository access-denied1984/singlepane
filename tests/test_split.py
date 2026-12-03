"""A too-big card as a role result: the worker completes its task with `verdict = split`, singlepane starts the
architect on its own board task and writes its answer to the tracker: the narrowed card, then new cards blocked by it;
the run goes on from the same branch. A refused split goes back to the worker with the architect's reason. Nothing is
blocked, unblocked or sent to triage on any path (the helpers of test_kanban_run)."""
import json
import unittest

import test_kanban_run as base
from singlepane.core import kanban_run, run_events
from singlepane.ports.tracker import SplitRefused

PARTS = ["the cache", "the API that reads it"]
NARROWED = "## Problem\nX is slow.\n\n## Scope\n- Cache X."
CARDS = [{"title": "Expose the cache", "body": "## Scope\n- The API.", "blocked_by": []},
         {"title": "Document the cache", "body": "## Scope\n- The docs.", "blocked_by": [1]}]
SPLIT = {"verdict": "done", "narrowed": {"body": NARROWED}, "cards": CARDS}
WRITES = {"edit", "create", "rename", "block"}


class WritingTracker(base.FakeTracker):
    """A tracker that offers `split_card` as `Tracker.split_card` says: a card made for a key is found again, so a
    repeated call makes nothing twice. `made` is what it holds by `(key, position)`."""

    def __init__(self):
        super().__init__()
        self.writes, self.made, self.fail_once = [], {}, False

    def split_card(self, number, title, body, cards, key):
        self.writes.append(("edit", number, body))
        if title:
            self.writes.append(("rename", number, title))
        numbers = []
        for position, card in enumerate(cards, 1):
            if (key, position) not in self.made:
                if self.fail_once and position == 2:
                    self.fail_once = False
                    raise OSError("tracker down")
                self.made[(key, position)] = 100 + len(self.made)
                self.writes.append(("create", self.made[(key, position)], card["title"], card["body"]))
            numbers.append(self.made[(key, position)])
            for blocker in (number, *(numbers[p - 1] for p in card["blocked_by"])):
                self.writes.append(("block", blocker, numbers[-1]))
        return numbers


class MuteTracker(base.FakeTracker):
    """A tracker that cannot write a split."""


def asked_to_split(parts=PARTS, profile="worker"):
    return [{"profile": profile, "outcome": "completed", "summary": "Too big for one PR.",
             "metadata": {"verdict": "split", "parts": list(parts)}}]


def architect_said(metadata, profile="reviewer"):
    return [{"profile": profile, "outcome": "completed", "summary": "Split.", "metadata": metadata}]


class Split(unittest.TestCase):
    calls = base.KanbanRun.calls
    board_set = base.KanbanRun.board_set
    work = base.KanbanRun.work
    open_pr = base.KanbanRun.open_pr
    setUp = base.KanbanRun.setUp

    def deliver(self, run_id="nt-7"):
        queued = self.__dict__.setdefault("queued", [])
        return kanban_run.deliver(self.project, self.state_dir, run_id, self.tracker, self.sent.append,
                                  open_pr=self.open_pr, enqueue=lambda *entry: queued.append(entry))

    def start(self, commit=True):
        self.tracker = WritingTracker()
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        if commit:
            self.work(s)
        return s

    def split_asked(self):
        self.board_set("t_1", "done", runs=asked_to_split())
        return self.deliver()

    def creates(self):
        return [c for c in self.calls() if c[:2] == ["kanban", "create"]]

    def field(self, call, flag):
        return call[call.index(flag) + 1]

    def writes_of(self, kind):
        return [w for w in self.tracker.writes if w[0] == kind]

    def verbs(self):
        return {c[1] for c in self.calls() if c[0] == "kanban"}

    def assertNoBlockNoTriage(self):
        self.assertFalse(self.verbs() & {"block", "unblock", "triage"}, self.calls())
        board = json.loads(self.board.read_text())
        self.assertTrue(all(t["task"]["status"] != "triage" for t in board.values()))

    # ---- the worker's split result starts the architect

    def test_a_split_result_starts_the_architect_on_its_own_task_and_opens_no_pr(self):
        self.start()
        self.assertEqual(self.split_asked(), "RUNNING")
        self.assertEqual(self.opened, [])
        make = self.creates()[-1]
        self.assertEqual((self.field(make, "--assignee"), self.field(make, "--parent")), ("reviewer", "t_1"))
        self.assertEqual(self.field(make, "--idempotency-key"), "harness:nt-7:split1")
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["tasks"], s["architect_tasks"]), (["t_1"], ["t_2"]))
        self.assertEqual(s["attempts"][-1]["role"], "architect")
        self.assertEqual(s["step"]["name"], "agent:architect")
        self.assertNoBlockNoTriage()

    def test_the_architect_task_carries_the_card_the_parts_and_the_branch_state(self):
        s = self.start()
        self.split_asked()
        body = self.field(self.creates()[-1], "--body")
        self.assertIn("## Scope\n- Make X fast.", body)                    # the card as the tracker holds it
        for part in PARTS:
            self.assertIn(part, body)
        self.assertIn("perf(x): make x fast [NT-7]", body)                 # the commits already on the branch
        self.assertIn(s["branch"], body)
        self.assertIn("roles/architect.md", body)
        self.assertIn("## Languages", body)
        self.assertIn('"verdict": "done"', body)
        self.assertIn('"verdict": "no_go"', body)

    def test_a_worker_that_asked_to_split_is_not_a_delivery(self):
        self.start()
        self.split_asked()
        self.assertEqual(self.deliver(), "RUNNING")           # a second pass: the architect is still on it
        self.assertEqual(len(self.creates()), 2)               # the worker's task and one architect task
        self.assertEqual(self.tracker.writes, [])

    def test_a_done_worker_without_the_verdict_still_delivers(self):
        self.start()
        self.board_set("t_1", "done")
        self.assertEqual(self.deliver(), "PR_OPEN")

    def test_a_split_asked_by_another_profile_is_not_the_workers(self):
        self.start()
        self.board_set("t_1", "done", runs=[
            {"profile": "worker", "outcome": "review_requested", "metadata": {"pr_text": base.CARD}},
            *asked_to_split(profile="reviewer")])
        self.assertEqual(self.deliver(), "PR_OPEN")

    # ---- the architect's split is written to the tracker, the run goes on

    def architect_splits(self, metadata=SPLIT):
        self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said(metadata))
        return self.deliver()

    def test_a_split_narrows_the_card_and_queues_new_blocked_cards(self):
        self.architect_splits()
        self.assertEqual(self.writes_of("edit"), [("edit", 7, NARROWED)])
        self.assertEqual(self.writes_of("create"), [("create", 100, "Expose the cache", "## Scope\n- The API."),
                                                    ("create", 101, "Document the cache", "## Scope\n- The docs.")])
        self.assertEqual(self.writes_of("block"), [("block", 7, 100), ("block", 7, 101), ("block", 100, 101)])
        self.assertNoBlockNoTriage()

    def test_the_run_goes_on_with_the_worker_on_the_narrowed_card_from_the_same_branch(self):
        s0 = self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said(SPLIT))
        self.assertEqual(self.deliver(), "RUNNING")
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], s["tasks"], s["branch"], s["worktree"]), ("RUNNING", ["t_1", "t_3"], s0["branch"], s0["worktree"]))
        make = self.creates()[-1]
        self.assertEqual((self.field(make, "--assignee"), self.field(make, "--parent")), ("worker", "t_1"))
        self.assertEqual(self.field(make, "--workspace"), f"dir:{s0['worktree']}")
        body = self.field(make, "--body")
        self.assertIn(NARROWED, body)
        self.assertIn("#100", body)
        self.assertIn('reviewer "reviewer"', body)
        self.assertEqual([a["role"] for a in s["attempts"]], ["worker", "architect", "worker"])
        self.assertEqual(s["attempts"][1]["state"], "done")
        self.assertEqual(self.opened, [])

    def test_the_new_cards_are_queued_after_the_narrowed_card(self):
        self.architect_splits()
        self.assertEqual(self.queued, [(self.project.name, 7, [100, 101])])

    def test_a_pass_that_died_after_the_cards_is_queued_again_without_new_writes(self):
        self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said(SPLIT))
        calls = []

        def enqueue(*entry):
            calls.append(entry)
            if len(calls) == 1:
                raise OSError("controls file locked")
        with self.assertRaises(OSError):
            kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                               open_pr=self.open_pr, enqueue=enqueue)
        kanban_run.deliver(self.project, self.state_dir, "nt-7", self.tracker, self.sent.append,
                           open_pr=self.open_pr, enqueue=enqueue)
        self.assertEqual(calls, [(self.project.name, 7, [100, 101])] * 2)
        self.assertEqual([w[2] for w in self.writes_of("create")], ["Expose the cache", "Document the cache"])

    def test_the_event_handlers_hand_the_queue_to_the_delivery(self):
        self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said(SPLIT))
        queued = []
        handlers = run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                       self.sent.append, open_pr=self.open_pr, latest_release=lambda project: None,
                                       enqueue=lambda *entry: queued.append(entry))
        handlers.deliver(self.project, self.state_dir, kanban_run.load(self.state_dir, "nt-7"), None, self.sent.append)
        self.assertEqual(queued, [(self.project.name, 7, [100, 101])])

    def test_a_refused_split_queues_nothing(self):
        self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said({"verdict": "no_go", "reason": "One change."}))
        self.deliver()
        self.assertEqual(self.queued, [])

    def test_a_new_title_renames_the_narrowed_card(self):
        self.architect_splits({**SPLIT, "narrowed": {"body": NARROWED, "title": "Cache X"}})
        self.assertEqual(self.writes_of("rename"), [("rename", 7, "Cache X")])
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["title"], "Cache X")

    def test_a_pass_after_the_split_writes_nothing_again(self):
        self.architect_splits()
        written = list(self.tracker.writes)
        self.board_set("t_3", "review")
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.tracker.writes, written)
        self.assertEqual(len(self.creates()), 3)

    def test_a_tracker_failure_midway_is_resumed_without_repeating_writes(self):
        self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said(SPLIT))
        self.tracker.fail_once = True
        with self.assertRaises(OSError):
            self.deliver()
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual([w[2] for w in self.writes_of("create")], ["Expose the cache", "Document the cache"])

    def test_the_write_is_keyed_by_the_run_and_the_split(self):
        self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said(SPLIT))
        self.deliver()
        self.assertEqual(sorted(self.tracker.made), [("harness:nt-7:split1", 1), ("harness:nt-7:split1", 2)])

    def test_a_tracker_that_refuses_a_card_ends_in_an_owner_item_not_a_block(self):
        self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said(SPLIT))

        def refuse(*args):
            raise SplitRefused("N-9: the card form is not met")
        self.tracker.split_card = refuse
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertIn("the card form is not met", s["error"])
        self.assertNoBlockNoTriage()

    def test_a_tracker_that_cannot_write_a_split_does_not_start_the_architect(self):
        self.tracker = MuteTracker()
        s = kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        count = len(self.creates())
        self.assertEqual(self.split_asked(), "WAITING_OWNER")
        self.assertEqual(len(self.creates()), count)
        self.assertIn("cannot write a split", kanban_run.load(self.state_dir, "nt-7")["error"])
        self.assertNoBlockNoTriage()

    # ---- a result the harness cannot use

    def test_an_invalid_split_writes_nothing_and_asks_the_architect_again(self):
        bad = [{"verdict": "done", "narrowed": {"body": ""}, "cards": CARDS},
               {"verdict": "done", "narrowed": {"body": NARROWED}, "cards": []},
               {"verdict": "done", "narrowed": {"body": NARROWED},
                "cards": [{"title": "A", "body": "b", "blocked_by": [1]}]},
               {"verdict": "done", "narrowed": {"body": NARROWED}, "cards": [{"title": "", "body": "b"}]},
               {"summary": "no verdict"}]
        for metadata in bad:
            self.setUp()
            self.architect_splits(metadata)
            self.assertEqual(self.tracker.writes, [], metadata)
            self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["architect_tasks"], ["t_2", "t_3"], metadata)
            self.assertIn("refused", self.field(self.creates()[-1], "--body"))
            self.assertNoBlockNoTriage()

    def test_an_architect_that_keeps_failing_ends_in_an_owner_item_not_a_block(self):
        self.architect_splits({})
        self.board_set("t_3", "done", runs=architect_said({}))
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        self.assertEqual(self.tracker.writes, [])
        self.assertNoBlockNoTriage()

    # ---- a refused split

    def test_a_refused_split_goes_back_to_the_worker_with_the_reason(self):
        s0 = self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said({"verdict": "no_go", "reason": "The parts are one change."}))
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.tracker.writes, [])
        make = self.creates()[-1]
        self.assertEqual((self.field(make, "--assignee"), self.field(make, "--parent")), ("worker", "t_1"))
        body = self.field(make, "--body")
        self.assertIn("The parts are one change.", body)
        self.assertIn("one PR", body)
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], s["tasks"], s["worktree"]), ("RUNNING", ["t_1", "t_3"], s0["worktree"]))
        self.assertEqual([a["role"] for a in s["attempts"]], ["worker", "architect", "worker"])
        self.assertNoBlockNoTriage()

    def test_a_refusal_with_no_reason_still_goes_back_to_the_worker(self):
        self.start()
        self.split_asked()
        self.board_set("t_2", "done", runs=architect_said({"verdict": "no_go"}))
        self.assertEqual(self.deliver(), "RUNNING")
        self.assertEqual(self.field(self.creates()[-1], "--assignee"), "worker")

    def keep_asking(self, answer, times):
        task = "t_1"
        for _ in range(times):
            self.board_set(task, "done", runs=asked_to_split())
            self.assertEqual(self.deliver(), "RUNNING")
            self.board_set(f"t_{len(self.creates())}", "done", runs=architect_said(answer))
            result = self.deliver()
            task = f"t_{len(self.creates())}"
        return task, result

    def test_a_card_that_keeps_coming_back_too_big_ends_in_an_owner_item(self):
        self.start()
        task, _ = self.keep_asking(SPLIT, 3)                 # the worker's round limit of splits
        self.board_set(task, "done", runs=asked_to_split())
        self.assertEqual(self.deliver(), "WAITING_OWNER")
        self.assertEqual(len(self.writes_of("edit")), 3)
        self.assertNoBlockNoTriage()

    def test_refusals_past_the_architects_round_limit_end_in_an_owner_item(self):
        self.start()
        _, result = self.keep_asking({"verdict": "no_go", "reason": "One PR."}, 3)
        self.assertEqual(result, "WAITING_OWNER")
        self.assertEqual(self.tracker.writes, [])
        self.assertNoBlockNoTriage()

    def test_a_split_that_reaches_the_limit_does_not_start_another_architect(self):
        self.start()
        s = kanban_run.load(self.state_dir, "nt-7")
        kanban_run.write(self.state_dir, s, splits=3)
        count = len(self.creates())
        self.split_asked()
        self.assertEqual(kanban_run.load(self.state_dir, "nt-7")["phase"], "WAITING_OWNER")
        self.assertEqual(len(self.creates()), count)

    # ---- the architect's own task is the run's

    def test_a_blocked_task_of_the_architect_is_accounted_for_by_the_run(self):
        self.start()
        self.split_asked()
        self.board_set("t_2", "blocked")
        listed = lambda: [{"id": "t_2", "title": "split"}, {"id": "t_9", "title": "elsewhere"}]
        board = lambda task: json.loads(self.board.read_text()).get(task) or {"task": {"id": task}, "events": []}
        found = kanban_run.board_blocks(self.state_dir, listed=listed, board=board)
        self.assertEqual([b["task"] for b in found], ["t_9"])

    def test_a_pending_architect_holds_its_account(self):
        self.start()
        self.split_asked()
        files = kanban_run.run_files(self.state_dir)
        board = lambda ids: [json.loads(self.board.read_text())[i] for i in ids]
        self.assertEqual(kanban_run.held_profiles(files, board=board), ["reviewer"])     # the architect, not the worker


if __name__ == "__main__":
    unittest.main()
