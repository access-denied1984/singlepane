"""The launcher and the systemd unit run an interpreter that is not inside a virtual environment, so removing the
environment that ran the install does not break them (SP-384)."""
import os
import stat
from pathlib import Path

from singlepane.core import doctor, pathinstall
from singlepane.engine import daemon, settings


def fake_python(directory, venv=False):
    directory.mkdir(parents=True)
    exe = directory / "python3"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    if venv:
        (directory.parent / "pyvenv.cfg").write_text("home = /usr/bin\n")
    return exe


def test_the_default_skips_the_virtual_environments_on_path(tmp_path):
    venv = fake_python(tmp_path / "tool" / "venv" / "bin", venv=True)
    stable = fake_python(tmp_path / "usr" / "bin")
    path = f"{venv.parent}{os.pathsep}{stable.parent}"
    assert pathinstall.stable_python("python3", path) == str(stable)


def test_an_interpreter_given_in_settings_is_used_as_given(tmp_path):
    venv = fake_python(tmp_path / "tool" / "venv" / "bin", venv=True)
    assert pathinstall.stable_python(str(venv), "/nonexistent") == str(venv)


def test_the_unit_runs_the_stable_interpreter_and_sets_pythonpath(tmp_path):
    venv = fake_python(tmp_path / "tool" / "venv" / "bin", venv=True)
    stable = fake_python(tmp_path / "usr" / "bin")
    text = daemon.unit_text(Path("/home/x/machine.toml"), path=f"{venv.parent}{os.pathsep}{stable.parent}", clone=Path("/home/x/sp"))
    assert f"ExecStart={stable} -m singlepane" in text and str(venv) not in text.split("ExecStart=")[1]
    assert "Environment=PYTHONPATH=/home/x/sp\n" in text


def test_the_unit_uses_the_interpreter_named_in_settings(tmp_path):
    venv = fake_python(tmp_path / "tool" / "venv" / "bin", venv=True)
    text = daemon.unit_text(Path("/m.toml"), python=str(venv), path="/usr/bin", clone=Path("/c"))
    assert f"ExecStart={venv} -m singlepane" in text


def test_the_setting_is_shipped_with_a_default_that_is_a_name():
    assert settings.load(None, Path("/nonexistent/machine.toml")).value("daemon.python") == "python3"


def test_doctor_flags_a_launcher_and_a_unit_whose_interpreter_is_gone(tmp_path):
    launcher = tmp_path / "bin" / "singlepane"
    launcher.parent.mkdir()
    launcher.write_text(pathinstall.wrapper_text("/clone", "/gone/venv/bin/python3"))
    unit = tmp_path / "singlepane-engine.service"
    unit.write_text(daemon.unit_text(Path("/m.toml"), python="/gone2/bin/python3", path="/usr/bin", clone=Path("/c")))
    ok, why = doctor.interpreters([launcher, unit])
    assert not ok
    assert str(launcher) in why and "/gone/venv/bin/python3" in why and str(unit) in why and "/gone2/bin/python3" in why


def test_doctor_passes_when_the_interpreters_exist(tmp_path):
    exe = fake_python(tmp_path / "usr" / "bin")
    launcher = tmp_path / "singlepane"
    launcher.write_text(pathinstall.wrapper_text("/clone", str(exe)))
    assert doctor.interpreters([launcher, tmp_path / "absent"]) == (True, "")


def test_a_version_venv_is_built_from_the_stable_interpreter_not_the_installing_one(tmp_path, monkeypatch):
    import subprocess
    import sys
    from singlepane.core import versions
    log = tmp_path / "builder.log"
    builder = tmp_path / "usr" / "bin" / "python3"
    builder.parent.mkdir(parents=True)
    builder.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexec {sys.executable} "$@"\n')
    builder.chmod(0o755)
    installing = fake_python(tmp_path / "tool" / "venv" / "bin", venv=True)
    monkeypatch.setattr(pathinstall, "stable_python", lambda name="python3", path=None: str(builder))
    repo = Path(__file__).resolve().parents[1]
    commit = versions.install(repo, tmp_path / "share", tmp_path / "bin", "singlepane", python=str(installing), sites=[])
    assert "-m venv" in log.read_text()
    launcher = (tmp_path / "share" / "versions" / commit / "bin" / "singlepane").read_text()
    assert str(tmp_path / "share" / "versions" / commit / "venv" / "bin" / "python") in launcher


def test_the_setting_reaches_the_version_venv_build(tmp_path):
    import sys
    from singlepane.core import versions
    log = tmp_path / "chosen.log"
    chosen = tmp_path / "opt" / "py" / "bin" / "python3"
    chosen.parent.mkdir(parents=True)
    chosen.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexec {sys.executable} "$@"\n')
    chosen.chmod(0o755)
    machine = tmp_path / "machine.toml"
    (tmp_path / "engine.toml").write_text(f'[daemon]\npython = "{chosen}"\n')
    repo = Path(__file__).resolve().parents[1]
    versions.install(repo, tmp_path / "share", tmp_path / "bin", "singlepane", sites=[], config=machine)
    assert "-m venv" in log.read_text()


def test_the_unit_pythonpath_is_the_source_clone_not_the_running_version(tmp_path, monkeypatch):
    """Run through the installed launcher, `__file__` is `versions/<commit>/src`, which prune removes."""
    import json
    from singlepane.core import versions
    root = tmp_path / "share"
    root.mkdir()
    (root / "layout.json").write_text(json.dumps({"source": "/home/x/sp", "command": "singlepane", "bin_dir": "/b"}))
    monkeypatch.setattr(versions, "default_root", lambda: root)
    text = daemon.unit_text(Path("/m.toml"), python="/usr/bin/python3", path="/usr/bin")
    assert "Environment=PYTHONPATH=/home/x/sp\n" in text
