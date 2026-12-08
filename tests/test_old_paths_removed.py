"""`doctor --old-paths` is gone: its options, its module, and nothing else of the public surface."""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from singlepane import cli

CLONE = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("option", ["--old-paths", "--root=x", "--exclude=x", "--worktrees"])
def test_doctor_has_no_old_paths_option(option, monkeypatch, capsys):
    # a command that still took the option must not search the machine from this test
    monkeypatch.setattr(cli, "run_old_paths", lambda args: 0, raising=False)
    with pytest.raises(SystemExit) as stop:
        cli.main(["--config", "/nowhere/machine.toml", "doctor", option])
    assert stop.value.code == 2
    assert f"unrecognized arguments: {option}" in capsys.readouterr().err


def test_no_module_old_paths():
    assert importlib.util.find_spec("singlepane.core.old_paths") is None
    assert not (CLONE / "defaults" / "old-paths.txt").exists()


def test_public_surface_tests_still_pass():
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_public_surface.py"],
                          cwd=CLONE, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
