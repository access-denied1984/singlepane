#!/usr/bin/env python3
"""Per-run dispatch: the sweep's handler split into `board.task_done`, `run.resume` and `reconcile.subject`, and the
triggers (tick/sweep, `kanban deliver`, the board hook) that append events instead of calling delivery."""
import json
import os
import sys
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kanban_run as base  # noqa: E402
from singlepane import cli  # noqa: E402
from singlepane.adapters.github import git_tools  # noqa: E402
from singlepane.adapters.github.git_tools import TargetError  # noqa: E402
from singlepane.core.handoff import HandoffError  # noqa: E402
from singlepane.core.items import Store  # noqa: E402
from singlepane.settings import workflow  # noqa: E402
import subprocess  # noqa: E402
from singlepane.core import events, kanban_run, run_events  # noqa: E402


class RunEventCase(unittest.TestCase):
    setUp = base.KanbanRun.setUp
    calls = base.KanbanRun.calls
    board_set = base.KanbanRun.board_set
    work = base.KanbanRun.work

    def open_pr(self, **kw):
        with self.lock:
            self.opened.append(kw)
        return f"https://pr/{len(self.opened)}"

    def start(self, number=7):
        s = kanban_run.start(self.project, number, self.state_dir, self.tracker, worker="worker", reviewer="reviewer")
        self.work(s)
        return s

    def handlers(self, **kw):
        return run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                   self.sent.append, open_pr=self.open_pr, latest_release=lambda project: None, **kw)

    def event(self, kind, run=None, **data):
        return events.event("test", kind, "p", f"run:{run}", data, run=run)

    def dispatch(self, table, **kw):
        return events.dispatch([self.state_dir], table, limits_of=lambda state_dir: self.project.workflow.limits.events, **kw)

    def inbox_kinds(self):
        return [e["kind"] for e in events.read(self.state_dir)[0]]

    def run_phase(self, run_id="nt-7"):
        return kanban_run.load(self.state_dir, run_id)["phase"]

    def recording(self, table):
        order = []
        wrapped = {kind: (lambda record, f=handler: (order.append(record["id"]), f(record))[1])
                   for kind, handler in table.items()}
        return wrapped, order


class Setup(RunEventCase):
    def setUp(self):
        super().setUp()
        self.lock = threading.Lock()


class BoardTaskDone(Setup):
    def test_the_event_delivers_its_run(self):
        self.start()
        self.board_set("t_1", "done")
        handlers = self.handlers()
        events.append(self.state_dir, self.event("board.task_done", task="t_1"))
        self.dispatch(handlers.table())
        self.assertEqual((self.run_phase(), len(self.opened)), ("PR_OPEN", 1))
        self.assertEqual(handlers.changed, {"nt-7": "PR_OPEN"})

    def test_an_event_for_a_run_in_another_phase_is_recorded_on_the_run_and_changes_nothing(self):
        self.start()
        self.board_set("t_1", "done")
        handlers = self.handlers()
        first = self.event("board.task_done", task="t_1")
        events.append(self.state_dir, first)
        self.dispatch(handlers.table())
        again = events.event("test", "board.task_done", "p", "board:t_1", {"task": "t_1", "n": 2})
        events.append(self.state_dir, again)
        self.dispatch(handlers.table())
        self.assertEqual(len(self.opened), 1)
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual([(e["id"], e["kind"], e["phase"]) for e in s["ignored_events"]],
                         [(again["id"], "board.task_done", "PR_OPEN")])

    def test_a_run_remembers_as_many_ignored_events_as_its_project_keeps(self):
        self.project = replace(self.project, workflow=workflow.build(
            project={"limits": {"run_events": {"ignored_kept": 2}}}, project_name="p"))
        self.start()
        self.board_set("t_1", "done")
        handlers = self.handlers()
        events.append(self.state_dir, self.event("board.task_done", task="t_1"))
        self.dispatch(handlers.table())
        for n in range(2, 6):
            events.append(self.state_dir, events.event("test", "board.task_done", "p", "board:t_1", {"task": "t_1", "n": n}))
            self.dispatch(handlers.table())
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual(len(s["ignored_events"]), 2)

    def test_a_task_that_is_no_runs_is_ignored(self):
        handlers = self.handlers()
        events.append(self.state_dir, self.event("board.task_done", task="t_404"))
        self.dispatch(handlers.table())
        self.assertEqual(handlers.changed, {})


class Concurrency(Setup):
    def test_board_done_reconcile_and_deliver_for_one_run_handle_each_event_once_in_order(self):
        self.start()
        self.board_set("t_1", "done")
        handlers = self.handlers()
        table, order = self.recording(handlers.table())
        sent = [events.event("hook", "board.task_done", "p", "board:t_1", {"task": "t_1"}, id="hook-1"),
                events.event("reconcile", "reconcile.subject", "p", "run:nt-7", {"generation": "g1"}, run="nt-7"),
                events.event("cli", "board.task_done", "p", "board:t_1", {"task": "t_1", "by": "deliver"}, id="cli-1")]
        for record in sent:
            events.append(self.state_dir, record)
        threads = [threading.Thread(target=self.dispatch, args=(table,)) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(order[:3], [r["id"] for r in sent])               # inbox order, each once
        self.assertEqual(len(order), len(set(order)))
        self.assertEqual(len(self.opened), 1)                              # one PR for three triggers
        self.assertEqual(self.run_phase(), "PR_OPEN")

    def test_two_runs_are_delivered_in_parallel(self):
        self.start(7)
        self.start(8)
        self.board_set("t_1", "done")
        self.board_set("t_2", "done")
        meet = threading.Barrier(2, timeout=10)

        def open_pr(**kw):
            meet.wait()                                  # each delivery waits for the other one to be inside
            return self.open_pr(**kw)
        handlers = run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                       self.sent.append, open_pr=open_pr, latest_release=lambda project: None)
        events.append(self.state_dir, self.event("board.task_done", task="t_1"))
        events.append(self.state_dir, self.event("board.task_done", task="t_2"))
        self.dispatch(handlers.table(), workers=2)
        self.assertEqual((self.run_phase("nt-7"), self.run_phase("nt-8")), ("PR_OPEN", "PR_OPEN"))
        self.assertFalse(meet.broken)


class Crash(Setup):
    def test_a_crash_after_the_pr_was_opened_and_before_the_marker_opens_no_second_pr(self):
        self.start()
        self.board_set("t_1", "done")
        handlers = self.handlers()
        record = self.event("board.task_done", task="t_1")
        events.append(self.state_dir, record)
        with mock.patch.object(events, "mark_done", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.dispatch(handlers.table())
        self.assertEqual(len(self.opened), 1)
        self.assertFalse(events.is_done(self.state_dir, record["id"]))
        self.dispatch(handlers.table())                  # the event is handled again: it only reads
        self.assertEqual(len(self.opened), 1)
        self.assertTrue(events.is_done(self.state_dir, record["id"]))
        self.assertEqual(self.run_phase(), "PR_OPEN")


class Reconcile(Setup):
    def reconcile(self, handlers, run="nt-7"):
        record = events.event("reconcile", "reconcile.subject", "p", f"run:{run}", {"generation": "g"}, run=run)
        events.append(self.state_dir, record)
        table = {"reconcile.subject": handlers.table()["reconcile.subject"]}
        self.dispatch(table)
        return [e for e in events.read(self.state_dir)[0] if e["id"] != record["id"]]

    def test_a_done_board_task_is_emitted_as_an_event_and_nothing_is_delivered(self):
        self.start()
        self.board_set("t_1", "done")
        emitted = self.reconcile(self.handlers())
        self.assertEqual([(e["kind"], e["data"]["task"], e["run"]) for e in emitted], [("board.task_done", "t_1", "nt-7")])
        self.assertEqual((self.opened, self.run_phase()), ([], "RUNNING"))

    def test_a_working_board_task_gives_run_resume(self):
        self.start()
        self.board_set("t_1", "running")
        emitted = self.reconcile(self.handlers())
        self.assertEqual([e["kind"] for e in emitted], ["run.resume"])

    def test_a_run_that_waits_in_a_resumable_phase_gets_run_resume(self):
        self.start()
        s = kanban_run.load(self.state_dir, "nt-7")
        kanban_run.write(self.state_dir, s, phase="WAITING_DECISION", awaiting="publish_fixes")
        emitted = self.reconcile(self.handlers())
        self.assertEqual([e["kind"] for e in emitted], ["run.resume"])

    def test_a_finished_run_emits_nothing(self):
        self.start()
        s = kanban_run.load(self.state_dir, "nt-7")
        kanban_run.write(self.state_dir, s, phase="MERGED")
        self.assertEqual(self.reconcile(self.handlers()), [])

    def test_an_unreachable_board_emits_nothing_and_changes_nothing(self):
        self.start()
        with mock.patch.object(kanban_run, "board_task", side_effect=OSError("board down")):
            emitted = self.reconcile(self.handlers())
        self.assertEqual((emitted, self.run_phase()), ([], "RUNNING"))

    def test_the_same_generation_is_the_same_event(self):
        self.start()
        self.board_set("t_1", "done")
        handlers = self.handlers()
        self.reconcile(handlers)
        self.reconcile(handlers)
        self.assertEqual(self.inbox_kinds().count("board.task_done"), 1)


class Sweep(Setup):
    def sweep(self, **kw):
        return kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                self.sent.append, open_pr=self.open_pr, latest_release=lambda project: None, **kw)

    def test_a_sweep_enqueues_a_reconcile_per_run_and_dispatches_what_it_found(self):
        self.start()
        self.board_set("t_1", "done")
        self.assertEqual(self.sweep(), {"nt-7": "PR_OPEN"})
        kinds = self.inbox_kinds()
        self.assertEqual(kinds[0], "reconcile.subject")
        self.assertIn("board.task_done", kinds)

    def test_a_sweep_with_nothing_to_do_changes_nothing(self):
        self.start()
        self.board_set("t_1", "running")
        self.assertEqual(self.sweep(), {})
        self.assertEqual(self.opened, [])

    def test_stop_ends_the_sweep_after_the_delivery_that_asked(self):
        self.start(7)
        self.start(8)
        self.board_set("t_1", "done")
        self.board_set("t_2", "done")
        self.sweep(stop=lambda: True)
        self.assertEqual(len(self.opened), 1)            # reconciles move nothing: the first delivery is the one stop ends after
        self.assertEqual((self.run_phase("nt-7"), self.run_phase("nt-8")), ("PR_OPEN", "RUNNING"))


class Triggers(Setup):
    def machine(self):
        return SimpleNamespace(projects={"p": self.project}, event_workers=1, owner_channel=None, language={})

    def patched(self):
        stack = mock.patch.multiple(cli, state_dir_of=lambda repo: self.state_dir, tracker_for=lambda project: self.tracker)
        return stack

    def test_kanban_deliver_appends_an_event_and_dispatches_it(self):
        self.start()
        self.board_set("t_1", "done")
        args = SimpleNamespace(action="deliver", run="nt-7", config="/nonexistent/machine.toml")
        with self.patched(), mock.patch.object(kanban_run, "gh_open_pr", self.open_pr), \
                mock.patch.object(cli, "notifier", return_value=self.sent.append), \
                mock.patch.object(kanban_run, "latest_of", return_value="master"), mock.patch("builtins.print") as shown:
            self.assertEqual(cli.run_kanban_command(args, self.machine()), 0)
        shown.assert_called_with("PR_OPEN")
        self.assertEqual(len(self.opened), 1)
        sent = [e for e in events.read(self.state_dir)[0] if e["source"] == "cli"]
        self.assertEqual([(e["kind"], e["data"]["task"], e["run"]) for e in sent], [("board.task_done", "t_1", "nt-7")])

    def test_two_manual_delivers_are_two_events(self):
        self.start()
        a = run_events.deliver_event(self.project, kanban_run.load(self.state_dir, "nt-7"))
        b = run_events.deliver_event(self.project, kanban_run.load(self.state_dir, "nt-7"))
        self.assertNotEqual(a["id"], b["id"])

    def test_the_hook_event_names_the_task_and_is_found_in_the_project_of_its_run(self):
        self.start()
        payload = json.dumps({"hook_event_name": "kanban_task_completed", "extra": {"task_id": "t_1"}})
        with self.patched():
            record = cli.append_board_done(payload, self.machine())
        self.assertEqual((record["kind"], record["project"], record["data"]["task"]), ("board.task_done", "p", "t_1"))
        self.assertEqual([e["id"] for e in events.read(self.state_dir)[0]], [record["id"]])

    def test_a_hook_for_a_task_that_is_no_runs_appends_nothing(self):
        self.start()
        payload = json.dumps({"extra": {"task_id": "t_404"}})
        with self.patched():
            self.assertIsNone(cli.append_board_done(payload, self.machine()))
            self.assertIsNone(cli.append_board_done("", self.machine()))
            self.assertIsNone(cli.append_board_done("not json", self.machine()))
        self.assertEqual(events.read(self.state_dir)[0], [])

    def test_the_hook_appends_then_starts_events_run_detached_and_answers_at_once(self):
        self.start()
        payload = json.dumps({"extra": {"task_id": "t_1"}})
        home = self.dir / "home"
        started = []
        with self.patched(), mock.patch.dict(os.environ, {"HOME": str(home), "HARNESS_SWEEP_LOCK": str(self.dir / "l")}), \
                mock.patch.object(cli.config, "load", return_value=self.machine()), \
                mock.patch.object(cli.sys, "stdin", SimpleNamespace(read=lambda: payload)), \
                mock.patch.object(cli.subprocess, "Popen", side_effect=lambda argv, **kw: (started.append(argv), mock.MagicMock())[1]), \
                mock.patch("builtins.print") as shown:
            os.environ.pop("HARNESS_SWEEP", None)
            self.assertEqual(cli.run_board_done(), 0)
        shown.assert_called_with("{}")
        self.assertEqual(self.inbox_kinds(), ["board.task_done"])
        self.assertIn([sys.executable, "-m", "singlepane", "events", "run"], started)


class Commands(Setup):
    def machine(self):
        return SimpleNamespace(projects={"p": self.project}, event_workers=2, owner_channel=None, language={})

    def run_cli(self, *argv):
        args = cli.argparse.Namespace(command="events", config="/nonexistent/machine.toml", action=argv[0],
                                      id=argv[1] if len(argv) > 1 else None, json=False)
        out = []
        with mock.patch.multiple(cli, state_dir_of=lambda repo: self.state_dir, tracker_for=lambda project: self.tracker), \
                mock.patch.object(kanban_run, "gh_open_pr", self.open_pr), \
                mock.patch.object(kanban_run, "latest_of", return_value="master"), \
                mock.patch.object(cli, "notifier", return_value=self.sent.append), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            code = cli.run_events_command(args, self.machine())
        return code, out

    def test_events_run_handles_the_inbox(self):
        self.start()
        self.board_set("t_1", "done")
        events.append(self.state_dir, self.event("board.task_done", task="t_1"))
        code, out = self.run_cli("run")
        self.assertEqual((code, self.run_phase()), (0, "PR_OPEN"))

    def test_events_list_shows_each_event_with_its_state(self):
        self.start()
        a = self.event("board.task_done", task="t_1")
        b = self.event("run.resume", "nt-7", generation="1")
        events.append(self.state_dir, a)
        events.append(self.state_dir, b)
        events.mark_done(self.state_dir, a["id"])
        code, out = self.run_cli("list")
        self.assertEqual(code, 0)
        text = "\n".join(out)
        self.assertRegex(text, rf"{a['id']}\s+board.task_done\s+done")
        self.assertRegex(text, rf"{b['id']}\s+run.resume\s+pending")

    def test_events_show_prints_the_event_and_its_retry_row(self):
        a = self.event("run.resume", "nt-7", generation="1")
        events.append(self.state_dir, a)
        events.write_atomic(self.state_dir / "events" / "retry.json",
                            json.dumps({a["id"]: {"attempts": 2, "next_at": 5.0, "error": "boom", "given_up": False}}))
        code, out = self.run_cli("show", a["id"])
        shown = json.loads("\n".join(out))
        self.assertEqual((code, shown["event"]["id"], shown["retry"]["attempts"], shown["state"]), (0, a["id"], 2, "retry"))

    def test_events_show_of_an_unknown_id_fails(self):
        code, out = self.run_cli("show", "nope")
        self.assertEqual(code, 2)


class GiveUp(Setup):
    def test_after_five_failures_the_owner_is_told_which_event_failed(self):
        self.start()
        handlers = self.handlers()
        record = self.event("run.resume", "nt-7", generation="1")
        events.append(self.state_dir, record)
        table = {"run.resume": mock.Mock(side_effect=RuntimeError("forge down"))}
        now = 1_800_000_000.0
        for wait in (0, 60, 300, 900, 3600):
            now += wait
            run_events.dispatch([self.project], lambda repo: self.state_dir, table, self.sent.append,
                                workers=1, now=lambda n=now: n, schedule=lambda at: None)
        self.assertEqual(len(self.sent), 1)
        text = str(self.sent[0])
        self.assertIn(record["id"], text)
        self.assertIn("run.resume", text)
        self.assertIn("forge down", text)

T0 = 1_800_000_000.0


class Crashed(BaseException):
    """A process that dies: nothing in the handler or the dispatcher catches it."""


class FakeGitHub:
    """The calls of `gh_open_pr` as GitHub answers them: `pr list --head` prints the URL of the open PR or nothing."""
    def __init__(self):
        self.prs = []

    def __call__(self, repo, *args):
        if args[:2] == ("pr", "create"):
            self.prs.append((args[args.index("--head") + 1], f"https://github.com/o/r/pull/{len(self.prs) + 1}"))
            return self.prs[-1][1]
        if args[:2] == ("pr", "list"):
            head = args[args.index("--head") + 1]
            return next((url for branch, url in self.prs if branch == head), "")
        if args[:2] == ("api", "user"):
            return "me"
        if args[:3] == ("api", "-X", "POST") and args[3].endswith("/requested_reviewers"):
            return ""
        raise AssertionError(f"unexpected gh call: {args}")


class DeliveryErrors(Setup):
    def table(self, **kw):
        handlers = run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                       self.sent.append, **kw)
        return handlers.table()

    def failing(self, error):
        def open_pr(**kw):
            raise error
        return open_pr

    def test_a_failed_delivery_stays_for_a_retry_whatever_the_error_is(self):
        for error in (kanban_run.KanbanError("gh pr create: boom"), subprocess.CalledProcessError(1, "git push"),
                      HandoffError("no handoff")):
            with self.subTest(error=type(error).__name__):
                self.setUp()
                self.start()
                self.board_set("t_1", "done")
                record = self.event("board.task_done", task="t_1")
                events.append(self.state_dir, record)
                self.dispatch(self.table(open_pr=self.failing(error), latest_release=lambda project: None), now=lambda: T0)
                row = events.retries(self.state_dir)[record["id"]]
                self.assertEqual((row["attempts"], row["next_at"]), (1, T0 + 60))
                self.assertFalse(events.is_done(self.state_dir, record["id"]))
                self.assertEqual(self.run_phase(), "RUNNING")

    def test_a_delivery_that_works_on_the_retry_marks_the_event(self):
        self.start()
        self.board_set("t_1", "done")
        record = self.event("board.task_done", task="t_1")
        events.append(self.state_dir, record)
        self.dispatch(self.table(open_pr=self.failing(kanban_run.KanbanError("boom")), latest_release=lambda project: None),
                      now=lambda: T0)
        self.dispatch(self.table(open_pr=self.open_pr, latest_release=lambda project: None), now=lambda: T0 + 61)
        self.assertTrue(events.is_done(self.state_dir, record["id"]))
        self.assertEqual((self.run_phase(), len(self.opened)), ("PR_OPEN", 1))

    def test_a_missing_release_stays_for_a_retry_and_the_owner_is_told_once(self):
        self.start()
        self.board_set("t_1", "done")
        record = self.event("run.resume", "nt-7", generation="1")
        events.append(self.state_dir, record)

        def no_release(project):
            raise TargetError("no origin/release-* branches")
        self.dispatch(self.table(open_pr=self.open_pr, latest_release=no_release), now=lambda: T0)
        self.assertEqual(events.retries(self.state_dir)[record["id"]]["attempts"], 1)
        self.assertEqual((len(self.opened), len(self.sent)), (0, 1))


class ProjectLimits(Setup):
    def test_a_project_with_two_failures_gives_up_while_another_project_keeps_five(self):
        other_dir = self.state_dir.parent / "state-q"
        other_dir.mkdir()
        mine = replace(self.project, workflow=workflow.build(project={"limits": {"events": {"max_failures": 2}}},
                                                              project_name="p"))
        other = replace(self.project, name="q", repo="/elsewhere", key="q")
        dirs = {mine.repo: self.state_dir, other.repo: other_dir}
        table = {kind: mock.Mock(side_effect=RuntimeError("forge down")) for kind in events.KINDS}
        first = events.event("test", "run.resume", "p", "project", {"generation": "1"})
        second = events.event("test", "run.resume", "q", "project", {"generation": "1"})
        events.append(self.state_dir, first)
        events.append(other_dir, second)
        now = T0
        for _ in range(4):
            run_events.dispatch([mine, other], dirs.get, table, self.sent.append, workers=1, now=lambda n=now: n,
                                schedule=lambda at: None)
            now += 4000
        self.assertTrue(events.retries(self.state_dir)[first["id"]]["given_up"])
        row = events.retries(other_dir)[second["id"]]
        self.assertEqual((row["attempts"], row["given_up"]), (4, False))


class OwnerItem(Setup):
    def give_up(self, record, table, now=T0):
        for wait in (0, 60, 300, 900, 3600):
            now += wait
            run_events.dispatch([self.project], lambda repo: self.state_dir, table, self.sent.append, workers=1,
                                now=lambda n=now: n, schedule=lambda at: None)
        return now

    def test_after_five_failures_the_run_gets_an_open_owner_item_naming_the_event(self):
        self.start()
        record = self.event("run.resume", "nt-7", generation="1")
        events.append(self.state_dir, record)
        self.give_up(record, {"run.resume": mock.Mock(side_effect=RuntimeError("forge down"))})
        items = Store(self.state_dir).read("run:nt-7")["items"]
        self.assertEqual([(i["id"], i["status"], i["source"]) for i in items], [(f"event:{record['id']}", "open", "event")])
        for text in (record["id"], "run.resume", "forge down", "events run"):
            self.assertIn(text, items[0]["text"])

    def test_an_event_of_no_run_has_no_item_but_the_owner_is_told(self):
        record = events.event("test", "run.resume", "p", "project", {"generation": "1"})
        events.append(self.state_dir, record)
        self.give_up(record, {"run.resume": mock.Mock(side_effect=RuntimeError("forge down"))})
        self.assertFalse((self.state_dir / "items").exists())
        self.assertEqual(len(self.sent), 1)

    def test_events_run_after_the_cause_is_fixed_handles_the_event_and_closes_its_item(self):
        self.start()
        record = self.event("run.resume", "nt-7", generation="1")
        events.append(self.state_dir, record)
        now = self.give_up(record, {"run.resume": mock.Mock(side_effect=RuntimeError("forge down"))})
        handled = []
        table = {"run.resume": handled.append}
        run_events.dispatch([self.project], lambda repo: self.state_dir, table, self.sent.append, workers=1,
                            now=lambda: now + 5, schedule=lambda at: None)
        self.assertEqual(handled, [])                                       # the tick leaves it alone
        run_events.dispatch([self.project], lambda repo: self.state_dir, table, self.sent.append, workers=1,
                            now=lambda: now + 10, schedule=lambda at: None, retry_given_up=True)
        self.assertEqual([r["id"] for r in handled], [record["id"]])
        item = Store(self.state_dir).read("run:nt-7")["items"][0]
        self.assertEqual((item["status"], item["by"]), ("done", "action:events"))
        self.assertIn(record["id"], item["evidence"])


class Recovery(Setup):
    def test_a_crash_between_open_pr_and_the_run_write_reuses_the_open_pr(self):
        self.start()
        self.board_set("t_1", "done")
        github = FakeGitHub()
        table = run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                    self.sent.append, open_pr=git_tools.gh_open_pr,
                                    latest_release=lambda project: None).table()
        record = self.event("board.task_done", task="t_1")
        events.append(self.state_dir, record)
        real_write = kanban_run.write

        def write(state_dir, s, **fields):
            if fields.get("phase") == "PR_OPEN":
                raise Crashed()                                           # the PR exists, the run does not know yet
            return real_write(state_dir, s, **fields)
        with mock.patch.object(git_tools, "gh", github), mock.patch.object(kanban_run, "write", write):
            with self.assertRaises(Crashed):
                self.dispatch(table)
        self.assertEqual((len(github.prs), self.run_phase()), (1, "RUNNING"))
        with mock.patch.object(git_tools, "gh", github):
            self.dispatch(table)
        self.assertEqual(len(github.prs), 1)                              # the open PR was found, not opened again
        s = kanban_run.load(self.state_dir, "nt-7")
        self.assertEqual((s["phase"], kanban_run.pr_url(s)), ("PR_OPEN", github.prs[0][1]))

    def test_gh_open_pr_reuses_the_open_pr_of_the_branch(self):
        github = FakeGitHub()
        github.prs.append(("feat/x", "https://github.com/o/r/pull/9"))
        with mock.patch.object(git_tools, "gh", github):
            url = git_tools.gh_open_pr("/r", "master", "feat/x", "title", "body")
        self.assertEqual((url, len(github.prs)), ("https://github.com/o/r/pull/9", 1))

    def test_gh_open_pr_opens_one_when_the_branch_has_none(self):
        github = FakeGitHub()
        with mock.patch.object(git_tools, "gh", github):
            url = git_tools.gh_open_pr("/r", "master", "feat/x", "title", "body")
        self.assertEqual((url, len(github.prs)), ("https://github.com/o/r/pull/1", 1))


class ManualDeliverBehindARetry(Setup):
    def test_a_deliver_behind_an_event_that_waits_for_a_retry_fails_and_asks_for_the_retry_time(self):
        self.start()
        self.board_set("t_1", "done")
        earlier = self.event("run.resume", "nt-7", generation="1")
        events.append(self.state_dir, earlier)
        run_events.dispatch([self.project], lambda repo: self.state_dir,
                            {"run.resume": mock.Mock(side_effect=RuntimeError("forge down"))}, self.sent.append,
                            now=lambda: T0, schedule=lambda at: None)
        scheduled = []
        with self.assertRaises(kanban_run.KanbanError) as raised:
            run_events.deliver(self.project, lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                               "nt-7", now=lambda: T0 + 1, schedule=scheduled.append, open_pr=self.open_pr,
                               latest_release=lambda project: None)
        self.assertIn(earlier["id"], str(raised.exception))
        self.assertEqual((scheduled, len(self.opened), self.run_phase()), ([T0 + 60], 0, "RUNNING"))
        pending = [e for e in events.read(self.state_dir)[0] if e["source"] == "cli"]
        self.assertEqual(len(pending), 1)
        self.assertFalse(events.is_done(self.state_dir, pending[0]["id"]))

    def test_a_failed_manual_delivery_asks_for_its_retry_too(self):
        self.start()
        self.board_set("t_1", "done")
        scheduled = []

        def open_pr(**kw):
            raise kanban_run.KanbanError("boom")
        with self.assertRaises(kanban_run.KanbanError):
            run_events.deliver(self.project, lambda repo: self.state_dir, lambda project: self.tracker, self.sent.append,
                               "nt-7", now=lambda: T0, schedule=scheduled.append, open_pr=open_pr,
                               latest_release=lambda project: None)
        self.assertEqual(scheduled, [T0 + 60])


class Config(Setup):
    def machine(self):
        return SimpleNamespace(projects={"p": self.project}, event_workers=1, owner_channel=None, language={})

    def test_the_detached_events_run_reads_the_config_the_hook_was_given(self):
        self.start()
        payload = json.dumps({"extra": {"task_id": "t_1"}})
        started = []
        with mock.patch.multiple(cli, state_dir_of=lambda repo: self.state_dir, tracker_for=lambda project: self.tracker), \
                mock.patch.dict(os.environ, {"HOME": str(self.dir / "home"), "HARNESS_SWEEP_LOCK": str(self.dir / "l")}), \
                mock.patch.object(cli.config, "load", return_value=self.machine()) as loaded, \
                mock.patch.object(cli.sys, "stdin", SimpleNamespace(read=lambda: payload)), \
                mock.patch.object(cli.subprocess, "Popen", side_effect=lambda argv, **kw: (started.append(argv), mock.MagicMock())[1]), \
                mock.patch("builtins.print"):
            os.environ.pop("HARNESS_SWEEP", None)
            cli.run_board_done("/etc/other/machine.toml")
        loaded.assert_called_with("/etc/other/machine.toml")
        self.assertIn([sys.executable, "-m", "singlepane", "--config", "/etc/other/machine.toml", "events", "run"], started)

    def test_the_scheduled_retry_runs_with_the_config_of_the_command_that_asked(self):
        with mock.patch.object(cli.event_inbox, "schedule_run") as scheduled:
            cli.event_scheduler("/etc/other/machine.toml")(T0)
        scheduled.assert_called_once_with(T0, argv=[sys.executable, "-m", "singlepane", "--config", "/etc/other/machine.toml",
                                                    "events", "run"])


class Settings(unittest.TestCase):
    def test_event_workers_is_a_machine_setting_from_one_to_eight_default_two(self):
        from singlepane.settings import config
        fields = {f.name: f for f in config.fields(config.Machine)}
        self.assertEqual(fields["event_workers"].default, 2)
        for bad in (0, 9, "2", True):
            with self.assertRaises(config.ConfigError):
                config.check_event_workers(bad)
        self.assertEqual(config.check_event_workers(8), 8)

    def test_the_machine_file_sets_it_and_a_shared_file_may_not(self):
        import tempfile
        from singlepane.settings import config
        with tempfile.TemporaryDirectory() as raw:
            machine, shared = Path(raw) / "machine.toml", Path(raw) / "harness.toml"
            machine.write_text('event_workers = 3\n[pools.c]\nclient = "claude"\n')
            self.assertEqual(config.load(path=machine, shared=None).event_workers, 3)
            shared.write_text("event_workers = 4\n")
            with self.assertRaisesRegex(config.ConfigError, "event_workers"):
                config.load(path=machine, shared=shared)


class RecoveryWithRealHandler(Setup):
    """The full path: the real `board.task_done` handler and the item gate, five failures, the owner item, a failing
    manual `events run`, then a later backoff attempt that delivers."""

    def table(self, open_pr):
        return run_events.Handlers([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                   self.sent.append, open_pr=open_pr, latest_release=lambda project: None).table()

    def failing(self):
        def open_pr(**kw):
            raise kanban_run.KanbanError("gh pr create: boom")
        return open_pr

    def go(self, table, now, **kw):
        run_events.dispatch([self.project], lambda repo: self.state_dir, table, self.sent.append, workers=1,
                            now=lambda: now, schedule=lambda at: None, **kw)

    def given_up(self):
        self.start()
        self.board_set("t_1", "done")
        record = self.event("board.task_done", task="t_1")
        events.append(self.state_dir, record)
        now = T0
        for wait in (0, 60, 300, 900, 3600):
            now += wait
            self.go(self.table(self.failing()), now)
        return record, now

    def item(self, record):
        return next(i for i in Store(self.state_dir).read("run:nt-7")["items"] if i["id"] == f"event:{record['id']}")

    def run_state(self):
        return kanban_run.load(self.state_dir, "nt-7")

    def test_the_item_survives_a_failed_manual_run_and_closes_on_the_later_success(self):
        record, now = self.given_up()
        self.assertEqual(self.item(record)["status"], "open")
        self.go(self.table(self.failing()), now + 10, retry_given_up=True)         # the owner's run fails again
        self.assertEqual(self.item(record)["status"], "open")
        self.assertFalse(events.is_done(self.state_dir, record["id"]))
        self.go(self.table(self.open_pr), now + 10 + 61)                            # the next backoff attempt works
        self.assertTrue(events.is_done(self.state_dir, record["id"]))
        self.assertEqual((self.run_phase(), len(self.opened)), ("PR_OPEN", 1))
        item = self.item(record)
        self.assertEqual((item["status"], item["by"]), ("done", "action:events"))

    def test_the_own_item_does_not_stop_the_redelivery_nor_opens_a_board_task(self):
        record, now = self.given_up()
        tasks = list(self.run_state()["tasks"])
        self.go(self.table(self.open_pr), now + 10, retry_given_up=True)
        self.assertEqual((self.run_phase(), len(self.opened)), ("PR_OPEN", 1))
        self.assertEqual(self.run_state()["tasks"], tasks)
        self.assertEqual(self.item(record)["status"], "done")

    def test_a_redelivery_that_fails_keeps_the_item_open(self):
        record, now = self.given_up()
        self.go(self.table(self.failing()), now + 10, retry_given_up=True)
        self.assertEqual((self.item(record)["status"], len(self.opened)), ("open", 0))
        self.assertFalse(events.is_done(self.state_dir, record["id"]))

    def test_another_open_item_still_stops_the_delivery(self):
        record, now = self.given_up()
        Store(self.state_dir).collect("run:nt-7", [dict(id="x:1", subject="run:nt-7", source="comment", ref="x", thread=None,
                                                        author="a", text="fix this", created_at="2026-01-01T00:00:00+00:00")])
        self.go(self.table(self.open_pr), now + 10, retry_given_up=True)
        self.assertEqual(len(self.opened), 0)


if __name__ == "__main__":
    unittest.main()
