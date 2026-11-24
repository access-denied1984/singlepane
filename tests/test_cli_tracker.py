#!/usr/bin/env python3
"""CLI tracker selection and secret-file handling."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.adapters.acmetrack import client as acmetrack_client
from agent_harness import cli  # noqa: E402
from agent_harness.ports import tracker  # noqa: E402


class TrackerSelection(unittest.TestCase):
    def test_acmetrack_uses_the_key_file_and_the_project_id(self):
        with tempfile.TemporaryDirectory(prefix="harness-acmetrack-") as directory:
            key_file = Path(directory) / "api-key"
            key_file.write_text("test-key-not-printed\n")
            project = SimpleNamespace(name="cc", tracker="acmetrack", token_file=str(key_file), project_id="p1",
                                      api=None, repo="/repo")
            client = cli.tracker_for(project)
        self.assertIsInstance(client, acmetrack_client.Acmetrack)
        self.assertEqual(client.project_id, "p1")
        self.assertEqual(client.key, "test-key-not-printed")


if __name__ == "__main__":
    unittest.main()
