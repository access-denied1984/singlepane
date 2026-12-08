"""Tests read the config repository from `tests/fixtures/config_repo`, never from a checkout of the machine."""
import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.settings import config  # noqa: E402

CONFIG_REPO = Path(__file__).resolve().parent / "fixtures" / "config_repo"
FAKES = Path(__file__).resolve().parent / "fakes"
SHARED_REPO = CONFIG_REPO.parent / "config_repo_shared"   # the same, with a harness.toml of pools

if importlib.util.find_spec("pytest_timeout"):     # an environment installed before the `test` extra had it still runs
    import timeout_stacks  # noqa: E402, F401


@pytest.fixture(autouse=True)
def fixture_config_repo(monkeypatch):
    monkeypatch.setenv(config.ENV_CONFIG, str(CONFIG_REPO))
    monkeypatch.setattr(config, "_active", None)


@pytest.fixture(autouse=True)
def fake_hermes_first_on_path(monkeypatch):
    """No test starts the real `hermes`: the stand-in of tests/fakes comes first on PATH, in this process and in every
    child it starts. A test that needs board answers sets FAKE_HERMES_BOARD (see tests/fakes/hermes). Only the
    live run (HARNESS_LIVE=1: tests/live) talks to the real command."""
    if os.environ.get("HARNESS_LIVE") == "1":
        return
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("FAKE_HERMES_BOARD", raising=False)


@pytest.fixture(autouse=True)
def no_machine_handover(monkeypatch):
    """No test reads the engine.toml of the machine it runs on (the repositories handed over to the engine): none is handed over.
    tests/test_handover.py reads a temporary one."""
    from singlepane.core import handover
    monkeypatch.setattr(handover, "tables", lambda machine_file=None: {})
    monkeypatch.setattr(handover, "current", None)      # a command run by a test names its config; it must not outlive the test


@pytest.fixture(autouse=True)
def no_machine_cron_jobs(monkeypatch, tmp_path):
    """No test reads the jobs file of the machine's Hermes (the state of the cron job `pr-review-colleagues`)."""
    from singlepane import cli
    monkeypatch.setattr(cli, "CRON_JOBS_FILE", tmp_path / "no-cron-jobs.json")


@pytest.fixture(autouse=True)
def own_activity_lock(monkeypatch, tmp_path):
    """No test takes or waits for the machine's activity lock (the shared lock every tick and `events run` holds, which a
    switch of the installed version needs exclusively); a lock a test took is let go when it ends."""
    from singlepane.core import versions
    monkeypatch.setattr(versions, "activity_lock_path", lambda: tmp_path / "activity.lock")
    yield
    versions.leave_activity()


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


def node_binary() -> str:
    """The `node` that runs the plugin's JavaScript tests: on PATH, else the newest nvm install (the project check
    runs with a PATH that does not include nvm). Missing node is a failure, not a skip."""
    found = shutil.which("node")
    if found:
        return found
    installs = sorted(Path.home().glob(".nvm/versions/node/*/bin/node"),
                      key=lambda p: [int(x) for x in p.parent.parent.name[1:].split(".")])
    if not installs:
        raise FileNotFoundError("node: not on PATH and no nvm install under ~/.nvm/versions/node")
    return str(installs[-1])
