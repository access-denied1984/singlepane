#!/usr/bin/env python3
"""The event inbox of Annex E (issue #23): append, torn lines, routing to lock keys, one handler per key at a time,
retry with backoff and the owner item."""
import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from unittest import mock  # noqa: E402
from singlepane.core import alarms, events  # noqa: E402
from singlepane.settings import workflow  # noqa: E402

T0 = 1_800_000_000.0
LIMITS = workflow.build().limits.events


def limited(**events_table):
    return workflow.build(project={"limits": {"events": events_table}}, project_name="p").limits.events


def run_file(state_dir, run_id, **fields):
    folder = Path(state_dir) / "kanban"
    folder.mkdir(parents=True, exist_ok=True)
    record = {"id": run_id, "schema": 2, "run_id": run_id, "kind": "card", "project": "p", "card": None, "tasks": [],
              "pr": None, "parent_run": None, "phase": "RUNNING", **fields}
    (folder / f"{run_id}.json").write_text(json.dumps(record))


class EventCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-events-"))
        self.addCleanup(__import__("shutil").rmtree, self.dir, ignore_errors=True)
        self.state = self.dir / "state"
        self.state.mkdir()
        self.seen, self.gave_up, self.scheduled, self.reported = [], [], [], []

    def ev(self, kind="run.resume", subject="card:1", run=None, project="p", **data):
        return events.event("test", kind, project, subject, data or {"generation": "g"}, run=run,
                            observed_at="2026-12-02T10:00:00+00:00")

    def handlers(self, **special):
        def record(event):
            self.seen.append(event["id"])
        return {kind: special.get(kind, record) for kind in events.KINDS}

    def dispatch(self, handlers=None, now=T0, workers=1, limits=LIMITS, **kw):
        return events.dispatch([self.state], handlers or self.handlers(), workers=workers, now=lambda: now,
                               limits_of=lambda state_dir: limits,
                               give_up=lambda e, error, attempts: self.gave_up.append((e["id"], error, attempts)),
                               schedule=lambda at: self.scheduled.append(at),
                               report=self.reported.append, **kw)


class Record(EventCase):
    def test_an_event_has_the_fields_of_annex_e(self):
        e = self.ev("board.task_done", "board:t_1", task="t_1")
        self.assertEqual(sorted(e), ["data", "id", "kind", "observed_at", "project", "run", "source", "subject", "v"])
        self.assertEqual((e["v"], e["run"], e["data"]), (1, None, {"task": "t_1"}))

    def test_the_id_is_the_same_for_the_same_source_facts(self):
        self.assertEqual(self.ev(task="t_1")["id"], self.ev(task="t_1")["id"])
        self.assertNotEqual(self.ev(task="t_1")["id"], self.ev(task="t_2")["id"])

    def test_an_event_of_an_unknown_shape_is_refused_by_the_constructor(self):
        with self.assertRaises(ValueError):
            events.event("s", "run.resume", "p", "card:1", "not an object")


class Inbox(EventCase):
    def test_events_are_read_back_in_the_order_they_were_appended(self):
        a, b = self.ev(generation="1"), self.ev(generation="2")
        self.assertTrue(events.append(self.state, a))
        self.assertTrue(events.append(self.state, b))
        self.assertEqual([e["id"] for e in events.read(self.state)[0]], [a["id"], b["id"]])

    def test_the_same_event_is_one_event(self):
        a = self.ev()
        self.assertTrue(events.append(self.state, a))
        self.assertFalse(events.append(self.state, dict(a)))
        self.assertEqual(len(events.read(self.state)[0]), 1)

    def test_a_handled_event_is_not_appended_again(self):
        a = self.ev()
        events.append(self.state, a)
        self.dispatch()
        self.assertFalse(events.append(self.state, dict(a)))

    def test_a_torn_last_line_is_moved_to_rejected_and_reported_once_later_lines_are_kept(self):
        a = self.ev(generation="1")
        events.append(self.state, a)
        inbox = self.state / "events" / "inbox.jsonl"
        with inbox.open("a") as handle:
            handle.write('{"v": 1, "id": "tor')          # a writer died in the middle of a line
        b = self.ev(generation="2")
        events.append(self.state, b)                      # the next append must not glue to the torn line
        self.dispatch()
        self.assertEqual(self.seen, [a["id"], b["id"]])
        rejected = (self.state / "events" / "inbox.rejected").read_text().splitlines()
        self.assertEqual(rejected, ['{"v": 1, "id": "tor'])
        self.assertEqual(len(self.reported), 1)
        self.assertIn("inbox.rejected", self.reported[0])
        self.dispatch()
        self.assertEqual(len(self.reported), 1)           # said once
        self.assertEqual([e["id"] for e in events.read(self.state)[0]], [a["id"], b["id"]])

    def test_a_line_that_is_no_event_is_rejected_too(self):
        events.append(self.state, self.ev())
        with (self.state / "events" / "inbox.jsonl").open("a") as handle:
            handle.write('{"v": 1, "kind": "run.resume"}\n[1, 2]\n')
        self.dispatch()
        self.assertEqual(len((self.state / "events" / "inbox.rejected").read_text().splitlines()), 2)

    def test_an_unknown_kind_is_kept_unhandled_and_reported_once(self):
        odd = events.event("test", "pr.exploded", "p", "pr:1", {"number": 1})
        events.append(self.state, odd)
        events.append(self.state, self.ev())
        self.dispatch()
        self.dispatch()
        self.assertEqual(len(self.seen), 1)               # the known event ran, the unknown one did not
        self.assertEqual([e["id"] for e in events.read(self.state)[0]][0], odd["id"])
        self.assertEqual(len([r for r in self.reported if "pr.exploded" in r]), 1)
        self.assertFalse(events.is_done(self.state, odd["id"]))

    def test_a_known_kind_with_no_handler_is_recorded_and_changes_nothing(self):
        e = self.ev("pr.closed", "pr:3", number=3, head="abc")
        events.append(self.state, e)
        self.dispatch(handlers={})
        self.assertTrue(events.is_done(self.state, e["id"]))

    def test_processed_events_leave_the_inbox_after_a_day_and_their_marker_stays(self):
        e = self.ev()
        events.append(self.state, e)
        self.dispatch()
        self.assertEqual(events.compact(self.state, LIMITS.keep_done, now=T0 + 3600), 0)
        self.assertEqual(events.compact(self.state, LIMITS.keep_done, now=T0 + 3 * 86400), 1)
        self.assertEqual(events.read(self.state)[0], [])
        self.assertTrue(events.is_done(self.state, e["id"]))
        self.assertFalse(events.append(self.state, dict(e)))


class Routing(EventCase):
    def index(self):
        run_file(self.state, "p-1", card=1, tasks=["t_1", "t_2"], pr={"number": 11, "head": "a", "url": "u"})
        run_file(self.state, "p-fix-11", kind="fix", card=None, parent_run="p-1", tasks=["t_9"], pr_number=11,
                 pr={"number": 11, "head": "a", "url": "u"})
        run_file(self.state, "p-2", card=2, tasks=["t_3"])
        run_file(self.state, "p-sync-5", kind="sync", card=None, tasks=["t_5"], pr_number=5)
        (self.state / "kanban" / "p-1.assessment.json").write_text("{}")
        return events.rebuild_index(self.state)

    def key(self, index, kind, **data):
        return events.route(index, events.event("t", kind, "p", "x:1", data, run=data.pop("run", None)))

    def test_a_card_run_its_fix_run_and_its_pr_share_one_lock_key(self):
        index = self.index()
        self.assertEqual(self.key(index, "board.task_done", task="t_1"), ("card:p#1", "p-1"))
        self.assertEqual(self.key(index, "board.task_done", task="t_9"), ("card:p#1", "p-fix-11"))
        self.assertEqual(self.key(index, "pr.merged", number=11, head="a", base="b", merge_sha="c")[0], "card:p#1")
        self.assertEqual(self.key(index, "run.resume", run="p-fix-11", generation="g"), ("card:p#1", "p-fix-11"))

    def test_another_card_has_another_key(self):
        index = self.index()
        self.assertEqual(self.key(index, "board.task_done", task="t_3"), ("card:p#2", "p-2"))
        self.assertEqual(self.key(index, "card.changed", number=2, fields=[], status="x", state="open")[0], "card:p#2")

    def test_an_event_of_no_card_goes_to_the_key_of_its_project(self):
        index = self.index()
        self.assertEqual(self.key(index, "board.task_done", task="t_5"), ("project:p", "p-sync-5"))
        self.assertEqual(self.key(index, "pr.opened", number=77, head="a", base="b"), ("project:p", None))
        self.assertEqual(self.key(index, "queue.changed")[0], "project:p")

    def test_the_index_is_a_file_rebuilt_from_the_run_files(self):
        self.index()
        stored = json.loads((self.state / "events" / "index.json").read_text())
        self.assertEqual(stored["board"]["t_1"], 1)
        self.assertEqual(stored["pr"]["11"], 1)
        (self.state / "kanban" / "p-2.json").unlink()
        self.assertNotIn("t_3", events.rebuild_index(self.state)["board"])


class Dispatch(EventCase):
    def test_events_of_one_key_are_handled_in_inbox_order_once(self):
        ids = []
        for n in range(4):
            e = self.ev(generation=str(n))
            events.append(self.state, e)
            ids.append(e["id"])
        self.dispatch()
        self.dispatch()
        self.assertEqual(self.seen, ids)

    def test_the_marker_is_written_after_the_handler_returns(self):
        e = self.ev()
        events.append(self.state, e)
        during = []
        self.dispatch(self.handlers(**{"run.resume": lambda event: during.append(events.is_done(self.state, event["id"]))}))
        self.assertEqual(during, [False])
        self.assertTrue(events.is_done(self.state, e["id"]))
        marker = self.state / "events" / "done" / hashlib.sha256(e["id"].encode()).hexdigest()
        self.assertTrue(marker.exists())

    def test_a_crash_before_the_marker_repeats_the_handler_and_nothing_else(self):
        e = self.ev()
        events.append(self.state, e)
        original = events.mark_done

        def die(state_dir, event_id, now=None):
            raise KeyboardInterrupt("killed between the handler and the marker")
        events.mark_done = die
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.dispatch()
        finally:
            events.mark_done = original
        self.assertEqual(self.seen, [e["id"]])
        self.assertFalse(events.is_done(self.state, e["id"]))
        self.dispatch()
        self.assertEqual(self.seen, [e["id"]] * 2)        # the handler ran again, and only that
        self.assertTrue(events.is_done(self.state, e["id"]))
        self.dispatch()
        self.assertEqual(len(self.seen), 2)

    def test_two_dispatchers_at_once_handle_each_event_of_a_key_once_in_order(self):
        ids = []
        for n in range(6):
            e = self.ev(generation=str(n))
            events.append(self.state, e)
            ids.append(e["id"])
        inside, overlap, order = [0], [False], []

        def slow(event):
            inside[0] += 1
            overlap[0] = overlap[0] or inside[0] > 1
            time.sleep(0.02)
            order.append(event["id"])
            inside[0] -= 1
        handlers = self.handlers(**{"run.resume": slow})
        threads = [threading.Thread(target=self.dispatch, args=(handlers,)) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(order, ids)
        self.assertFalse(overlap[0])

    def test_a_key_another_dispatcher_holds_is_left_for_the_next_pass_when_not_waiting(self):
        run_file(self.state, "p-1", card=1, tasks=["t_1"])
        run_file(self.state, "p-2", card=2, tasks=["t_2"])
        held = events.event("test", "board.task_done", "p", "board:t_1", {"task": "t_1"})
        free = events.event("test", "board.task_done", "p", "board:t_2", {"task": "t_2"})
        events.append(self.state, held)
        events.append(self.state, free)
        began = time.monotonic()
        with events.hold(self.state, "card:p#1"):
            self.dispatch(workers=2, wait=False)
            elapsed = time.monotonic() - began
        self.assertEqual(self.seen, [free["id"]])
        self.assertLess(elapsed, 2)
        self.assertFalse(events.is_done(self.state, held["id"]))
        self.dispatch(wait=False)                          # the holder is gone: the left event is handled now
        self.assertEqual(self.seen, [free["id"], held["id"]])

    def test_only_the_asked_kinds_are_handled_and_the_others_stay_for_their_own_dispatcher(self):
        kept, taken = self.ev("board.task_done", "board:t_1", task="t_1"), self.ev("slot.free", "queue", generation="g")
        events.append(self.state, kept)
        events.append(self.state, taken)
        self.dispatch(kinds=("slot.free",))
        self.assertEqual(self.seen, [taken["id"]])
        self.assertFalse(events.is_done(self.state, kept["id"]))
        self.dispatch()
        self.assertEqual(self.seen, [taken["id"], kept["id"]])

    def test_by_default_a_held_key_is_waited_for(self):
        e = self.ev()
        events.append(self.state, e)
        release = threading.Event()
        lock = events.hold(self.state, "project:p")
        lock.__enter__()
        threading.Timer(0.2, lambda: (lock.__exit__(None, None, None), release.set())).start()
        self.dispatch()
        self.assertTrue(release.is_set())
        self.assertEqual(self.seen, [e["id"]])

    def test_runs_of_different_cards_are_handled_in_parallel(self):
        run_file(self.state, "p-1", card=1, tasks=["t_1"])
        run_file(self.state, "p-2", card=2, tasks=["t_2"])
        events.append(self.state, self.ev("board.task_done", "board:t_1", task="t_1"))
        events.append(self.state, self.ev("board.task_done", "board:t_2", task="t_2"))
        meet = threading.Barrier(2, timeout=5)
        handlers = self.handlers(**{"board.task_done": lambda event: meet.wait()})
        self.dispatch(handlers, workers=2)                # one handler waits for the other: both are inside at once
        self.assertFalse(meet.broken)

    def test_one_worker_never_runs_two_keys_at_once(self):
        run_file(self.state, "p-1", card=1, tasks=["t_1"])
        run_file(self.state, "p-2", card=2, tasks=["t_2"])
        events.append(self.state, self.ev("board.task_done", "board:t_1", task="t_1"))
        events.append(self.state, self.ev("board.task_done", "board:t_2", task="t_2"))
        inside, most = [0], [0]

        def slow(event):
            inside[0] += 1
            most[0] = max(most[0], inside[0])
            time.sleep(0.05)
            inside[0] -= 1
        self.dispatch(self.handlers(**{"board.task_done": slow}), workers=1)
        self.assertEqual(most[0], 1)

    def test_stop_ends_the_pass_after_the_event_that_asked(self):
        for n in range(3):
            events.append(self.state, self.ev(generation=str(n)))
        self.dispatch(stop=lambda record: len(self.seen) >= 1)
        self.assertEqual(len(self.seen), 1)
        self.dispatch()
        self.assertEqual(len(self.seen), 3)

    def test_stop_is_asked_after_a_failed_handler_too(self):
        run_file(self.state, "p-1", card=1, tasks=["t_1"])
        run_file(self.state, "p-2", card=2, tasks=["t_2"])
        for task in ("t_1", "t_2"):
            events.append(self.state, self.ev("board.task_done", f"board:{task}", task=task))
        asked = []

        def boom(event):
            raise RuntimeError("the merge failed after moving HEAD")
        self.dispatch(self.handlers(**{"board.task_done": boom}), stop=lambda e: asked.append(e["id"]) or True)
        self.assertEqual(len(asked), 1)                       # no event starts after it
        self.assertEqual(len(events.retries(self.state)), 1)

    def test_the_event_handed_to_the_handler_knows_its_run(self):
        run_file(self.state, "p-1", card=1, tasks=["t_1"])
        events.append(self.state, self.ev("board.task_done", "board:t_1", task="t_1"))
        got = []
        self.dispatch(self.handlers(**{"board.task_done": got.append}))
        self.assertEqual(got[0]["run"], "p-1")


class Retry(EventCase):
    def failing(self, times=99):
        calls = []

        def handler(event):
            calls.append(event["id"])
            if len(calls) <= times:
                raise RuntimeError("forge down")
        handler.calls = calls
        return handler

    def test_a_failed_handler_leaves_the_event_with_attempts_and_a_time(self):
        e = self.ev()
        events.append(self.state, e)
        self.dispatch(self.handlers(**{"run.resume": self.failing()}))
        row = events.retries(self.state)[e["id"]]
        self.assertEqual((row["attempts"], row["next_at"], row["error"]), (1, T0 + 60, "RuntimeError: forge down"))
        self.assertFalse(events.is_done(self.state, e["id"]))

    def test_it_waits_one_five_fifteen_sixty_minutes_then_goes_to_the_owner(self):
        e = self.ev()
        events.append(self.state, e)
        handler = self.failing()
        handlers = self.handlers(**{"run.resume": handler})
        now = T0
        for wait in (60, 300, 900, 3600):
            self.dispatch(handlers, now=now)
            row = events.retries(self.state)[e["id"]]
            self.assertEqual(row["next_at"], now + wait)
            self.dispatch(handlers, now=now + wait - 1)    # too early: nothing runs
            now += wait
        self.assertEqual(len(handler.calls), 4)
        self.assertEqual(self.gave_up, [])
        self.dispatch(handlers, now=now)                    # the fifth failure
        self.assertEqual(len(handler.calls), 5)
        self.assertEqual(self.gave_up, [(e["id"], "RuntimeError: forge down", 5)])
        self.dispatch(handlers, now=now + 10 * 3600)        # given up: no more tries, no second item
        self.assertEqual((len(handler.calls), len(self.gave_up)), (5, 1))
        self.assertTrue(events.retries(self.state)[e["id"]]["given_up"])

    def test_a_retry_that_succeeds_marks_the_event_and_clears_the_row(self):
        e = self.ev()
        events.append(self.state, e)
        handlers = self.handlers(**{"run.resume": self.failing(times=1)})
        self.dispatch(handlers)
        self.dispatch(handlers, now=T0 + 61)
        self.assertTrue(events.is_done(self.state, e["id"]))
        self.assertNotIn(e["id"], events.retries(self.state))

    def test_a_pending_retry_schedules_one_run_at_the_earliest_time(self):
        events.append(self.state, self.ev(generation="1"))
        self.dispatch(self.handlers(**{"run.resume": self.failing()}))
        self.assertEqual(self.scheduled, [T0 + 60])
        self.scheduled.clear()
        self.dispatch(self.handlers(), now=T0 + 61)
        self.assertEqual(self.scheduled, [])                # nothing pending any more

    def test_later_events_of_the_key_wait_for_the_failed_one_but_other_keys_go_on(self):
        run_file(self.state, "p-1", card=1, tasks=["t_1"])
        run_file(self.state, "p-2", card=2, tasks=["t_2"])
        first = self.ev("board.task_done", "board:t_1", task="t_1")
        second = self.ev("run.resume", "card:1", run="p-1", generation="2")
        other = self.ev("board.task_done", "board:t_2", task="t_2")
        for e in (first, second, other):
            events.append(self.state, e)

        def fail_first(event):
            if event["id"] == first["id"]:
                raise RuntimeError("boom")
            self.seen.append(event["id"])
        handlers = self.handlers(**{"board.task_done": fail_first, "run.resume": fail_first})
        self.dispatch(handlers)
        self.assertEqual(self.seen, [other["id"]])

    def test_once_an_event_is_given_up_the_next_one_of_its_key_runs(self):
        first, second = self.ev(generation="1"), self.ev(generation="2")
        events.append(self.state, first)
        events.append(self.state, second)

        def fail_first(event):
            if event["id"] == first["id"]:
                raise RuntimeError("boom")
            self.seen.append(event["id"])
        handlers = self.handlers(**{"run.resume": fail_first})
        now = T0
        for wait in (0, 60, 300, 900, 3600):
            now += wait
            self.dispatch(handlers, now=now)
        self.assertEqual(self.seen, [second["id"]])        # the pass that gave up goes on to the next event
        self.assertEqual(len(self.gave_up), 1)

class BrokenBytes(EventCase):
    def torn_in_a_multibyte_character(self):
        events.append(self.state, self.ev(generation="1"))
        with (self.state / "events" / "inbox.jsonl").open("ab") as handle:
            handle.write('{"v": 1, "id": "€'.encode()[:-1])        # the writer died inside the three bytes of a euro sign
        events.append(self.state, self.ev(generation="2"))

    def test_a_line_cut_inside_a_utf8_character_is_rejected_and_the_lines_after_it_are_handled(self):
        self.torn_in_a_multibyte_character()
        self.dispatch()
        self.assertEqual(len(self.seen), 2)
        rejected = (self.state / "events" / "inbox.rejected").read_bytes()
        self.assertTrue(rejected.startswith(b'{"v": 1, "id": "\xe2\x82'))     # the bytes are kept as they were
        self.assertEqual(len(self.reported), 1)

    def test_reading_and_appending_survive_a_line_cut_inside_a_character(self):
        self.torn_in_a_multibyte_character()
        good, bad = events.read(self.state)
        self.assertEqual((len(good), len(bad)), (2, 1))
        self.assertTrue(events.append(self.state, self.ev(generation="3")))

    def test_compact_keeps_a_line_it_cannot_decode_for_repair(self):
        self.torn_in_a_multibyte_character()
        events.compact(self.state, LIMITS.keep_done, T0)
        self.assertEqual(len(events.read(self.state)[0]), 2)


class Limits(EventCase):
    """The retry and the inbox numbers are the limits of the state dir's project, not constants."""

    def failing_all(self):
        def handler(event):
            raise RuntimeError("forge down")
        return self.handlers(**{kind: handler for kind in events.KINDS})

    def test_a_project_with_two_failures_gives_up_while_another_keeps_five(self):
        other = self.dir / "other"
        other.mkdir()
        mine, theirs = events.event("test", "run.resume", "p", "card:1", {"generation": "g"}), \
            events.event("test", "run.resume", "q", "card:1", {"generation": "g"})
        events.append(self.state, mine)
        events.append(other, theirs)
        limits = {str(self.state): limited(max_failures=2), str(other): LIMITS}
        now = T0
        for _ in range(4):
            events.dispatch([self.state, other], self.failing_all(), now=lambda: now, limits_of=lambda d: limits[str(d)],
                            give_up=lambda e, error, attempts: self.gave_up.append((e["id"], attempts)),
                            schedule=lambda at: None, report=self.reported.append)
            now += 4000
        self.assertEqual(self.gave_up, [(mine["id"], 2)])
        self.assertTrue(events.retries(self.state)[mine["id"]]["given_up"])
        row = events.retries(other)[theirs["id"]]
        self.assertEqual((row["attempts"], row["given_up"]), (4, False))

    def test_an_event_failing_alarm_after_times_is_told_to_the_owner_once_while_it_keeps_retrying(self):
        e = self.ev()
        events.append(self.state, e)
        handlers = self.failing_all()
        now = T0
        with mock.patch.object(alarms, "report") as alarm:
            for wait in (60, 300):
                self.dispatch(handlers, now=now)
                now += wait
            self.assertEqual(alarm.call_count, 1)              # the second failure
            self.assertIn(e["id"], alarm.call_args.args[0])
            self.dispatch(handlers, now=now)                     # the third failure
            self.assertEqual(alarm.call_count, 1)
        self.assertEqual(self.gave_up, [])
        self.assertFalse(events.retries(self.state)[e["id"]]["given_up"])

    def test_alarm_after_equal_to_max_failures_still_alarms(self):
        e = self.ev()
        events.append(self.state, e)
        with mock.patch.object(alarms, "report") as alarm:
            self.dispatch(self.failing_all(), now=T0, limits=limited(alarm_after=1, max_failures=1))
        self.assertEqual(alarm.call_count, 1)

    def test_alarm_after_beyond_max_failures_alarms_when_the_event_gives_up(self):
        e = self.ev()
        events.append(self.state, e)
        limits = limited(max_failures=1, alarm_after=5)
        self.assertEqual(limits.alarm_after, 5)             # accepted as written; max_failures is the effective bound
        now = T0
        with mock.patch.object(alarms, "report") as alarm:
            self.dispatch(self.failing_all(), now=now, limits=limits)
            self.assertEqual(alarm.call_count, 1)
            self.assertTrue(events.retries(self.state)[e["id"]]["given_up"])
            for _ in range(3):
                now += 4000
                self.dispatch(self.failing_all(), now=now, limits=limits, retry_given_up=True)
            self.assertEqual(alarm.call_count, 1)

    def test_an_event_is_told_once_across_retry_given_up(self):
        e = self.ev()
        events.append(self.state, e)
        now = T0
        with mock.patch.object(alarms, "report") as alarm:
            for _ in range(8):
                self.dispatch(self.failing_all(), now=now)
                now += 4000
            self.assertEqual(alarm.call_count, 1)
            self.assertTrue(events.retries(self.state)[e["id"]]["given_up"])
            for _ in range(4):
                self.dispatch(self.failing_all(), now=now, retry_given_up=True)
                now += 4000
            self.assertEqual(alarm.call_count, 1)

    def test_alarm_after_of_the_project_decides_the_failure_that_alarms(self):
        e = self.ev()
        events.append(self.state, e)
        with mock.patch.object(alarms, "report") as alarm:
            self.dispatch(self.failing_all(), now=T0, limits=limited(alarm_after=1))
        self.assertEqual(alarm.call_count, 1)

    def test_the_backoff_is_the_projects(self):
        e = self.ev()
        events.append(self.state, e)
        self.dispatch(self.failing_all(), limits=limited(backoff=[7, 8, 9, 10]))
        self.assertEqual(events.retries(self.state)[e["id"]]["next_at"], T0 + 7)

    def test_a_handled_event_stays_as_long_as_the_projects_keep_done(self):
        e = self.ev()
        events.append(self.state, e)
        events.mark_done(self.state, e["id"], T0)
        self.assertEqual(events.compact(self.state, 100, now=T0 + 50), 0)
        self.assertEqual(events.compact(self.state, 100, now=T0 + 101), 1)


class GivenUp(EventCase):
    def give_up(self, handlers):
        e = self.ev()
        events.append(self.state, e)
        now = T0
        for wait in (0, 60, 300, 900, 3600):
            now += wait
            self.dispatch(handlers, now=now)
        self.assertTrue(events.retries(self.state)[e["id"]]["given_up"])
        return e, now

    def test_an_explicit_run_tries_a_given_up_event_again_from_the_first_attempt(self):
        fixed = []
        broken = {"on": True}

        def handler(event):
            if broken["on"]:
                raise RuntimeError("forge down")
            fixed.append(event["id"])
        handlers = self.handlers(**{"run.resume": handler})
        e, now = self.give_up(handlers)
        broken["on"] = False
        self.dispatch(handlers, now=now + 10)                       # the tick's dispatch leaves a given-up event alone
        self.assertEqual(fixed, [])
        self.dispatch(handlers, now=now + 20, retry_given_up=True)
        self.assertEqual(fixed, [e["id"]])
        self.assertTrue(events.is_done(self.state, e["id"]))
        self.assertNotIn(e["id"], events.retries(self.state))

    def test_a_given_up_event_that_fails_again_starts_the_backoff_over(self):
        handler = Retry.failing(self, times=99)
        handlers = self.handlers(**{"run.resume": handler})
        e, now = self.give_up(handlers)
        before = len(handler.calls)
        self.dispatch(handlers, now=now + 20, retry_given_up=True)
        row = events.retries(self.state)[e["id"]]
        self.assertEqual((len(handler.calls), row["attempts"], row["given_up"], row["next_at"]),
                         (before + 1, 1, False, now + 20 + 60))
        self.assertEqual(len(self.gave_up), 1)

    def test_a_recovered_event_is_reported_to_the_caller_so_its_owner_item_can_be_closed(self):
        recovered = []
        handlers = self.handlers()
        e, now = self.give_up(self.handlers(**{"run.resume": Retry.failing(self, times=99)}))
        events.dispatch([self.state], handlers, workers=1, now=lambda: now + 20, retry_given_up=True, limits_of=lambda d: LIMITS,
                        report=self.reported.append, recovered=lambda event: recovered.append(event["id"]))
        self.assertEqual(recovered, [e["id"]])


if __name__ == "__main__":
    unittest.main()
