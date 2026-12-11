"""Shared fixtures of the suite."""
import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FAKES = Path(__file__).resolve().parent / "fakes"

if importlib.util.find_spec("pytest_timeout"):     # an environment installed before the `test` extra had it still runs
    import timeout_stacks  # noqa: E402, F401


@pytest.fixture(autouse=True)
def fake_hermes_first_on_path(monkeypatch):
    """No test starts the real `hermes`: the stand-in of tests/fakes comes first on PATH, in this process and in every
    child it starts. A test that needs board answers sets FAKE_HERMES_BOARD (see tests/fakes/hermes). Only the
    live run (HARNESS_LIVE=1: tests/live) talks to the real command."""
    if os.environ.get("HARNESS_LIVE") == "1":
        return
    monkeypatch.setenv("PATH", f"{FAKES}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("FAKE_HERMES_BOARD", raising=False)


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
