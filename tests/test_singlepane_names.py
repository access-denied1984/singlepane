"""The product is `singlepane`; the old names (`agent_harness`, the `harness` command, `~/.config/agent-harness`,
the old plugins) are gone."""
import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CLONE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CLONE))
from singlepane import cli  # noqa: E402
from singlepane.core import pathinstall  # noqa: E402
from singlepane.settings import config, names  # noqa: E402

CONFIG_REPO = CLONE / "tests" / "fixtures" / "config_repo"
OFFLINE_MARKS = ("Could not find a version that satisfies the requirement setuptools", "No matching distribution found for setuptools",
                 "Temporary failure in name resolution", "Network is unreachable")   # the only external prerequisite
CONFIG_VARIABLES = (config.ENV_CONFIG, config.ENV_CONFIG_OLD, "PYTHONPATH", names.ENV_PROG)


def python(*args, env=None, cwd=None, stdin=None):
    base = {k: v for k, v in os.environ.items() if k not in CONFIG_VARIABLES}
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, cwd=cwd, input=stdin,
                          env={**base, "PYTHONPATH": str(CLONE), **(env or {})}, timeout=120)


class OldNamesAreGone(unittest.TestCase):
    def test_the_old_package_does_not_import(self):
        for code in ("import agent_harness", "import agent_harness.api", "import agent_harness.core.pathinstall"):
            with self.subTest(code=code):
                done = python("-c", code)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("ModuleNotFoundError", done.stderr)

    def test_the_old_module_does_not_run(self):
        done = python("-P", "-m", "agent_harness", "--help")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("No module named agent_harness", done.stderr)

    def test_the_old_folders_are_not_in_the_tree(self):
        for folder in ("agent_harness", "plugins/agent-harness", "plugins/agent-limits"):
            self.assertFalse((CLONE / folder).exists(), folder)
        self.assertEqual(sorted(p.name for p in (CLONE / "plugins").iterdir() if p.is_dir()), ["singlepane"])

    def test_the_project_file_names_one_package_and_one_command(self):
        import tomllib
        meta = tomllib.loads((CLONE / "pyproject.toml").read_text())
        self.assertEqual(meta["project"]["scripts"], {"singlepane": "singlepane.cli:main"})
        self.assertEqual(meta["tool"]["setuptools"]["packages"]["find"]["include"], ["singlepane*"])

    def test_the_gateway_hook_looks_for_the_new_command(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("outbox_handler", CLONE / "gateway_hooks" / "harness-outbox" / "handler.py")
        handler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(handler)
        with mock.patch.object(handler.shutil, "which", side_effect=lambda name: f"/bin/{name}" if name == "singlepane" else None) as which:
            self.assertEqual(handler.command(), ["/bin/singlepane"])
        with mock.patch.object(handler.shutil, "which", return_value=None) as which:
            self.assertEqual(handler.command(), [sys.executable, "-m", "singlepane"])
        self.assertEqual([c.args for c in which.call_args_list], [("singlepane",)])


class InvokedName(unittest.TestCase):
    def test_the_console_script_name_is_the_name(self):
        self.assertEqual(names.invoked("/x/bin/singlepane", {}), "singlepane")

    def test_the_old_command_name_is_not_a_name(self):
        self.assertEqual(names.COMMANDS, ("singlepane",))
        self.assertEqual(names.invoked("/x/bin/harness", {}), "singlepane")
        self.assertEqual(names.invoked("/x/singlepane/__main__.py", {"SINGLEPANE_PROG": "harness"}), "singlepane")

    def test_anything_else_is_singlepane(self):
        self.assertEqual(names.invoked("-c", {}), "singlepane")
        self.assertEqual(names.invoked("/x/__main__.py", {"SINGLEPANE_PROG": "other"}), "singlepane")


class MachineDirectory(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="singlepane-home-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.new = self.home / ".config" / "singlepane"
        self.old = self.home / ".config" / "agent-harness"

    def siblings(self, machine):
        return cli.mode_path(machine), cli.controls_path(machine)

    def test_the_machine_directory_is_singlepane(self):
        chosen = config.default_path(self.home)
        self.assertEqual(chosen, self.new / "machine.toml")
        self.assertEqual(self.siblings(chosen), (self.new / "mode.json", self.new / "controls.json"))

    def test_the_old_directory_is_ignored_even_when_it_holds_the_machine_file(self):
        self.old.mkdir(parents=True)
        (self.old / "machine.toml").write_text("")
        self.assertEqual(config.default_path(self.home), self.new / "machine.toml")
        self.assertEqual(config.machine_dir(self.home), self.new)
        self.assertFalse(hasattr(config, "OLD_MACHINE_DIR"))

    def test_the_command_default_is_the_new_directory(self):
        self.new.mkdir(parents=True)
        (self.new / "machine.toml").write_text("")
        done = python("-m", "singlepane", "status", env={"HOME": str(self.home)}, cwd=self.home)
        self.assertIn(str(self.new / "machine.toml"), done.stdout + done.stderr)

    def test_config_beats_both(self):
        self.new.mkdir(parents=True)
        (self.new / "machine.toml").write_text("")
        explicit = self.home / "elsewhere" / "machine.toml"
        done = python("-m", "singlepane", "--config", str(explicit), "status", env={"HOME": str(self.home)}, cwd=self.home)
        self.assertIn(str(explicit), done.stdout + done.stderr)
        self.assertEqual(self.siblings(explicit), (explicit.parent / "mode.json", explicit.parent / "controls.json"))


class ConfigRepositoryVariable(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="singlepane-env-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.other = self.tmp / "other"
        shutil.copytree(CONFIG_REPO, self.other)
        self.machine = self.tmp / "machine.toml"
        self.machine.write_text(f'config_repo = "{self.tmp / "nowhere"}"\n')

    def resolve(self, **environ):
        return config.resolve_repo(machine_path=self.machine, environ=environ)

    def test_singlepane_config_is_read_first(self):
        self.assertEqual(self.resolve(SINGLEPANE_CONFIG=str(self.other), HARNESS_CONFIG=str(self.tmp / "no")), self.other)

    def test_harness_config_is_read_second(self):
        self.assertEqual(self.resolve(HARNESS_CONFIG=str(self.other)), self.other)

    def test_config_repo_is_read_last(self):
        self.machine.write_text(f'config_repo = "{self.other}"\n')
        self.assertEqual(self.resolve(), self.other)

    def test_named_beats_both_variables(self):
        self.assertEqual(config.resolve_repo(str(self.other), machine_path=self.machine,
                                             environ={"SINGLEPANE_CONFIG": str(self.tmp)}), self.other)


class ApiEntryPoints(unittest.TestCase):
    def test_load_config_and_build_tracker_are_public_and_documented(self):
        from singlepane import api
        self.assertIn("load_config", api.__all__)
        self.assertIn("build_tracker", api.__all__)
        self.assertIn("load_config(path=None)", api.__doc__)
        self.assertIn("build_tracker(project)", api.__doc__)

    def test_they_call_the_internal_entry_points(self):
        from singlepane import api
        from types import SimpleNamespace
        machine = SimpleNamespace(tracker_plugins=("/plugins/one",))
        with mock.patch("singlepane.settings.config.load", return_value=machine) as load, \
                mock.patch("singlepane.ports.tracker.load_plugins") as plugins:
            self.assertIs(api.load_config("/x/machine.toml"), machine)
            api.load_config()
        self.assertEqual([c.args for c in plugins.call_args_list], [(("/plugins/one",),)] * 2)
        self.assertEqual([c.args for c in load.call_args_list], [("/x/machine.toml",), (None,)])
        with mock.patch("singlepane.ports.tracker.build", return_value="client") as build:
            self.assertEqual(api.build_tracker("project"), "client")
        build.assert_called_once_with("project")


class ConnectNames(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="singlepane-connect-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "p"
        (self.root / ".agents").mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".agents" / "project.json").write_text(json.dumps({"title": "t", "hooks": "local", "playbook_skills": []}))
        (self.root / ".agents" / "project-rules.md").write_text("## Project\n")
        (self.root / ".agents" / "playbook").symlink_to(CONFIG_REPO)

    def connect(self, command):
        done = python("-m", "singlepane", "connect", str(self.root),
                      env={"HOME": str(self.base), "SINGLEPANE_PROG": command, "SINGLEPANE_CONFIG": str(CONFIG_REPO)})
        self.assertEqual(done.returncode, 0, done.stderr)

    def commands(self):
        settings = json.loads((self.root / ".claude" / "settings.local.json").read_text())
        return [h["command"] for groups in settings["hooks"].values() for g in groups for h in g["hooks"]]

    def test_connect_writes_the_singlepane_name(self):
        self.connect("singlepane")
        self.assertTrue(all(c.startswith("singlepane hook ") for c in self.commands()), self.commands())

    def test_a_wrapper_naming_the_old_command_still_writes_singlepane(self):
        self.connect("harness")
        self.assertTrue(all(c.startswith("singlepane hook ") for c in self.commands()), self.commands())

    def test_hook_lines_of_the_old_command_are_replaced(self):
        self.connect("singlepane")
        path = self.root / ".claude" / "settings.local.json"
        before = sorted(self.commands())
        path.write_text(path.read_text().replace("singlepane hook ", "harness hook "))
        self.assertTrue(all(c.startswith("harness hook ") for c in self.commands()))
        self.connect("singlepane")
        self.assertEqual(sorted(self.commands()), before)

    def test_a_foreign_hook_stays(self):
        path = self.root / ".claude" / "settings.local.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine.sh"}]}]}}))
        self.connect("singlepane")
        self.connect("singlepane")
        self.assertIn("mine.sh", self.commands())


class InstallBranches(unittest.TestCase):
    """`install` on fakes, as the other install tests do."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="singlepane-install-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.bin = self.home / "bin"
        self.site = self.home / "site"
        self.other_site = self.home / "purelib"

    def args(self):
        return argparse.Namespace(no_plugins=True, plugins_dir=None, from_worktree=True)

    def run_install(self, command, have_pip, old_installed=False, returncode=0):
        runs = mock.Mock(return_value=mock.Mock(returncode=returncode, stderr="no"))
        buffer = io.StringIO()
        with mock.patch("singlepane.cli.pathinstall.have_pip", return_value=have_pip), \
                mock.patch("singlepane.cli.pathinstall.old_distribution_installed", return_value=old_installed), \
                mock.patch("singlepane.cli.pathinstall.installed_from", return_value=False), \
                mock.patch("singlepane.cli.pathinstall.site_dirs", return_value=(self.site, self.other_site)), \
                mock.patch("singlepane.cli.pathinstall.user_bin", return_value=self.bin), \
                mock.patch("singlepane.cli.command_names.invoked", return_value=command), \
                mock.patch("singlepane.cli.subprocess.run", runs), contextlib.redirect_stdout(buffer):
            code = cli.run_install(self.args())
        return code, buffer.getvalue(), runs

    def test_pip_installs_the_new_distribution_after_removing_the_old_one(self):
        code, _, runs = self.run_install("singlepane", True, old_installed=True)
        self.assertEqual(code, 0)
        commands = [c.args[0] for c in runs.call_args_list]
        self.assertEqual(commands[0][1:], ["-m", "pip", "uninstall", "-y", "agent-harness"])
        self.assertEqual(commands[1][1:], ["-m", "pip", "install", "--user", "-e", str(CLONE)])
        self.assertEqual(len(commands), 2)

    def test_pip_without_the_old_distribution_only_installs(self):
        code, _, runs = self.run_install("singlepane", True, old_installed=False)
        self.assertEqual(code, 0)
        self.assertEqual([c.args[0][3] for c in runs.call_args_list], ["install"])

    def test_a_failed_uninstall_stops_before_the_install(self):
        code, _, runs = self.run_install("singlepane", True, old_installed=True, returncode=1)
        self.assertEqual(code, 1)
        self.assertEqual(runs.call_count, 1)

    def test_without_pip_the_wrapper_is_singlepane_and_the_old_pth_goes(self):
        for folder in (self.site, self.other_site):
            folder.mkdir(parents=True)
            (folder / pathinstall.OLD_PTH_NAME).write_text("old\n")
        code, _, runs = self.run_install("singlepane", False)
        self.assertEqual(code, 0)
        runs.assert_not_called()
        wrapper = (self.bin / "singlepane").read_text()
        self.assertIn("SINGLEPANE_PROG=singlepane", wrapper)
        self.assertIn("-P -m singlepane", wrapper)
        self.assertFalse((self.bin / "harness").exists())
        self.assertEqual((self.site / "singlepane.pth").read_text().strip(), str(CLONE))
        self.assertFalse((self.site / pathinstall.OLD_PTH_NAME).exists())
        self.assertFalse((self.other_site / pathinstall.OLD_PTH_NAME).exists())

    def test_a_second_run_without_pip_changes_nothing(self):
        self.run_install("singlepane", False)
        files = (self.bin / "singlepane", self.site / "singlepane.pth")
        stamps = {p: p.stat().st_mtime_ns for p in files}
        _, out, _ = self.run_install("singlepane", False)
        self.assertIn("unchanged", out)
        self.assertEqual(stamps, {p: p.stat().st_mtime_ns for p in files})

    def test_a_second_run_with_pip_changes_nothing(self):
        """Fake pip state: the first run removes the old distribution and installs the clone; the second finds the
        clone installed and runs no pip command at all."""
        state = {"old": True, "clone": False}

        def fake_run(command, **_):
            if command[3] == "uninstall":
                state["old"] = False
            if command[3] == "install":
                state["clone"] = True
            return mock.Mock(returncode=0, stderr="")

        def run_once():
            runs = mock.Mock(side_effect=fake_run)
            with mock.patch("singlepane.cli.pathinstall.have_pip", return_value=True), \
                    mock.patch("singlepane.cli.pathinstall.old_distribution_installed", side_effect=lambda: state["old"]), \
                    mock.patch("singlepane.cli.pathinstall.installed_from", side_effect=lambda clone: state["clone"]), \
                    mock.patch("singlepane.cli.pathinstall.console_scripts_present", side_effect=lambda d: state["clone"]), \
                    mock.patch("singlepane.cli.command_names.invoked", return_value="singlepane"), \
                    mock.patch("singlepane.cli.subprocess.run", runs), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.run_install(self.args()), 0)
            return [c.args[0][3] for c in runs.call_args_list], out.getvalue()

        first, _ = run_once()
        second, said = run_once()
        self.assertEqual(first, ["uninstall", "install"])
        self.assertEqual(second, [])
        self.assertIn("unchanged", said)

    def test_the_only_console_script_is_singlepane(self):
        scripts = self.home / "user-scripts"
        scripts.mkdir()
        self.assertFalse(pathinstall.console_scripts_present(scripts))
        (scripts / "singlepane").write_text("#!/bin/sh\n")
        self.assertEqual(pathinstall.CONSOLE_SCRIPTS, ("singlepane",))
        self.assertTrue(pathinstall.console_scripts_present(scripts))

    def test_a_clone_installed_by_pip_is_recognised_by_its_metadata(self):
        site_dir = self.home / "pip-site"
        info = site_dir / "singlepane-0.1.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text("Metadata-Version: 2.1\\nName: singlepane\\nVersion: 0.1\\n")
        (info / "direct_url.json").write_text(json.dumps({"url": CLONE.as_uri(), "dir_info": {"editable": True}}))
        self.assertTrue(pathinstall.installed_from(CLONE, path=[str(site_dir)]))
        self.assertFalse(pathinstall.installed_from(self.home / "another-clone", path=[str(site_dir)]))
        self.assertFalse(pathinstall.installed_from(CLONE, path=[str(self.home / "empty")]))
        (info / "direct_url.json").write_text(json.dumps({"url": CLONE.as_uri(), "dir_info": {}}))
        self.assertFalse(pathinstall.installed_from(CLONE, path=[str(site_dir)]))   # a plain copy is not the clone


class BuiltWheel(unittest.TestCase):
    """The wheel of this tree, installed offline into a fresh venv, answers to the new name only."""

    def test_the_wheel_provides_one_command_and_no_old_module(self):
        tmp = Path(tempfile.mkdtemp(prefix="singlepane-wheel-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = {k: v for k, v in os.environ.items() if k not in CONFIG_VARIABLES}
        env["HOME"] = str(tmp / "home")
        run = lambda *args: subprocess.run(args, capture_output=True, text=True, env=env, cwd=tmp, timeout=300)
        built = run(sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", str(tmp / "dist"), str(CLONE))
        if built.returncode and any(mark in built.stderr for mark in OFFLINE_MARKS):
            self.skipTest(f"the build backend cannot be fetched here: {built.stderr.strip()[-200:]}")
        self.assertEqual(built.returncode, 0, f"the project's wheel did not build:\n{built.stderr[-1500:]}")
        wheel = next((tmp / "dist").glob("singlepane-*.whl"), None)
        self.assertIsNotNone(wheel, "no singlepane wheel was produced")
        venv = tmp / "venv"
        self.assertEqual(run(sys.executable, "-m", "venv", str(venv)).returncode, 0)
        python_ = str(venv / "bin" / "python")
        done = run(python_, "-m", "pip", "install", "-q", "--no-index", "--no-deps", str(wheel))
        self.assertEqual(done.returncode, 0, done.stderr)
        help_ = run(str(venv / "bin" / "singlepane"), "--help")
        self.assertEqual(help_.returncode, 0, help_.stderr)
        self.assertIn("usage: singlepane", help_.stdout)
        self.assertFalse((venv / "bin" / "harness").exists())
        old = run(python_, "-I", "-c", "import agent_harness")
        self.assertNotEqual(old.returncode, 0)
        self.assertIn("ModuleNotFoundError", old.stderr)
        modules = run(python_, "-I", "-c", "import singlepane.core.pathinstall, singlepane.client as c, pathlib; "
                      "assert (pathlib.Path(c.__file__).parent / 'output_gate.json').is_file()")
        self.assertEqual(modules.returncode, 0, modules.stderr)
