"""Tests never read the playbook's real `projects/` folder: it would change what they load."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# The tests that read roles, rules or project files take them from the config repository: the checkout the
# machine already has, unless the environment names another one.
if not os.environ.get("HARNESS_CONFIG_REPO") and (Path.home() / "agent-playbook").is_dir():
    os.environ["HARNESS_CONFIG_REPO"] = str(Path.home() / "agent-playbook")
from agent_harness.settings import config  # noqa: E402


@pytest.fixture(autouse=True)
def no_playbook_projects(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "no-projects")
