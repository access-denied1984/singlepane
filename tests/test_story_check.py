"""`stories/check.sh`: the one entry the story tests run through, in CI and on the machine."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "stories" / "check.sh"
SUITE = json.loads((ROOT / "tools" / "test-affected.json").read_text())["suites"]["stories"]
# each fake tool records its call and the story filter it was given
FAKE = '#!/bin/sh\necho "${0##*/} $* [$STORY_FILES]" >> "$CALLS"\n'


class StoryCheckTest(unittest.TestCase):
    def run_with(self, cmd, tools=(), env=None):
        """Run `cmd` from the root with only a shell and the fake `tools` on PATH."""
        with tempfile.TemporaryDirectory() as bin_dir:
            for tool in ("bash", "sh", "env", "dirname"):
                os.symlink(shutil.which(tool), Path(bin_dir) / tool)
            for tool in tools:
                path = Path(bin_dir) / tool
                path.write_text(FAKE)
                path.chmod(0o755)
            calls = Path(bin_dir) / "calls"
            calls.touch()
            result = subprocess.run(
                cmd, cwd=ROOT, env={"PATH": bin_dir, "CALLS": str(calls), **(env or {})},
                capture_output=True, text=True)
            return result, calls.read_text().splitlines()

    def test_no_node_names_node(self):
        for cmd in ([shutil.which("bash"), str(SCRIPT)], SUITE["cmd"], SUITE["partial"]["cmd"]):
            with self.subTest(cmd=cmd):
                result, _ = self.run_with(cmd)
                self.assertEqual(1, result.returncode)
                self.assertIn("Node 24 is needed for the story tests: node not found", result.stdout + result.stderr)

    def test_machine_check_installs_no_system_packages(self):
        result, calls = self.run_with(SUITE["cmd"], ("node", "npm", "npx"))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(
            ["npm ci []", "npx playwright install chromium []", "npm run test-storybook []"], calls)

    def test_ci_installs_the_browser_with_its_system_packages(self):
        result, calls = self.run_with([str(SCRIPT)], ("node", "npm", "npx"), {"GITHUB_ACTIONS": "true"})
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("npx playwright install --with-deps chromium []", calls)

    def test_partial_machine_check_passes_the_story_files(self):
        cmd = []
        for part in SUITE["partial"]["cmd"]:
            cmd += ["a.stories.js", "b.stories.js"] if part == "{files}" else [part]
        result, calls = self.run_with(cmd, ("node", "npm", "npx"))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("npm run test-storybook [a.stories.js b.stories.js]", calls)
