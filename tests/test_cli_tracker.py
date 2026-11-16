#!/usr/bin/env python3
"""CLI tracker selection and secret-file handling."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import cli, tracker  # noqa: E402


class TrackerSelection(unittest.TestCase):
    def test_shortcut_uses_secure_token_file_and_project_team_workflow(self):
        with tempfile.TemporaryDirectory(prefix="harness-shortcut-") as directory:
            token_file = Path(directory) / "api-token"
            token_file.write_text("test-token-not-printed\n")
            project = SimpleNamespace(name="cc", tracker="shortcut", token_file=str(token_file), team="Acme Team",
                                      workflow="Standard", repo="/repo")
            completed = subprocess.CompletedProcess(args=[], returncode=0,
                                                    stdout="git@github.com:example-org/acme-cc.git\n")
            with patch("agent_harness.cli.subprocess.run", return_value=completed):
                client = cli.tracker_for(project)
        self.assertIsInstance(client, tracker.Shortcut)
        self.assertEqual((client.team_name, client.workflow_name), ("Acme Team", "Standard"))
        self.assertEqual(client.token, "test-token-not-printed")


if __name__ == "__main__":
    unittest.main()
