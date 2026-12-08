"""The rest of the public surface: `harness path`, `harness install` without a machine file, `harness tracker
set-status` and `agent_harness.api`."""
import contextlib
import importlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.ports import tracker  # noqa: E402

CLONE = Path(__file__).resolve().parent.parent


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(args))
        except SystemExit as stop:
            code = stop.code
    return code, out.getvalue(), err.getvalue()


class Path_(unittest.TestCase):
    def test_each_name_prints_an_existing_folder_of_the_clone(self):
        for name in ("skills", "defaults", "plugins", "schemas", "docs"):
            code, out, _ = run_cli("--config", "/nowhere/machine.toml", "path", name)
            self.assertEqual(code, 0, name)
            self.assertEqual(Path(out.strip()), CLONE / name)
            self.assertTrue(Path(out.strip()).is_dir(), name)

    def test_an_unknown_name_is_refused_and_the_known_ones_are_named(self):
        code, out, err = run_cli("--config", "/nowhere/machine.toml", "path", "nothing")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("nothing", err)
        self.assertIn("skills", err)

    def test_it_needs_no_config_repository(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("HARNESS_CONFIG", None)
            os.environ.pop("SINGLEPANE_CONFIG", None)
            code, out, _ = run_cli("--config", "/nowhere/machine.toml", "path", "skills")
        self.assertEqual(code, 0)
        self.assertTrue(out.strip())


class InstallWithoutMachine(unittest.TestCase):
    def installed(self):
        return mock.patch("singlepane.cli.install_version", return_value=("a" * 40, True, Path("/nowhere/share")))

    def test_no_plugins_runs_before_any_config_repository_exists(self):
        with mock.patch.dict(os.environ), self.installed() as installed, \
                mock.patch("singlepane.cli.pathinstall.have_pip", return_value=True), \
                mock.patch("singlepane.cli.pathinstall.old_distribution_installed", return_value=False), \
                mock.patch("singlepane.cli.pathinstall.installed_from", return_value=False), \
                mock.patch("singlepane.cli.subprocess.run") as pip, \
                mock.patch("singlepane.cli.link_plugins") as link:
            os.environ.pop("HARNESS_CONFIG", None)
            os.environ.pop("SINGLEPANE_CONFIG", None)
            code, out, err = run_cli("--config", "/nowhere/machine.toml", "install", "--no-plugins", "--from-worktree")
        self.assertEqual(code, 0, err)
        installed.assert_called_once()
        pip.assert_not_called()
        link.assert_not_called()

    def test_a_failed_pip_is_reported_and_exits_1(self):
        with self.installed() as installed, \
                mock.patch("singlepane.cli.pathinstall.have_pip", return_value=True), \
                mock.patch("singlepane.cli.pathinstall.old_distribution_installed", return_value=True), \
                mock.patch("singlepane.cli.subprocess.run") as pip:
            pip.return_value = SimpleNamespace(returncode=1, stderr="boom")
            code, _, err = run_cli("--config", "/nowhere/machine.toml", "install", "--no-plugins", "--from-worktree")
        self.assertEqual(code, 1)
        self.assertIn("boom", err)
        installed.assert_not_called()

    def test_plugins_are_linked_unless_skipped(self):
        with self.installed(), \
                mock.patch("singlepane.cli.pathinstall.have_pip", return_value=False), \
                mock.patch("singlepane.cli.link_plugins", return_value=0) as link, \
                mock.patch("singlepane.cli.run_engine_setup", return_value=0), \
                mock.patch("singlepane.cli.link_gateway_hooks", return_value=0):
            code, _, _ = run_cli("--config", "/nowhere/machine.toml", "install", "--from-worktree")
        self.assertEqual(code, 0)
        link.assert_called_once()


class FakeTracker:
    moved = []

    def set_status(self, number, status):
        if status == "nope":
            raise tracker.TrackerError("no status nope")
        FakeTracker.moved.append((number, status))


class SetStatus(unittest.TestCase):
    def setUp(self):
        tracker.FACTORIES["fake"] = lambda project: FakeTracker()
        self.addCleanup(tracker.FACTORIES.pop, "fake", None)
        FakeTracker.moved = []
        self.dir = tempfile.TemporaryDirectory(prefix="harness-setstatus-")
        self.addCleanup(self.dir.cleanup)
        self.machine = Path(self.dir.name) / "machine.toml"
        self.machine.write_text('[pools.c]\nclient = "claude"\n[projects.acme]\nrepo = "/nowhere"\nkey = "ACME"\n'
                                'tracker = "fake"\n')

    def run_set(self, *args):
        return run_cli("--config", str(self.machine), "tracker", "set-status", *args)

    def test_moves_the_card_through_the_projects_tracker(self):
        code, out, err = self.run_set("acme", "7", "review")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(FakeTracker.moved, [(7, "review")])

    def test_unknown_project_is_refused_with_the_known_ones(self):
        code, _, err = self.run_set("other", "7", "review")
        self.assertEqual(code, 2)
        self.assertIn("other", err)
        self.assertIn("acme", err)
        self.assertEqual(FakeTracker.moved, [])

    def test_the_trackers_refusal_is_reported_not_raised(self):
        code, _, err = self.run_set("acme", "7", "nope")
        self.assertEqual(code, 2)
        self.assertIn("no status nope", err)

    def test_a_tracker_without_set_status_is_refused(self):
        tracker.FACTORIES["fake"] = lambda project: object()
        code, _, err = self.run_set("acme", "7", "review")
        self.assertEqual(code, 2)
        self.assertIn("set-status", err)

    def test_the_number_must_be_an_integer(self):
        code, _, _ = self.run_set("acme", "x", "review")
        self.assertEqual(code, 2)


class OldPackageName(unittest.TestCase):
    # files that name the old package on purpose: this test, a historical project file
    HISTORICAL = {"tests/test_public_surface.py", "tests/fixtures/config_repo/projects/acme.toml"}

    def test_no_tracked_file_brings_back_the_old_package_name(self):
        tracked = subprocess.check_output(["git", "ls-files"], cwd=CLONE, text=True).split("\n")
        hits = []
        for rel in tracked:
            path = CLONE / rel
            if rel and rel not in self.HISTORICAL and path.is_file():
                try:
                    if "agent_harness" in path.read_text():
                        hits.append(rel)
                except (UnicodeDecodeError, OSError):
                    continue
        self.assertEqual(hits, [])


class Api(unittest.TestCase):
    NAMES = ("forgejo_transport", "workflow_data", "Issues", "Refused", "ClaimLost", "Neighbours", "Task",
             "Workflow", "header_field", "group_delivery", "shell_command", "load_config", "build_tracker",
             "TrackerError", "register_tracker", "Access", "Blocker", "Card", "Member", "planning")
    SHELL = ("PYTHON", "PYTHON_VALUE_OPTIONS", "SHELLS", "UNDER_XARGS", "Refused", "positional", "walk_command",
             "walk_text")

    def test_exactly_the_designed_names(self):
        api = importlib.import_module("singlepane.api")
        self.assertEqual(sorted(api.__all__), sorted(self.NAMES))
        for name in self.NAMES:
            self.assertTrue(hasattr(api, name), name)

    def test_the_names_are_the_real_objects(self):
        from singlepane import api
        from singlepane.adapters.forgejo import forgejo_issues, forgejo_relations, forgejo_workflow
        self.assertIs(api.Issues, forgejo_issues.Issues)
        self.assertIs(api.Refused, forgejo_issues.Refused)
        self.assertIs(api.ClaimLost, forgejo_relations.ClaimLost)
        self.assertIs(api.Workflow, forgejo_workflow.Workflow)
        self.assertIs(api.header_field, forgejo_workflow.header_field)

    def test_shell_command_has_what_the_projects_hook_imports(self):
        from singlepane.api import shell_command
        for name in self.SHELL:
            self.assertTrue(hasattr(shell_command, name), name)

    def test_import_from_a_fresh_interpreter(self):
        code = "from singlepane.api import " + ", ".join(self.NAMES)
        done = subprocess.run([sys.executable, "-c", code], cwd=CLONE, capture_output=True, text=True,
                              env={"PYTHONPATH": str(CLONE), "PATH": os.environ["PATH"]})
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
