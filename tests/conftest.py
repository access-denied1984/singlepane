"""Tests never read the playbook's real `projects/` folder: it would change what they load."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import config  # noqa: E402


@pytest.fixture(autouse=True)
def no_playbook_projects(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "no-projects")
