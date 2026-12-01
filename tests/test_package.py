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
PACKAGE = ROOT / "singlepane"
# Modules that stay out of the import check: they run code on import or wait for the later cards (HAR.6-HAR.8).
NOT_IMPORTED = {"singlepane.__main__"}


def modules(skip=()):
    """Every module of the package except the AcmeTrack adapter, whose checks live in tests/acmetrack/."""
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(ROOT).with_suffix("")
        parts = list(relative.parts)
        if parts[-1] == "__init__":
            parts.pop()
        found.append(".".join(parts))
    return [name for name in found if name not in skip and not is_acmetrack(name)]


def is_acmetrack(name):
    return name == "singlepane.adapters.acmetrack" or name.startswith("singlepane.adapters.acmetrack.")


def test_pyproject_names_the_package_and_the_console_script():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert meta["project"]["name"] == "singlepane"
    assert meta["project"]["scripts"] == {"singlepane": "singlepane.cli:main", "harness": "singlepane.cli:main"}
    entry_module, _, entry_function = meta["project"]["scripts"]["singlepane"].partition(":")
    assert callable(getattr(importlib.import_module(entry_module), entry_function))
    assert set(meta["tool"]["setuptools"]["packages"]["find"]["include"]) == {"singlepane*", "agent_harness*"}
    assert meta["tool"]["setuptools"]["package-data"].keys() == {"singlepane"}


def test_every_folder_of_the_package_is_a_package():
    missing = [str(folder.relative_to(ROOT)) for folder in [PACKAGE, *PACKAGE.rglob("*")]
               if folder.is_dir() and folder.name != "__pycache__" and not (folder / "__init__.py").is_file()]
    assert missing == []


@pytest.mark.parametrize("name", modules(NOT_IMPORTED))
def test_module_imports(name):
    importlib.import_module(name)


def test_walk_finds_the_same_modules_as_the_files():
    walked = {info.name for info in pkgutil.walk_packages([str(PACKAGE)], "singlepane.", onerror=lambda name: None)
              if not is_acmetrack(info.name)}
    assert walked == {name for name in modules() if name != "singlepane"}


def test_the_forgejo_client_lives_with_the_forgejo_adapter():
    from singlepane.adapters.forgejo import client
    assert {"Forgejo", "WorkflowForgejo"} <= set(vars(client))


def test_the_forgejo_tracker_is_built_by_the_registry_and_acmetrack_stays_a_builtin_name():
    from singlepane.ports import tracker

    class Project:
        name = "p"
        token_file = None
        statuses = None
        api = None
        repo = None
        project_id = "x"
        tracker = "forgejo"

    with pytest.raises(tracker.TrackerError, match="token_file is required"):
        tracker.build(Project)
    assert "forgejo" in tracker.FACTORIES
    assert {"forgejo", "acmetrack"} <= set(tracker.BUILTIN)


def test_the_registry_names_no_tracker_kind_in_code():
    source = (ROOT / "singlepane" / "ports" / "tracker.py").read_text()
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


def test_the_package_finder_walks_no_namespace_folders():
    """The PEP 420 finder walks every folder, symlinks included; a task worktree links its agent folder back into the
    tree, so discovery never finishes. Regular packages only."""
    find = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["packages"]["find"]
    assert find["include"] == ["singlepane*", "agent_harness*"] and find["namespaces"] is False


@pytest.mark.skipif(uv_binary() is None, reason="needs uv to make the isolated environment")
def test_an_isolated_install_of_the_real_source_provides_the_console_script_and_the_package_data(tmp_path):
    """Installs this very tree (no copy: a worktree's linked folders are part of what must not hang the build) into a
    fresh environment and runs the installed `harness` from another folder with its own HOME."""
    uv, venv, home = uv_binary(), tmp_path / "venv", tmp_path / "home"
    machine = home / ".config" / "agent-harness" / "machine.toml"
    machine.parent.mkdir(parents=True)
    machine.write_text('[pools.c]\nclient = "claude"\n[projects.acme]\nrepo = "/r"\nkey = "ACME"\n')   # valid, names no repository
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "HARNESS_CONFIG", "SINGLEPANE_CONFIG")}
    env["HOME"] = str(home)
    run = lambda *args, **kw: subprocess.run(args, capture_output=True, text=True, env=env, cwd=tmp_path, timeout=240, **kw)
    assert run(uv, "venv", "-q", str(venv)).returncode == 0
    python = str(venv / "bin" / "python")
    # the build tool comes from the uv cache or the index; with neither reachable the install cannot be checked here
    tool = run(uv, "pip", "install", "-q", "--python", python, "setuptools>=68")
    if tool.returncode:
        pytest.skip(f"no build tool reachable: {tool.stderr.strip()[-200:]}")
    done = run(uv, "pip", "install", "-q", "--no-build-isolation", "--python", python, str(ROOT))
    assert done.returncode == 0, done.stderr
    script = run(str(venv / "bin" / "harness"), "--help")
    assert script.returncode == 0 and "usage: harness" in script.stdout, script.stderr
    where = run(python, "-I", "-c", "import singlepane.client as c, pathlib; p = pathlib.Path(c.__file__).parent; "
                "print(p, (p / 'output_gate.json').is_file())")
    assert where.returncode == 0, where.stderr
    folder, has_data = where.stdout.split()
    assert str(venv) in folder and has_data == "True"
    # a valid machine file that names no repository: the installed command stops with what to set, not with a traceback
    bare = run(str(venv / "bin" / "harness"), "status")
    assert bare.returncode != 0 and "Traceback" not in bare.stderr
    assert f"no config repository: set SINGLEPANE_CONFIG (or HARNESS_CONFIG) or `config_repo` in {machine}" in bare.stderr, bare.stderr
