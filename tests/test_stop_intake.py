#!/usr/bin/env python3
"""The owner's Stop and Start: Stop sets `[queue] intake = off` in the machine file and, per the project's
`stop.running`, lets running runs finish or ends them through the single-card stop; Start sets `intake = on`. There is
no Stop all. Tasks the removed Stop all left blocked are unblocked once and its `stopped` field is dropped."""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.core import controls, owner_stop, queue_rule, workers  # noqa: E402
from singlepane.settings import config, workflow  # noqa: E402

MACHINE = ('# the machine\n[pools.c]\nclient = "claude"\n[projects.alpha]\nrepo = "/a"\nkey = "A"\ndelivery = "push"\n'
           '[projects.beta]\nrepo = "/b"\nkey = "B"\ndelivery = "push"\n')
REASON = "Stopped by the owner: stop all; resume with Start"


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.machine_file = self.dir / "machine.toml"
        self.machine_file.write_text(MACHINE)
        self.machine_file.chmod(0o600)
        self.mode = self.dir / "mode.json"
        self.controls = self.dir / "controls.json"

    def machine(self):
        return config.load(self.machine_file)

    def press(self, button):
        return cli.run_switch(button, self.machine(), self.machine_file)

    def intake(self, name="alpha"):
        return self.machine().projects[name].workflow.queue.intake


class Switch(Base):
    def test_stop_then_start_toggles_intake(self):
        self.assertEqual(self.intake(), "on")
        self.assertEqual(self.press("stop"), 0)
        self.assertEqual((self.intake("alpha"), self.intake("beta"), self.machine().workflow.queue.intake), ("off",) * 3)
        self.assertEqual(self.press("start"), 0)
        self.assertEqual((self.intake("alpha"), self.intake("beta"), self.machine().workflow.queue.intake), ("on",) * 3)

    def test_nothing_starts_while_intake_is_off(self):
        queued = [{"id": "card:alpha:1", "kind": "card", "project": "alpha", "ref": 1, "payload": {}, "state": "queued",
                   "added_at": 1.0, "attempts": 0, "run": None, "reserved_at": None, "token": None}]

        def picked():
            document = self.machine().projects["alpha"].workflow
            facts = queue_rule.Facts(settings={"alpha": queue_rule.settings_for(document, ["pr_fixes", "cards"])},
                                     machine_limit=5, project_limits={})
            return queue_rule.next(queued, [], facts)

        self.press("stop")
        self.assertIsNone(picked())
        self.press("start")
        self.assertEqual(picked()["id"], "card:alpha:1")

    def test_a_second_stop_and_a_start_without_stop_change_nothing_else(self):
        self.press("stop")
        self.press("stop")
        self.assertEqual(self.machine_file.read_text().count("intake"), 1)
        self.press("start")
        self.press("start")
        self.assertEqual(self.machine_file.read_text().count("intake"), 1)
        self.assertTrue(self.machine_file.read_text().startswith("# the machine\n[pools.c]"))
        self.assertEqual(self.machine_file.stat().st_mode & 0o777, 0o600)

    def test_a_key_the_machine_file_already_holds_is_replaced_not_repeated(self):
        self.machine_file.write_text(MACHINE + '[defaults.workflow.queue]\nintake = "on"   # all\n'
                                     '[projects.beta.workflow.queue]\nkinds = ["card"]\nintake = "on"\n')
        self.press("stop")
        text = self.machine_file.read_text()
        self.assertEqual(text.count("intake"), 2)
        self.assertEqual((self.intake("alpha"), self.intake("beta")), ("off", "off"))
        self.assertIn('kinds = ["card"]', text)

    def test_stop_leaves_the_work_mode_alone(self):
        self.mode.write_text(json.dumps({"kind": "nonstop", "max_active": 2}))
        self.press("stop")
        self.assertEqual(json.loads(self.mode.read_text()), {"kind": "nonstop", "max_active": 2})

    def test_there_is_no_stop_all(self):
        self.assertFalse(hasattr(cli, "stopping"))
        with self.assertRaises(SystemExit):
            cli.main(["stop-all"])


class Running(Base):
    def projects(self):
        return SimpleNamespace(
            workflow=SimpleNamespace(limits=SimpleNamespace(workers=SimpleNamespace(grace=0.1, kill_wait=0.1))),
            projects={})

    def test_the_setting_defaults_to_finish_and_takes_stop(self):
        self.assertEqual(workflow.build().stop.running, "finish")
        self.assertEqual(workflow.build(project={"stop": {"running": "stop"}}, project_name="p").stop.running, "stop")
        with self.assertRaises(workflow.WorkflowError):
            workflow.build(project={"stop": {"running": "kill"}}, project_name="p")

    def test_stop_ends_the_running_runs_of_a_project_set_to_stop(self):
        self.machine_file.write_text(MACHINE + '[projects.alpha.workflow.stop]\nrunning = "stop"\n')
        ended = []
        with mock.patch.object(cli, "running_tasks", side_effect=lambda machine, name: {"alpha": ["t_a"], "beta": ["t_b"]}[name]), \
                mock.patch.object(cli, "owner_kanban", side_effect=lambda *a: {"task": {"id": a[1]}}), \
                mock.patch.object(workers, "end_task", side_effect=lambda shown, task, *a, **k: ended.append(task) or []):
            self.assertEqual(self.press("stop"), 0)
        self.assertEqual(ended, ["t_a"])        # beta finishes: its `stop.running` is the default
        self.assertEqual(self.intake("alpha"), "off")

    def test_finish_ends_nothing(self):
        with mock.patch.object(cli, "running_tasks", return_value=["t_a"]), \
                mock.patch.object(workers, "end_task") as end_task:
            self.assertEqual(self.press("stop"), 0)
        end_task.assert_not_called()

    def test_a_worker_that_survives_is_reported_and_the_stop_stays_recorded(self):
        self.machine_file.write_text(MACHINE + '[defaults.workflow.stop]\nrunning = "stop"\n')
        with mock.patch.object(cli, "running_tasks", return_value=["t_a"]), \
                mock.patch.object(cli, "owner_kanban", return_value={"task": {"id": "t_a"}}), \
                mock.patch.object(workers, "end_task", return_value=[4242]):
            self.assertEqual(self.press("stop"), 1)
        self.assertEqual(self.intake("alpha"), "off")

    def test_only_running_tasks_of_active_runs_are_taken(self):
        runs = [{"phase": "RUNNING", "tasks": ["t_old", "t_run"]}, {"phase": "RUNNING", "tasks": ["t_blk"]},
                {"phase": "PR_OPEN", "tasks": ["t_pr"]}, {"phase": "RUNNING", "tasks": []}]
        files = []
        for number, run in enumerate(runs):
            path = self.dir / f"r{number}.json"
            path.write_text(json.dumps(run))
            files.append(path)
        statuses = {"t_run": "running", "t_blk": "blocked", "t_pr": "running"}
        machine = SimpleNamespace(projects={"p": SimpleNamespace(repo=self.dir)})
        with mock.patch.object(cli, "state_dir_of", lambda repo: repo), \
                mock.patch.object(cli.kanban_run, "run_files", lambda d: files), \
                mock.patch.object(cli.kanban_run, "board_tasks",
                                  lambda ids: [{"task": {"id": i, "status": statuses[i]}} for i in ids]):
            self.assertEqual(cli.running_tasks(machine, "p"), ["t_run"])


class Board:
    def __init__(self, tasks):
        self.tasks, self.calls = dict(tasks), []   # id -> (status, block reason)

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "show":
            status, reason = self.tasks[args[1]]
            events = [{"kind": "blocked", "payload": {"reason": reason}}] if reason else []
            return {"task": {"id": args[1], "status": status}, "events": events}
        if args[0] == "unblock":
            self.tasks[args[1]] = ("ready", None)


class Leftovers(Base):
    def stored(self, **more):
        self.controls.write_text(json.dumps({"queue": [], "stopped": ["t_a", "t_b", "t_c"], **more}))

    def test_tasks_still_blocked_by_stop_all_are_unblocked_once_and_the_field_is_dropped(self):
        self.stored()
        board = Board({"t_a": ("blocked", REASON), "t_b": ("blocked", "a question"), "t_c": ("running", None)})
        self.assertEqual(owner_stop.unblock_leftovers(board, self.controls), ["t_a"])
        self.assertEqual([c for c in board.calls if c[0] == "unblock"], [("unblock", "t_a")])
        self.assertEqual(board.tasks["t_b"], ("blocked", "a question"))
        self.assertNotIn("stopped", json.loads(self.controls.read_text()))
        board.calls.clear()
        self.assertEqual(owner_stop.unblock_leftovers(board, self.controls), [])
        self.assertEqual(board.calls, [])

    def test_a_queue_change_made_while_the_board_is_asked_survives_the_rewrite(self):
        self.stored()
        board = Board({"t_a": ("blocked", REASON), "t_b": ("blocked", "a question"), "t_c": ("running", None)})
        entry = {"kind": "card", "project": "p", "number": 5}
        asked = board.__call__

        def enqueue_meanwhile(*args):
            result = asked(*args)
            if args[0] == "unblock":
                controls.update(self.controls, queue=lambda current: [*current, entry])
            return result
        owner_stop.unblock_leftovers(enqueue_meanwhile, self.controls)
        stored = json.loads(self.controls.read_text())
        self.assertEqual(stored["queue"], [entry])
        self.assertNotIn("stopped", stored)

    def test_a_task_the_board_cannot_be_asked_about_is_kept_for_the_next_pass(self):
        self.stored()
        board = Board({"t_a": ("blocked", REASON), "t_b": ("blocked", "a question")})   # t_c is unknown: show raises
        self.assertEqual(owner_stop.unblock_leftovers(board, self.controls), ["t_a"])
        self.assertEqual(json.loads(self.controls.read_text())["stopped"], ["t_c"])

    def test_a_file_without_the_field_is_not_touched(self):
        self.controls.write_text(json.dumps({"queue": []}))
        before = self.controls.read_bytes()
        self.assertEqual(owner_stop.unblock_leftovers(Board({}), self.controls), [])
        self.assertEqual(self.controls.read_bytes(), before)
        self.assertEqual(owner_stop.unblock_leftovers(Board({}), self.dir / "missing.json"), [])

    def test_a_controls_change_before_the_migration_keeps_the_ids(self):
        self.stored()
        controls.update(self.controls, jobs={"pr_fixes": False})
        self.assertEqual(json.loads(self.controls.read_text())["stopped"], ["t_a", "t_b", "t_c"])

    def test_the_controls_no_longer_carry_the_field(self):
        self.stored()
        self.assertNotIn("stopped", controls.load(self.controls))
        self.assertNotIn("stopped", controls.defaults())
        with self.assertRaises(TypeError):
            controls.update(self.controls, stopped=["t_a"])


if __name__ == "__main__":
    unittest.main()
