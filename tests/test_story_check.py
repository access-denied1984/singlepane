"""`stories/check.sh`: the one entry the story tests run through, in CI and on the machine."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "stories" / "check.sh"


class StoryCheckTest(unittest.TestCase):
    def test_no_node_names_node(self):
        with tempfile.TemporaryDirectory() as bin_dir:
            for tool in ("bash", "env"):   # the script needs a shell, not node
                os.symlink(shutil.which(tool), Path(bin_dir) / tool)
            result = subprocess.run(
                [shutil.which("bash"), str(SCRIPT)], env={"PATH": bin_dir}, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertIn("Node 24 is needed for the story tests: node not found", result.stdout + result.stderr)
