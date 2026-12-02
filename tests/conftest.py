"""Tests read the config repository from `tests/fixtures/config_repo`, never from a checkout of the machine."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.settings import config  # noqa: E402

CONFIG_REPO = Path(__file__).resolve().parent / "fixtures" / "config_repo"
FAKES = Path(__file__).resolve().parent / "fakes"
SHARED_REPO = CONFIG_REPO.parent / "config_repo_shared"   # the same, with a harness.toml of pools


@pytest.fixture(autouse=True)
def fixture_config_repo(monkeypatch):
    monkeypatch.setenv(config.ENV_CONFIG, str(CONFIG_REPO))
    monkeypatch.setattr(config, "_active", None)


@pytest.fixture(autouse=True)
def fake_hermes_first_on_path(monkeypatch, request):
    """No test starts the real `hermes`: the stand-in of tests/fakes comes first on PATH, in this process and in every
    child it starts. A test that needs board answers sets FAKE_HERMES_BOARD (see tests/fakes/hermes). The live checks
    (HARNESS_LIVE=1, tests/live) and a module marked `real_hermes` (the stop-all board tests, until the card-state work
    replaces them) talk to the real command on purpose."""
    if os.environ.get("HARNESS_LIVE") == "1" or request.node.get_closest_marker("real_hermes"):
        return
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("FAKE_HERMES_BOARD", raising=False)


@pytest.fixture(autouse=True)
def no_item_recollection(monkeypatch):
    """A gate re-reads the board and GitHub (`kanban_run.recollect`); tests of delivery do not, a test of a gate
    patches it with what arrives."""
    from singlepane.core import kanban_run
    monkeypatch.setattr(kanban_run, "recollect", lambda *args, **kwargs: None)


@pytest.fixture
def acme_tracker():
    """The neutral fake tracker `acme` (tests/fakes/acme_tracker.py), registered for one test."""
    from fakes import acme_tracker as fake
    undo = fake.register()
    yield fake
    undo()
