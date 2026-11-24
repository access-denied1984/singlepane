"""The repository is an installable package: metadata, importable modules, the tracker split."""
import importlib
import os
import shutil
import subprocess
import pkgutil
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "agent_harness"
# Modules that stay out of the import check: they run code on import or wait for the later cards (HAR.6-HAR.8).
NOT_IMPORTED = {"agent_harness.__main__"}


def modules(skip=()):
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(ROOT).with_suffix("")
        parts = list(relative.parts)
        if parts[-1] == "__init__":
            parts.pop()
        found.append(".".join(parts))
    return [name for name in found if name not in skip]


def test_pyproject_names_the_package_and_the_console_script():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert meta["project"]["name"] == "agent-harness"
    assert meta["project"]["scripts"]["harness"].startswith("agent_harness.")
    entry_module, _, entry_function = meta["project"]["scripts"]["harness"].partition(":")
    assert callable(getattr(importlib.import_module(entry_module), entry_function))
    assert "agent_harness*" in meta["tool"]["setuptools"]["packages"]["find"]["include"]


def test_every_folder_of_the_package_is_a_package():
    missing = [str(folder.relative_to(ROOT)) for folder in [PACKAGE, *PACKAGE.rglob("*")]
               if folder.is_dir() and folder.name != "__pycache__" and not (folder / "__init__.py").is_file()]
    assert missing == []


@pytest.mark.parametrize("name", modules(NOT_IMPORTED))
def test_module_imports(name):
    importlib.import_module(name)


def test_walk_finds_the_same_modules_as_the_files():
    walked = {info.name for info in pkgutil.walk_packages([str(PACKAGE)], "agent_harness.")}
    assert walked == {name for name in modules() if name != "agent_harness"}


def test_the_forgejo_client_lives_with_the_forgejo_adapter():
    from agent_harness.adapters.forgejo import client
    assert {"Forgejo", "WorkflowForgejo"} <= set(vars(client))


def test_the_acmetrack_client_holds_only_acmetrack():
    from agent_harness.adapters.acmetrack import client
    assert "Acmetrack" in vars(client)
    assert "Forgejo" not in vars(client) and "WorkflowForgejo" not in vars(client)


def test_the_registry_builds_both_builtin_trackers():
    from agent_harness.ports import tracker

    class Project:
        name = "p"
        token_file = None
        statuses = None
        api = None
        repo = None
        project_id = "x"

    for kind in ("forgejo", "acmetrack"):
        Project.tracker = kind
        with pytest.raises(tracker.TrackerError, match="token_file is required"):
            tracker.build(Project)
    assert {"forgejo", "acmetrack"} <= set(tracker.FACTORIES)


def test_the_registry_names_no_tracker_kind_in_code():
    source = (ROOT / "agent_harness" / "ports" / "tracker.py").read_text()
    assert "Forgejo(" not in source and "Acmetrack(" not in source


def test_the_ignore_file_holds_the_harness_rules_and_no_second_file_is_left():
    assert not (ROOT / "harness.gitignore").exists()
    lines = (ROOT / ".gitignore").read_text().split()
    assert "__pycache__/" in lines and lines.count("__pycache__/") == 1


def uv_binary():
    found = shutil.which("uv")
    if found:
        return found
    for candidate in sorted(Path.home().glob(".hermes/tools/uv-*/uv")):
        return str(candidate)
    return None


@pytest.mark.skipif(uv_binary() is None, reason="needs uv to make the isolated environment")
def test_an_isolated_install_provides_the_console_script_and_the_package_data(tmp_path):
    """Installs the package into a fresh environment and runs the installed `harness` from another folder.
    The tree is copied first: setuptools walks every symlink of a tree, and a task worktree links its agent folder."""
    uv, source, venv = uv_binary(), tmp_path / "src", tmp_path / "venv"
    source.mkdir()
    shutil.copy(ROOT / "pyproject.toml", source)
    shutil.copytree(PACKAGE, source / "agent_harness", ignore=shutil.ignore_patterns("__pycache__"))
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    run = lambda *args, **kw: subprocess.run(args, capture_output=True, text=True, env=env, cwd=tmp_path, timeout=240, **kw)
    assert run(uv, "venv", "-q", str(venv)).returncode == 0
    python = str(venv / "bin" / "python")
    # the build tool comes from the uv cache or the index; with neither reachable the install cannot be checked here
    tool = run(uv, "pip", "install", "-q", "--python", python, "setuptools>=68")
    if tool.returncode:
        pytest.skip(f"no build tool reachable: {tool.stderr.strip()[-200:]}")
    done = run(uv, "pip", "install", "-q", "--no-build-isolation", "--python", python, str(source))
    assert done.returncode == 0, done.stderr
    script = run(str(venv / "bin" / "harness"), "--help")
    assert script.returncode == 0 and "usage: harness" in script.stdout, script.stderr
    where = run(python, "-I", "-c", "import agent_harness.client as c, pathlib; p = pathlib.Path(c.__file__).parent; "
                "print(p, (p / 'output_gate.json').is_file())")
    assert where.returncode == 0, where.stderr
    folder, has_data = where.stdout.split()
    assert str(venv) in folder and has_data == "True"
    # no repository named: the installed command stops with what to set, not with a traceback
    bare = run(str(venv / "bin" / "harness"), "--config", str(tmp_path / "m.toml"), "status")
    assert bare.returncode != 0 and "Traceback" not in bare.stderr
