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

    def test_the_example_loads(self):
        machine = config.load(EXAMPLE)
        self.assertIn("claude-work", machine.pools)
        self.assertTrue(machine.projects)

    def test_project_with_defaults_and_key_lookup(self):
        machine = config.load(self.write("""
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
        self.assertIs(config.project_for_epic(machine, "EC-12"), project)
        with self.assertRaises(config.ConfigError):
            config.project_for_epic(machine, "ACME-1")

    def test_project_needs_repo_and_key(self):
        with self.assertRaises(config.ConfigError):
            config.load(self.write('[pools.c]\nclient = "claude"\n[projects.x]\nrepo = "/r"\n'))


if __name__ == "__main__":
    unittest.main()
