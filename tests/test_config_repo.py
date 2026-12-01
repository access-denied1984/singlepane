"""The config repository: named by `HARNESS_CONFIG` or the machine file's `config_repo`, validated before anything
loads, and never replaced by an empty configuration."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from conftest import CONFIG_REPO, SHARED_REPO
from singlepane.settings import config

ROOT = Path(__file__).resolve().parent.parent
POOL = '[pools.c]\nclient = "claude"\n'
ACME = POOL + '[projects.acme]\nrepo = "/r"\nkey = "ACME"\n'


class Resolution(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.dir, ignore_errors=True)
        self.machine = self.dir / "machine.toml"

    def machine_text(self, text):
        self.machine.write_text(text)
        return self.machine

    def test_the_environment_names_the_repository(self):
        self.assertEqual(config.resolve_repo(machine_path=self.dir / "none.toml", environ={config.ENV_CONFIG: str(CONFIG_REPO)}),
                         CONFIG_REPO)

    def test_the_machine_file_names_it_too_and_the_environment_wins(self):
        machine = self.machine_text(f'config_repo = "{SHARED_REPO}"\n' + POOL)
        self.assertEqual(config.resolve_repo(machine_path=machine, environ={}), SHARED_REPO)
        self.assertEqual(config.resolve_repo(machine_path=machine, environ={config.ENV_CONFIG: str(CONFIG_REPO)}), CONFIG_REPO)

    def test_a_repository_named_by_neither_stops_with_what_to_set(self):
        with self.assertRaisesRegex(config.ConfigError, "SINGLEPANE_CONFIG.*config_repo"):
            config.resolve_repo(machine_path=self.machine_text(POOL), environ={})
        with self.assertRaisesRegex(config.ConfigError, "no config repository"):
            config.resolve_repo(machine_path=self.dir / "absent.toml", environ={})

    def test_a_wrong_path_stops(self):
        with self.assertRaisesRegex(config.ConfigError, "is not a folder"):
            config.resolve_repo(machine_path=self.machine, environ={config.ENV_CONFIG: str(self.dir / "nowhere")})

    def test_a_folder_that_is_no_config_repository_stops(self):
        with self.assertRaisesRegex(config.ConfigError, "lacks harness.toml and projects/"):
            config.resolve_repo(machine_path=self.machine, environ={config.ENV_CONFIG: str(self.dir)})

    def test_a_repository_with_only_the_shared_file_or_only_the_projects_folder_stops(self):
        (self.dir / "harness.toml").write_text("")
        with self.assertRaisesRegex(config.ConfigError, "lacks projects/$"):
            config.resolve_repo(machine_path=self.machine, environ={config.ENV_CONFIG: str(self.dir)})
        (self.dir / "harness.toml").unlink()
        (self.dir / "projects").mkdir()
        with self.assertRaisesRegex(config.ConfigError, "lacks harness.toml$"):
            config.resolve_repo(machine_path=self.machine, environ={config.ENV_CONFIG: str(self.dir)})

    def test_a_machine_value_that_is_no_path_stops(self):
        with self.assertRaisesRegex(config.ConfigError, "folder path"):
            config.resolve_repo(machine_path=self.machine_text("config_repo = 3\n" + POOL), environ={})


class Load(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.dir, ignore_errors=True)
        self.machine = self.dir / "machine.toml"
        self.machine.write_text(ACME)

    def test_a_load_without_a_repository_fails_instead_of_dropping_the_shared_settings(self):
        os.environ.pop(config.ENV_CONFIG)
        with self.assertRaisesRegex(config.ConfigError, "no config repository"):
            config.load(self.machine)

    def test_a_load_with_a_wrong_repository_fails(self):
        os.environ[config.ENV_CONFIG] = str(self.dir / "nowhere")
        with self.assertRaisesRegex(config.ConfigError, "is not a folder"):
            config.load(self.machine)

    def test_the_configured_repository_supplies_the_preview_policy(self):
        project = config.load(self.machine).projects["acme"]
        self.assertEqual(project.delivery, "preview")

    def test_the_repository_named_in_the_machine_file_is_the_one_used(self):
        os.environ.pop(config.ENV_CONFIG)
        self.machine.write_text(f'config_repo = "{CONFIG_REPO}"\n' + ACME)
        self.assertEqual(config.load(self.machine).projects["acme"].delivery, "preview")
        self.assertEqual(config.config_repo(), CONFIG_REPO)

    def repository(self, projects=None):
        """A complete repository of this test's own; `projects` maps a project file name to its text."""
        root = self.dir / "repo"
        (root / "projects").mkdir(parents=True, exist_ok=True)
        (root / "harness.toml").write_text("")
        for name, text in (projects or {}).items():
            (root / "projects" / name).write_text(text)
        os.environ[config.ENV_CONFIG] = str(root)
        return root

    def test_a_project_without_a_shared_file_fails_instead_of_defaulting_to_a_push(self):
        root = self.repository()
        with self.assertRaisesRegex(config.ConfigError, r"project acme: .* has no projects/acme\.toml"):
            config.load(self.machine)
        self.repository({"other.toml": 'delivery = "preview"\n'})
        with self.assertRaisesRegex(config.ConfigError, r"projects/acme\.toml"):
            config.load(self.machine)
        self.assertEqual(root, config.resolve_repo())

    def test_a_shared_preview_survives_a_machine_project_that_names_no_delivery(self):
        self.repository({"acme.toml": 'delivery = "preview"\n'})
        self.assertEqual(config.load(self.machine).projects["acme"].delivery, "preview")

    def test_a_machine_project_that_sets_its_delivery_runs_without_a_shared_file(self):
        self.repository()
        self.machine.write_text(ACME + 'delivery = "pr"\n')
        self.assertEqual(config.load(self.machine).projects["acme"].delivery, "pr")

    def test_an_incomplete_repository_stops_the_load(self):
        root = self.repository()
        (root / "harness.toml").unlink()
        with self.assertRaisesRegex(config.ConfigError, "lacks harness.toml"):
            config.load(self.machine)

    def test_a_machine_file_cannot_turn_the_preview_into_a_push(self):
        self.machine.write_text(ACME + 'delivery = "push"\n')
        with self.assertRaisesRegex(config.ConfigError, "preview"):
            config.load(self.machine)


class CleanImport(unittest.TestCase):
    """The client scripts import and run with no environment set up; only the operations need the repository."""

    def setUp(self):
        """HOME is a folder of its own holding a valid machine file that names no config repository."""
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.home, ignore_errors=True)
        machine = self.home / ".config" / "agent-harness" / "machine.toml"
        machine.parent.mkdir(parents=True)
        machine.write_text(ACME)

    def run_clean(self, *args):
        env = {k: v for k, v in os.environ.items() if k not in (config.ENV_CONFIG, "PYTHONPATH")}
        return subprocess.run([sys.executable, *args], capture_output=True, text=True, env=dict(env, HOME=str(self.home)),
                              cwd=tempfile.gettempdir())

    def test_the_client_modules_import_without_the_variable(self):
        code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); import singlepane.client.build_agents_md, singlepane.client.connect_project"
        done = self.run_clean("-c", code)
        self.assertEqual((done.returncode, done.stderr), (0, ""))

    def test_the_operation_without_a_repository_says_what_to_set(self):
        runs = {"build_agents_md": lambda root: ["-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
                                                 f"from singlepane.client import build_agents_md; build_agents_md.main([{root!r}])"],
                "harness connect": lambda root: ["-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
                                                 f"from singlepane.cli import main; sys.exit(main(['connect', {root!r}]))"]}
        for script, args in runs.items():
            with self.subTest(script=script), tempfile.TemporaryDirectory() as root:
                (Path(root) / ".agents").mkdir()
                (Path(root) / ".agents" / "project.json").write_text('{"title": "t"}')
                done = self.run_clean(*args(root))
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("no config repository: set SINGLEPANE_CONFIG (or HARNESS_CONFIG) or `config_repo` in", done.stderr)
                self.assertIn(str(self.home / ".config" / "agent-harness" / "machine.toml"), done.stderr)
                self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
