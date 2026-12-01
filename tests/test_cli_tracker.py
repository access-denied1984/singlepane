#!/usr/bin/env python3
"""CLI tracker selection."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fakes.acme_tracker import Acme  # noqa: E402
from singlepane import cli  # noqa: E402
from singlepane.settings import config  # noqa: E402


@pytest.mark.usefixtures("acme_tracker")
class TrackerSelection(unittest.TestCase):
    def test_the_project_tracker_name_picks_the_registered_client(self):
        project = SimpleNamespace(name="cc", tracker="acme", token_file=None, project_id="p1", api=None, repo="/repo")
        client = cli.tracker_for(project)
        self.assertIsInstance(client, Acme)
        self.assertIs(client.project, project)

    def test_an_unregistered_tracker_is_a_config_error_naming_it(self):
        project = SimpleNamespace(name="cc", tracker="nowhere", token_file=None, project_id=None, api=None, repo="/repo")
        with self.assertRaisesRegex(config.ConfigError, "nowhere"):
            cli.tracker_for(project)


if __name__ == "__main__":
    unittest.main()
