"""vataga runs from installed versions: a merge into its own clone installs the next one beside the running one,
and the command switches to it only when vataga is idle."""
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga.common import versions

ID = ["-c", "user.name=t", "-c", "user.email=t@example.test"]


def git(cwd, *args):
    return subprocess.run(["git", *ID, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class World:
    """A clone of vataga, the install root, the bin dir and one project (the clone) with its state dir."""

    def __init__(self, tmp_path):
        self.clone = tmp_path / "clone"
        self.root, self.bin = tmp_path / "share", tmp_path / "bin"
        self.state = tmp_path / "state"
        self.sweep = tmp_path / "sweep.lock"
        git(tmp_path, "init", "-q", "-b", "master", str(self.clone))
        (self.clone / "vataga").mkdir()
        (self.clone / "vataga" / "__init__.py").write_text("VERSION = 1\n")
        (self.clone / "vataga" / "__main__.py").write_text("from . import VERSION\nprint('version', VERSION)\n")
        self.commit("one")
        self.project = SimpleNamespace(name="p", repo=str(self.clone))

    def commit(self, text):
        (self.clone / "vataga" / "__init__.py").write_text(f"VERSION = {len(text)}\n") if text != "one" else None
        git(self.clone, "add", "vataga")
        git(self.clone, "commit", "-q", "--allow-empty", "-m", text)
        return git(self.clone, "rev-parse", "HEAD")

    def state_dir_of(self, repo):
        return self.state

    def install_first(self):
        commit = versions.install(self.clone, self.root, self.bin, "vataga")
        versions.switch(self.root, commit, self.bin, "vataga")
        return commit

    def runs_from(self):
        link = self.bin / "vataga"
        return link.resolve().parent.parent.name

    def merge(self, apply=None):
        self.commit("two!")
        return versions.install(self.clone, self.root, self.bin, "vataga")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_an_installed_version_is_the_commit_in_its_own_venv_and_the_command_runs_it(world):
    first = world.install_first()
    version = world.root / "versions" / first
    assert (version / "venv" / "bin" / "python").exists() and (version / "src" / "vataga" / "__init__.py").exists()
    assert (world.bin / "vataga").is_symlink() and world.runs_from() == first
    done = subprocess.run([str(world.bin / "vataga")], capture_output=True, text=True, cwd=world.root)
    assert (done.returncode, done.stdout.strip()) == (0, "version 1"), done.stderr


def test_a_version_never_changes_when_the_clone_does(world):
    first = world.install_first()
    world.commit("changed clone")
    done = subprocess.run([str(world.bin / "vataga")], capture_output=True, text=True, cwd=world.root)
    assert done.stdout.strip() == "version 1" and world.runs_from() == first


def test_the_symlink_switch_is_an_atomic_rename_over_the_existing_link(world, monkeypatch):
    old = world.install_first()
    new = world.merge(apply="manual")
    renames = []
    real = os.replace
    monkeypatch.setattr(versions.os, "replace", lambda a, b: (renames.append((os.readlink(a), str(b), os.path.lexists(b))), real(a, b)))
    versions.switch(world.root, new, world.bin, "vataga")
    current = str(world.root / "current")
    assert (str(world.root / "versions" / new), current, True) in renames    # the old link was there when it was replaced
    assert world.runs_from() == new and old != new


def test_the_switch_replaces_a_plain_wrapper_file_of_an_older_install(world):
    commit = versions.install(world.clone, world.root, world.bin, "vataga")
    world.bin.mkdir(parents=True)
    (world.bin / "vataga").write_text("#!/bin/sh\nold wrapper\n")
    versions.switch(world.root, commit, world.bin, "vataga")
    assert (world.bin / "vataga").is_symlink() and world.runs_from() == commit


def test_switching_to_a_version_that_is_not_installed_fails_and_changes_nothing(world):
    old = world.install_first()
    with pytest.raises(FileNotFoundError):
        versions.switch(world.root, "0" * 40, world.bin, "vataga")
    assert world.runs_from() == old


def write_run(world, name, **fields):
    import json
    (world.state / "kanban").mkdir(parents=True, exist_ok=True)
    (world.state / "kanban" / f"{name}.json").write_text(json.dumps({"id": name, **fields}))


def board_of(monkeypatch, statuses):
    """`kanban_run.board_task` answering from `statuses` (task id -> status); an id missing is a task the board does not know."""
    from vataga.common import kanban_run
    asked = []

    def show(task_id):
        asked.append(task_id)
        if task_id not in statuses:
            raise kanban_run.KanbanError(f"no such task: {task_id}")
        return {"task": {"id": task_id, "status": statuses[task_id]}}
    monkeypatch.setattr(kanban_run, "board_task", show)
    return asked


def test_old_versions_are_pruned_but_the_running_and_waiting_ones_stay(world):
    first = world.install_first()
    commits = [first]
    for number in range(5):
        world.commit("x" * (number + 5))
        commits.append(versions.install(world.clone, world.root, world.bin, "vataga"))
        os.utime(world.root / "versions" / commits[-1], (1_000_000 + number, 1_000_000 + number))
    versions.prune(world.root)
    left = {d.name for d in (world.root / "versions").iterdir()}
    assert first in left and commits[-1] in left and len(left) <= versions.KEEP + 1


# ─── the tick and `vataga update` ─────────────────────────────────────────


@pytest.fixture
def cli_world(world, monkeypatch):
    from vataga import cli
    monkeypatch.setattr(cli, "state_dir_of", world.state_dir_of)
    monkeypatch.setattr(versions, "default_root", lambda: world.root)
    monkeypatch.setattr(versions, "sweep_lock_path", lambda: world.sweep)
    monkeypatch.setattr(versions, "running_task", lambda projects, state_dir_of: None)
    monkeypatch.setattr(cli.pathinstall, "user_bin", lambda: world.bin)
    monkeypatch.setattr(cli.pathinstall, "site_dirs", lambda: (world.root / "site", world.root / "stale"))
    return cli, world


class Reached(Exception):
    pass


class Replaced(BaseException):
    """What `os.execve` never returns, not caught by a pass's `except Exception`."""


# ─── the adapters a version must still find ──────────────────────────────────

REPO = Path(__file__).resolve().parent.parent


def build_wheel(into, name, version, files, requires=(), entry_points=""):
    """A wheel as `pip wheel` makes it: METADATA with `Requires-Dist`, `entry_points.txt` and a RECORD with hashes."""
    import base64
    import hashlib
    import zipfile
    info = f"{name}-{version}.dist-info"
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n" + "".join(f"Requires-Dist: {r}\n" for r in requires)
    body = {**files, f"{info}/METADATA": meta, f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    if entry_points:
        body[f"{info}/entry_points.txt"] = entry_points
    digest = lambda data: "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data.encode()).digest()).rstrip(b"=").decode()
    record = "".join(f"{path},{digest(data)},{len(data.encode())}\n" for path, data in body.items()) + f"{info}/RECORD,,\n"
    wheel = Path(into) / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, data in {**body, f"{info}/RECORD": record}.items():
            archive.writestr(path, data)
    return wheel


@pytest.fixture
def adapter_python(tmp_path):
    """A python (a venv with pip) in which a tracker adapter and the library it needs were installed by `pip install`,
    the adapter's metadata naming the library: pip resolves the dependency itself."""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    build_wheel(wheels, "adapter_lib", "2.0", {"adapter_lib.py": "ANSWER = 42\n"})
    build_wheel(wheels, "real_adapter", "1.0",
                {"real_adapter/__init__.py": "import adapter_lib\n\n\nclass Adapter:\n    def __init__(self, settings, secrets):\n"
                                             "        self.settings, self.answer = settings, adapter_lib.ANSWER\n"},
                requires=["adapter_lib>=2"], entry_points="[harness.adapters]\ntracker.real = real_adapter:Adapter\n")
    outer = tmp_path / "outer"
    subprocess.run([sys.executable, "-m", "venv", str(outer)], check=True, capture_output=True)
    python = outer / "bin" / "python"
    subprocess.run([str(python), "-m", "pip", "install", "--no-index", "--find-links", str(wheels), "real_adapter"],
                   check=True, capture_output=True)
    return python


def run_in_version(root, commit, code, tmp_path):
    version = Path(root) / "versions" / commit
    return subprocess.run([str(version / "venv" / "bin" / "python"), "-P", "-c", code], capture_output=True, text=True,
                          cwd=tmp_path, env={"PATH": os.environ["PATH"], "PYTHONPATH": str(version / "src")})


BUILD = ("from vataga.ports.registry import Registry; found = Registry().build('tracker', {'adapter': 'real', 'option': 7}, None); "
         "print(type(found).__module__, found.settings, found.answer)")


def test_a_version_keeps_the_adapter_and_its_dependency_installed_in_the_python_that_installed_it(adapter_python, tmp_path):
    commit = versions.install(REPO, tmp_path / "share", tmp_path / "bin", "vataga", python=str(adapter_python))
    done = run_in_version(tmp_path / "share", commit, BUILD, tmp_path)
    assert (done.returncode, done.stdout.strip()) == (0, "real_adapter {'option': 7} 42"), done.stderr


def test_the_adapter_survives_the_switch_to_the_next_version(adapter_python, tmp_path):
    root, bin_dir = tmp_path / "share", tmp_path / "bin"
    first = versions.install(REPO, root, bin_dir, "vataga", python=str(adapter_python))
    versions.switch(root, first, bin_dir, "vataga")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(REPO), str(clone)], check=True, capture_output=True)
    git(clone, "commit", "-q", "--allow-empty", "-m", "next")
    # the installing python is now a version of vataga itself: it passes on the sites its first install recorded
    installed = root / "current" / "venv" / "bin" / "python"
    second = versions.install(clone, root, bin_dir, "vataga", python=str(installed))
    versions.switch(root, second, bin_dir, "vataga")
    assert second != first
    done = run_in_version(root, second, BUILD, tmp_path)
    assert (done.returncode, done.stdout.strip()) == (0, "real_adapter {'option': 7} 42"), done.stderr


def test_a_version_without_those_directories_does_not_find_the_adapter(adapter_python, tmp_path):
    commit = versions.install(REPO, tmp_path / "share", tmp_path / "bin", "vataga", python=str(adapter_python), sites=[])
    done = run_in_version(tmp_path / "share", commit, BUILD, tmp_path)
    assert done.returncode != 0 and "unknown adapter" in done.stderr


def test_the_sites_default_to_those_of_the_installing_python_and_are_recorded(world):
    import importlib.util
    commit = versions.install(world.clone, world.root, world.bin, "vataga")
    recorded = versions.layout(world.root)["sites"]
    assert recorded and str(Path(importlib.util.find_spec("pytest").origin).parent.parent) in recorded
    pth = next((world.root / "versions" / commit / "venv").glob("lib/python*/site-packages/vataga-adapters.pth")).read_text()
    assert all(site in pth for site in recorded)


# ─── no process starts between the check and the switch ──────────────────────

CHILD = "import sys; from vataga.common import versions; versions.enter_activity(sys.argv[1]); print('entered', flush=True)"


def child(path, tmp_path):
    return subprocess.Popen([sys.executable, "-c", CHILD, str(path)], stdout=subprocess.PIPE, text=True, cwd=tmp_path,
                            env={**os.environ, "PYTHONPATH": str(REPO)})


# ─── what starts a process starts the installed command ──────────────────────

def test_the_command_to_start_is_the_installed_one_or_this_python(world):
    assert versions.command_argv(world.root) == [sys.executable, "-m", "vataga"]
    world.install_first()
    assert versions.command_argv(world.root) == [str(world.bin / "vataga")]


def test_a_child_does_not_inherit_the_path_of_the_version_that_starts_it(world):
    old = world.install_first()
    env = {"PATH": "/bin", "PYTHONPATH": f"{world.root / 'versions' / old / 'src'}{os.pathsep}/elsewhere"}
    assert versions.child_env(env, world.root) == {"PATH": "/bin", "PYTHONPATH": "/elsewhere"}
    assert "PYTHONPATH" not in versions.child_env({"PYTHONPATH": str(world.root / "versions" / old / "src")}, world.root)


def test_the_command_started_after_a_switch_runs_the_new_version(world):
    old = world.install_first()
    new = world.merge(apply="manual")
    versions.switch(world.root, new, world.bin, "vataga")
    env = versions.child_env({**os.environ, "PYTHONPATH": str(world.root / "versions" / old / "src")}, world.root)
    done = subprocess.run(versions.command_argv(world.root), capture_output=True, text=True, cwd=world.root, env=env)
    assert done.stdout.strip() == "version 4"


# ─── a real tracker adapter and a real start over ───────────────────────────

def adapter_package():
    """(package folder, tracker kind) of an external tracker adapter, or None. `VATAGA_ADAPTER_SRC` (the package folder) and
    `VATAGA_ADAPTER_KIND` name it; else a checkout `vataga-<kind>` beside this repository holding `vataga_<kind>`."""
    named, kind = os.environ.get("VATAGA_ADAPTER_SRC"), os.environ.get("VATAGA_ADAPTER_KIND")
    if named and kind:
        path = Path(named)
        return (path, kind) if (path / "__init__.py").is_file() else None
    for base in REPO.parents[:3]:
        for checkout in sorted(base.glob("vataga-*")):
            kind = checkout.name.removeprefix("vataga-")
            if (checkout / f"vataga_{kind}" / "__init__.py").is_file():
                return checkout / f"vataga_{kind}", kind
    return None


ADAPTER_BUILD = (
    "import sys, json; from pathlib import Path; from types import SimpleNamespace; import vataga\n"
    "from vataga.ports import tracker\n"
    "tracker.load_plugins([sys.argv[1]])\n"
    "Path(sys.argv[2]).write_text('key')\n"
    "found = tracker.build(SimpleNamespace(name='p', tracker=sys.argv[3], token_file=sys.argv[2], project_id='x', api='http://127.0.0.1:1', tracker_public=False))\n"
    "print(json.dumps([type(found).__name__, type(found).__module__, vataga.__file__, found.project_id]))\n")


def build_adapter_in(root, commit, tmp_path, package, kind):
    version = Path(root) / "versions" / commit
    done = subprocess.run([str(version / "venv" / "bin" / "python"), "-P", "-c", ADAPTER_BUILD, str(package), str(tmp_path / "key"), kind],
                          capture_output=True, text=True, cwd=tmp_path, env={"PATH": os.environ["PATH"], "PYTHONPATH": str(version / "src")})
    assert done.returncode == 0, done.stderr
    import json
    return json.loads(done.stdout)


def install_two_versions(tmp_path, root=None):
    """The repository's HEAD installed and switched to, then the next commit of a clone of it installed beside it."""
    root, bin_dir = root or tmp_path / "share", tmp_path / "bin"
    first = versions.install(REPO, root, bin_dir, "vataga")
    versions.switch(root, first, bin_dir, "vataga")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(REPO), str(clone)], check=True, capture_output=True)
    git(clone, "commit", "-q", "--allow-empty", "-m", "next")
    second = versions.install(clone, root, bin_dir, "vataga", python=str(root / "current" / "venv" / "bin" / "python"))
    assert second != first
    return root, bin_dir, first, second


def test_a_real_tracker_adapter_is_built_by_the_installed_version_and_by_the_next_one_after_the_switch(tmp_path):
    found = adapter_package()
    if found is None:
        pytest.skip("no adapter package here: put a `vataga-<kind>` checkout beside this repository, or set VATAGA_ADAPTER_SRC and VATAGA_ADAPTER_KIND")
    package, kind = found
    root, bin_dir, first, second = install_two_versions(tmp_path)
    for commit in (first, second):
        if commit == second:
            versions.switch(root, second, bin_dir, "vataga")
        name, module, where, project_id = build_adapter_in(root, commit, tmp_path, package, kind)
        assert (name, module.split(".")[0], project_id) == (kind.capitalize(), package.name, "x")
        assert where.startswith(str(root / "versions" / commit))


TRACE_PLUGIN = (
    "import os, sys\n"
    "import vataga\n"
    "with open(os.environ['TRACE_FILE'], 'a') as trace:\n"
    "    trace.write(f'{os.getpid()} {vataga.__file__} {\" \".join(sys.argv[1:])}\\n')\n")


