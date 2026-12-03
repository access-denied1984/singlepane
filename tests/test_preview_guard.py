"""`delivery = "preview"` is one capability for every path that starts, delivers or writes: the tick, and the manual
`harness kanban start | fix-pr | publish | deliver | sweep`. Read-only show, list and blocked stay. A project file that
says preview cannot be turned into an acting delivery by the machine file."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from singlepane import cli
from singlepane.settings import config
from singlepane.core import controls, kanban_run

PREVIEW = config.Project(name="seen", repo="/seen", key="SEE", delivery="preview")
ACTING = config.Project(name="acts", repo="/acts", key="ACT", delivery="pr")
EFFECTS = ("start", "fix_pr", "publish", "deliver", "sweep")


class Guard(unittest.TestCase):
    def setUp(self):
        self.machine = config.Machine({}, {}, None, {"seen": PREVIEW, "acts": ACTING})
        directory = Path(tempfile.mkdtemp())
        controls.update(directory / "controls.json", jobs={"pr_fixes": True})
        self.args = dict(config=str(directory / "machine.toml"))
        self.effects = {name: mock.Mock(return_value={"id": "r", "phase": "P", "tasks": ["t"], "worktree": "w",
                                                      "branch": "b", "threads": []}) for name in EFFECTS}
        self.effects["sweep"].return_value = {}
        self.effects["publish"].return_value = self.effects["deliver"].return_value = "done"
        self.reach = mock.Mock(side_effect=AssertionError("reached the tracker, the pool or a mutation"))
        self.patches = [mock.patch.object(kanban_run, "start" if n == "start" else n, m)
                        for n, m in self.effects.items()]
        self.patches += [mock.patch.object(cli, "state_dir_of", return_value=Path("/state")),
                         mock.patch.object(cli, "notifier", return_value=lambda text: None)]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_command(self, action, project, **fields):
        args = SimpleNamespace(**self.args, action=action, project=project, run=f"{project.upper()[:3]}-1", number=1,
                               pr=1, on=None, on_pr="", json=False, all=False, **fields)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.run_kanban_command(args, self.machine)
        return code, out.getvalue(), err.getvalue()

    def refused(self, action, **fields):
        with mock.patch.object(cli, "tracker_for", self.reach), mock.patch.object(cli, "pick_pair", self.reach):
            code, out, err = self.run_command(action, "seen", **fields)
        self.assertEqual(code, 1, (action, out, err))
        self.assertIn("preview", err)
        for name, effect in self.effects.items():
            effect.assert_not_called()
        self.reach.assert_not_called()

    def test_a_manual_start_fix_publish_and_deliver_of_a_preview_project_are_refused_first(self):
        for action in ("start", "fix-pr", "publish", "deliver"):
            with self.subTest(action=action):
                self.refused(action, worker=None, reviewer=None)
                for effect in self.effects.values():
                    effect.reset_mock()

    def test_a_manual_sweep_leaves_the_preview_project_out_and_keeps_the_others(self):
        code, _, _ = self.run_command("sweep", "seen")
        self.assertEqual(code, 0)
        self.assertEqual(self.effects["sweep"].call_args.args[0], [ACTING])

    def test_a_manual_sweep_with_only_preview_projects_does_not_sweep(self):
        self.machine = config.Machine({}, {}, None, {"seen": PREVIEW})
        self.run_command("sweep", "seen")
        self.effects["sweep"].assert_not_called()

    def test_read_only_commands_still_work_for_a_preview_project(self):
        with mock.patch.object(kanban_run, "load", return_value={"id": "SEE-1"}), \
                mock.patch.object(kanban_run, "run_files", return_value=[]), \
                mock.patch.object(kanban_run, "agent_blocks", return_value=[]), \
                mock.patch.object(kanban_run, "owner_threads", return_value=[]), \
                mock.patch.object(kanban_run, "board_blocks", return_value=[]):
            for action in ("show", "list", "blocked"):
                with self.subTest(action=action):
                    self.assertEqual(self.run_command(action, "seen")[0], 0)

    def test_an_acting_project_is_unchanged(self):
        with mock.patch.object(cli, "tracker_for", return_value="tracker"), \
                mock.patch.object(cli, "pick_pair", return_value=("w", "r")):
            for action, effect in (("start", "start"), ("fix-pr", "fix_pr"), ("publish", "publish")):
                with self.subTest(action=action):
                    code, _, err = self.run_command(action, "acts", worker=None, reviewer=None)
                    self.assertEqual((code, err), (0, ""))
                    self.effects[effect].assert_called_once()
            with self.subTest(action="deliver"), mock.patch.object(cli.run_events, "deliver", return_value="done") as deliver:
                code, _, err = self.run_command("deliver", "acts")
                self.assertEqual((code, err), (0, ""))
                deliver.assert_called_once()


class Override(unittest.TestCase):
    def load(self, shared_delivery, machine_delivery):
        directory = Path(tempfile.mkdtemp())
        (directory / "projects").mkdir()
        (directory / "projects" / "p.toml").write_text(f'delivery = "{shared_delivery}"\n' if shared_delivery else "")
        machine = directory / "machine.toml"
        machine.write_text('[pools.c]\nclient = "claude"\n[projects.p]\nrepo = "/r"\nkey = "P"\n'
                           + (f'delivery = "{machine_delivery}"\n' if machine_delivery else ""))
        return config.load(path=machine, shared=None, projects_dir=directory / "projects").projects["p"]

    def test_the_machine_file_cannot_turn_an_explicit_preview_into_an_acting_delivery(self):
        for machine in ("push", "pr"):
            with self.subTest(machine=machine), self.assertRaisesRegex(config.ConfigError, "preview"):
                self.load("preview", machine)

    def test_the_machine_file_may_turn_a_preview_into_the_local_delivery(self):
        self.assertEqual(self.load("preview", "local").delivery, "local")

    def test_preview_stays_preview_and_other_deliveries_still_override(self):
        self.assertEqual(self.load("preview", None).delivery, "preview")
        self.assertEqual(self.load("preview", "preview").delivery, "preview")
        self.assertEqual(self.load("push", "pr").delivery, "pr")
        self.assertEqual(self.load("pr", "push").delivery, "push")
        self.assertEqual(self.load(None, "preview").delivery, "preview")     # a machine may choose preview itself


if __name__ == "__main__":
    unittest.main()
