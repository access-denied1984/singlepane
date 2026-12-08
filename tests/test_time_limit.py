"""Every test has a time limit: a hanging one fails with the stacks, also in an xdist worker."""
import os
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOOPING = "def test_spins_for_ever():\n    while True:\n        pass\n"


def run_pytest(folder, source, *args, env=None):
    """A pytest run of its own over `source`, with the options of this repository."""
    (folder / "test_fixture.py").write_text(source)
    clean = {name: value for name, value in os.environ.items() if not name.startswith(("PYTEST_", "COV_"))}
    clean["PYTHONPATH"] = str(ROOT / "tests")
    run = subprocess.run([sys.executable, "-m", "pytest", "-c", str(ROOT / "pyproject.toml"), f"--rootdir={folder}",
                          "-p", "no:cacheprovider", "-p", "timeout", *args, str(folder / "test_fixture.py")],
                         cwd=folder, env={**clean, **(env or {})}, capture_output=True, text=True, timeout=60)
    return run.returncode, run.stdout + run.stderr


def test_timeout_is_set_in_pytest_options():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text())
    options = meta["tool"]["pytest"]["ini_options"]
    assert (options["timeout"], options["timeout_method"]) == (120, "thread")
    assert "pytest-timeout" in meta["project"]["optional-dependencies"]["test"]


def test_a_looping_test_times_out(tmp_path):
    code, output = run_pytest(tmp_path, LOOPING, "-n", "0", "--timeout=2")
    assert code != 0
    assert "Timeout" in output and "test_spins_for_ever" in output
    assert "Stack of MainThread" in output and "while True" in output


def test_a_timed_out_test_fails_alone_under_xdist(tmp_path):
    source = LOOPING + "".join(f"\ndef test_other_{number}():\n    pass\n" for number in range(6))
    code, output = run_pytest(tmp_path, source, "-p", "timeout_stacks", "-n", "2", "--timeout=2")
    assert code == 1
    assert "crashed while running 'test_fixture.py::test_spins_for_ever'" in output
    assert "1 failed, 6 passed" in output
    assert "Stack of MainThread" in output and "while True" in output


def test_slow_marked_test_keeps_its_own_limit(tmp_path):
    source = ("import time\nimport pytest\n\n@pytest.mark.timeout(30)\ndef test_slow():\n    time.sleep(2)\n")
    code, output = run_pytest(tmp_path, source, "-n", "0", "--timeout=1")
    assert code == 0, output


def test_a_machine_can_override_the_limit(tmp_path):
    code, output = run_pytest(tmp_path, LOOPING, "-n", "0", env={"PYTEST_TIMEOUT": "2"})
    assert code != 0 and "timeout: 2.0s" in output
