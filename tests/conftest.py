"""Tests read the config repository from `tests/fixtures/config_repo`, never from a checkout of the machine."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.settings import config  # noqa: E402

CONFIG_REPO = Path(__file__).resolve().parent / "fixtures" / "config_repo"
SHARED_REPO = CONFIG_REPO.parent / "config_repo_shared"   # the same, with a harness.toml of pools


@pytest.fixture(autouse=True)
def fixture_config_repo(monkeypatch):
    monkeypatch.setenv(config.ENV_CONFIG, str(CONFIG_REPO))
    monkeypatch.setattr(config, "_active", None)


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
