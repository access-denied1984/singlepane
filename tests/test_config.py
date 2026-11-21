#!/usr/bin/env python3
"""Machine configuration: pools, tiers, limits, the owner channel and the projects."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import config  # noqa: E402

EXAMPLE = Path(__file__).resolve().parent.parent / "machine.example.toml"


class Config(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-config-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def write(self, text):
        path = self.dir / "machine.toml"
        path.write_text(text)
        return path

    def test_a_project_file_in_the_playbook_is_overridden_key_by_key_by_the_machine(self):
        projects = self.dir / "projects"
        projects.mkdir()
        (projects / "ec.toml").write_text('''tracker = "acmetrack"
target = "release-*"
review_free = ["bench/"]
verify = "pnpm test"
''')
        machine = config.load(shared=None, projects_dir=projects, path=self.write('''
[pools.c]
client = "claude"
[projects.ec]
repo = "~/work/ec"
key = "EC"
target = "main"
'''))
        project = machine.projects["ec"]
        self.assertEqual((project.tracker, project.target, project.verify), ("acmetrack", "main", "pnpm test"))
        self.assertEqual(project.review_free, ["bench/"])

    def test_the_owner_logins_come_from_the_machine_file_and_default_to_none(self):
        machine = config.load(shared=None, projects_dir=self.dir / "none", path=self.write('''
[pools.c]
client = "claude"
[projects.a]
repo = "/x"
key = "A"
owner_logins = ["kirill", "owner"]
[projects.b]
repo = "/y"
key = "B"
'''))
        self.assertEqual(list(machine.projects["a"].owner_logins), ["kirill", "owner"])
        self.assertEqual(machine.projects["b"].owner_logins, ())

    def test_a_pool_names_the_profile_that_runs_on_its_account(self):
        machine = config.load(shared=None, path=self.write('''
[pools.a]
client = "claude"
profile = "acct-a"
[pools.b]
client = "codex"
'''))
        self.assertEqual((machine.pools["a"].profile, machine.pools["b"].profile), ("acct-a", None))

    def test_a_project_file_for_a_project_this_machine_does_not_run_is_ignored(self):
        projects = self.dir / "projects"
        projects.mkdir()
        (projects / "other.toml").write_text('tracker = "acmetrack"\n')
        machine = config.load(shared=None, projects_dir=projects, path=self.write('''
[pools.c]
client = "claude"
'''))
        self.assertEqual(machine.projects, {})

    def test_an_unknown_key_names_the_layer_it_came_from(self):
        projects = self.dir / "projects"
        projects.mkdir()
        (projects / "ec.toml").write_text('colour = "red"\n')
        with self.assertRaises(config.ConfigError) as error:
            config.load(shared=None, projects_dir=projects, path=self.write('''
[pools.c]
client = "claude"
[projects.ec]
repo = "~/x"
key = "EC"
'''))
        self.assertIn("colour (projects/ec.toml)", str(error.exception))

    def test_the_example_loads(self):
        machine = config.load(EXAMPLE, shared=None)
        self.assertIn("claude-work", machine.pools)
        self.assertTrue(machine.projects)

    def test_project_with_defaults_and_key_lookup(self):
        machine = config.load(shared=None, path=self.write("""
[pools.c]
client = "claude"
[owner]
channel = "telegram:1"
[projects.study-app]
repo = "~/work/study-app"
key = "EC"
token_file = "~/.config/forgejo/harness-token"
"""))
        project = machine.projects["study-app"]
        self.assertEqual((project.key, project.target, project.detail, project.utc), ("EC", "master", "minimal", False))
        self.assertEqual(project.repo, str(Path.home() / "work/study-app"))
        self.assertEqual(machine.owner_channel, "telegram:1")

    def test_epics_left_in_a_project_file_are_refused_since_the_queue_lives_in_the_controls(self):
        with self.assertRaisesRegex(config.ConfigError, "epics"):
            config.load(shared=None, path=self.write(
                '[pools.c]\nclient = "claude"\n[projects.x]\nrepo = "/r"\nkey = "X"\nepics = ["Map replay"]\n'))

    def test_the_old_card_list_is_gone(self):
        with self.assertRaisesRegex(config.ConfigError, "auto_cards"):
            config.load(shared=None, path=self.write(
                '[pools.c]\nclient = "claude"\n[projects.x]\nrepo = "/r"\nkey = "X"\nauto_cards = [1]\n'))

    def test_project_needs_repo_and_key(self):
        with self.assertRaises(config.ConfigError):
            config.load(shared=None, path=self.write('[pools.c]\nclient = "claude"\n[projects.x]\nrepo = "/r"\n'))

    def test_acmetrack_project_retains_the_project_id_and_rejects_a_workspace_id(self):
        machine = config.load(shared=None, path=self.write('''
[pools.c]
client = "claude"
[projects.cc]
repo = "/r"
key = "sc"
tracker = "acmetrack"
token_file = "~/.config/acmetrack-tracker/api-key"
project_id = "p1"
'''))
        project = machine.projects["cc"]
        self.assertEqual((project.tracker, project.project_id), ("acmetrack", "p1"))
        with self.assertRaisesRegex(config.ConfigError, "workspace"):
            config.load(shared=None, path=self.write(
                '[pools.c]\nclient = "claude"\n[projects.cc]\nrepo = "/r"\nkey = "sc"\ntracker = "acmetrack"\n'
                'workspace = "w1"\nproject_id = "p1"\n'))
        self.assertEqual(project.token_file, str(Path.home() / ".config/acmetrack-tracker/api-key"))

    def test_project_overrides_default_to_the_harness_behaviour_and_validate(self):
        base = '[pools.c]\nclient = "claude"\n[projects.p]\nrepo = "/r"\nkey = "P"\n'
        project = config.load(shared=None, path=self.write(base)).projects["p"]
        self.assertEqual((project.delivery, project.comments, project.branch_type), ("push", True, "feat"))
        project = config.load(shared=None, path=self.write(base + 'delivery = "pr"\ncomments = false\n')).projects["p"]
        self.assertEqual((project.delivery, project.comments), ("pr", False))
        project = config.load(shared=None, path=self.write(base + 'comments = ["design", "decision"]\n')).projects["p"]
        self.assertEqual(project.comments, ["design", "decision"])
        with self.assertRaises(config.ConfigError):
            config.load(shared=None, path=self.write(base + 'delivery = "ship"\n'))

    def test_shared_settings_are_overlaid_by_the_machine_file(self):
        shared = self.dir / "shared.toml"
        shared.write_text('''
[pools.a]
client = "claude"
[pools.b]
client = "codex"
[tiers]
standard = ["a:sonnet"]
[limits]
five_hour_max = 85
weekly_max = 95
''')
        machine = config.load(shared=shared, path=self.write('''
[pools.b]
client = "codex"
binary = "/opt/codex"
[limits]
five_hour_max = 70
[owner]
channel = "telegram:1"
[projects.p]
repo = "/r"
key = "P"
'''))
        self.assertEqual(sorted(machine.pools), ["a", "b"])
        self.assertEqual(machine.pools["b"].binary, "/opt/codex")
        self.assertEqual(machine.tiers, {"standard": ["a:sonnet"]})
        self.assertEqual((machine.limits.five_hour_max, machine.limits.weekly_max), (70, 95))
        self.assertEqual(sorted(machine.projects), ["p"])

    def test_a_machine_can_switch_one_key_of_a_shared_pool(self):
        shared = self.dir / "shared.toml"
        shared.write_text('[pools.codex]\nclient = "codex"\nprofile = "codex"\n[pools.a]\nclient = "claude"\nprofile = "a"\n')
        machine = config.load(shared=shared, path=self.write('[pools.codex]\nprofile = ""\n'))
        self.assertEqual((machine.pools["codex"].client, machine.pools["codex"].profile), ("codex", ""))
        self.assertEqual(machine.pools["a"].profile, "a")

    def test_the_shared_file_of_the_playbook_loads_alone(self):
        machine = config.load(config.SHARED_PATH.parent / "machine.example.toml", shared=config.SHARED_PATH)
        self.assertIn("claude-work", machine.pools)
        self.assertTrue(config.SHARED_PATH.exists())


if __name__ == "__main__":
    unittest.main()
