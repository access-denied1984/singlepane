"""singlepane runs from installed versions: a merge into its own clone installs the next one beside the running one,
and the command switches to it only when singlepane is idle."""
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from singlepane.core import events, versions
from singlepane.core.run_events import Handlers
from singlepane.settings import workflow

ID = ["-c", "user.name=t", "-c", "user.email=t@example.test"]


def git(cwd, *args):
    return subprocess.run(["git", *ID, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class World:
    """A clone of singlepane, the install root, the bin dir and one project (the clone) with its state dir."""

    def __init__(self, tmp_path):
        self.clone = tmp_path / "clone"
        self.root, self.bin = tmp_path / "share", tmp_path / "bin"
        self.state = tmp_path / "state"
        self.sweep = tmp_path / "sweep.lock"
        git(tmp_path, "init", "-q", "-b", "master", str(self.clone))
        (self.clone / "singlepane").mkdir()
        (self.clone / "singlepane" / "__init__.py").write_text("VERSION = 1\n")
        (self.clone / "singlepane" / "__main__.py").write_text("from . import VERSION\nprint('version', VERSION)\n")
        self.commit("one")
        self.project = SimpleNamespace(name="p", repo=str(self.clone))

    def commit(self, text):
        (self.clone / "singlepane" / "__init__.py").write_text(f"VERSION = {len(text)}\n") if text != "one" else None
        git(self.clone, "add", "singlepane")
        git(self.clone, "commit", "-q", "--allow-empty", "-m", text)
        return git(self.clone, "rev-parse", "HEAD")

    def state_dir_of(self, repo):
        return self.state

    def install_first(self):
        commit = versions.install(self.clone, self.root, self.bin, "singlepane")
        versions.switch(self.root, commit, self.bin, "singlepane")
        return commit

    def runs_from(self):
        link = self.bin / "singlepane"
        return link.resolve().parent.parent.name

    def merge(self, apply="between_runs", **idle):
        self.commit("two!")
        return versions.after_merge(self.clone, [self.project], self.state_dir_of, apply, root=self.root,
                                    sweep_lock=self.sweep, running=lambda: None, **idle)

    def tick(self, apply="between_runs", **idle):
        return versions.apply_pending([self.project], self.state_dir_of, apply, root=self.root, sweep_lock=self.sweep,
                                      running=idle.pop("running", lambda: None), **idle)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_an_installed_version_is_the_commit_in_its_own_venv_and_the_command_runs_it(world):
    first = world.install_first()
    version = world.root / "versions" / first
    assert (version / "venv" / "bin" / "python").exists() and (version / "src" / "singlepane" / "__init__.py").exists()
    assert (world.bin / "singlepane").is_symlink() and world.runs_from() == first
    done = subprocess.run([str(world.bin / "singlepane")], capture_output=True, text=True, cwd=world.root)
    assert (done.returncode, done.stdout.strip()) == (0, "version 1"), done.stderr


def test_a_version_never_changes_when_the_clone_does(world):
    first = world.install_first()
    world.commit("changed clone")
    done = subprocess.run([str(world.bin / "singlepane")], capture_output=True, text=True, cwd=world.root)
    assert done.stdout.strip() == "version 1" and world.runs_from() == first


def test_an_own_merge_with_a_held_hold_lock_installs_and_the_command_keeps_the_old_version(world):
    old = world.install_first()
    with events.hold(world.state, "card:p#7"):
        new = world.merge()
        assert new != old and (world.root / "versions" / new).is_dir()
        assert world.runs_from() == old
        assert world.tick() is None and world.runs_from() == old
    assert world.tick() == new and world.runs_from() == new


def test_after_release_the_next_tick_switches_and_forgets_the_waiting_version(world):
    world.install_first()
    with events.hold(world.state, "project:p"):
        new = world.merge()
    assert versions.pending(world.root) == new
    assert world.tick() == new
    assert versions.pending(world.root) is None and versions.current(world.root) == new


def test_an_idle_own_merge_switches_at_once(world):
    world.install_first()
    new = world.merge()
    assert world.runs_from() == new


def test_manual_installs_and_never_switches(world):
    old = world.install_first()
    new = world.merge(apply="manual")
    assert (world.root / "versions" / new).is_dir() and world.runs_from() == old
    assert world.tick(apply="manual") is None and world.runs_from() == old
    assert versions.pending(world.root) == new


def test_a_merge_into_another_repository_installs_nothing(world, tmp_path):
    world.install_first()
    other = tmp_path / "other"
    git(tmp_path, "init", "-q", "-b", "master", str(other))
    git(other, "commit", "-q", "--allow-empty", "-m", "x")
    assert versions.after_merge(other, [world.project], world.state_dir_of, "between_runs", root=world.root) is None
    assert len(list((world.root / "versions").iterdir())) == 1


def test_without_an_installed_layout_nothing_happens(world):
    assert versions.after_merge(world.clone, [world.project], world.state_dir_of, "between_runs", root=world.root) is None
    assert versions.apply_pending([world.project], world.state_dir_of, "between_runs", root=world.root) is None


def test_the_symlink_switch_is_an_atomic_rename_over_the_existing_link(world, monkeypatch):
    old = world.install_first()
    new = world.merge(apply="manual")
    renames = []
    real = os.replace
    monkeypatch.setattr(versions.os, "replace", lambda a, b: (renames.append((os.readlink(a), str(b), os.path.lexists(b))), real(a, b)))
    versions.switch(world.root, new, world.bin, "singlepane")
    current = str(world.root / "current")
    assert (str(world.root / "versions" / new), current, True) in renames    # the old link was there when it was replaced
    assert world.runs_from() == new and old != new


def test_the_switch_replaces_a_plain_wrapper_file_of_an_older_install(world):
    commit = versions.install(world.clone, world.root, world.bin, "singlepane")
    world.bin.mkdir(parents=True)
    (world.bin / "singlepane").write_text("#!/bin/sh\nold wrapper\n")
    versions.switch(world.root, commit, world.bin, "singlepane")
    assert (world.bin / "singlepane").is_symlink() and world.runs_from() == commit


def test_switching_to_a_version_that_is_not_installed_fails_and_changes_nothing(world):
    old = world.install_first()
    with pytest.raises(FileNotFoundError):
        versions.switch(world.root, "0" * 40, world.bin, "singlepane")
    assert world.runs_from() == old


def test_a_held_lock_of_any_subject_is_not_idle(world):
    with events.hold(world.state, "anything-at-all"):
        assert versions.idle([world.state], world.sweep)[0] is False
    assert versions.idle([world.state], world.sweep) == (True, "")


def test_a_released_lock_file_is_idle(world):
    with events.hold(world.state, "k"):
        pass
    assert versions.idle([world.state], world.sweep)[0] is True


def test_a_tick_holding_the_sweep_lock_is_not_idle_but_the_tick_itself_may_ask(world):
    descriptor = os.open(world.sweep, os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        assert versions.idle([world.state], world.sweep)[0] is False
        assert versions.idle([world.state], world.sweep, own_lock_fd=descriptor)[0] is True
    finally:
        os.close(descriptor)


def test_a_running_board_task_of_a_live_run_is_not_idle(world):
    ok, why = versions.idle([world.state], world.sweep, running=lambda: "t_9")
    assert ok is False and "t_9" in why


def write_run(world, name, **fields):
    import json
    (world.state / "kanban").mkdir(parents=True, exist_ok=True)
    (world.state / "kanban" / f"{name}.json").write_text(json.dumps({"id": name, **fields}))


def board_of(monkeypatch, statuses):
    """`kanban_run.board_task` answering from `statuses` (task id -> status); an id missing is a task the board does not know."""
    from singlepane.core import kanban_run
    asked = []

    def show(task_id):
        asked.append(task_id)
        if task_id not in statuses:
            raise kanban_run.KanbanError(f"no such task: {task_id}")
        return {"task": {"id": task_id, "status": statuses[task_id]}}
    monkeypatch.setattr(kanban_run, "board_task", show)
    return asked


def test_the_board_task_status_decides_running_tasks(world, monkeypatch):
    write_run(world, "a", phase="RUNNING", tasks=["t_0", "t_1"])
    write_run(world, "b", phase="RUNNING", tasks=["t_2"])
    write_run(world, "c", phase="MERGED", tasks=["t_3"])
    asked = board_of(monkeypatch, {"t_1": "done", "t_2": "running", "t_3": "running"})
    assert versions.running_task([world.project], world.state_dir_of) == "t_2"
    assert sorted(asked) == ["t_1", "t_2"]          # the last task of a live run; a merged run owes nothing


def test_a_running_qa_task_counts_in_any_phase(world, monkeypatch):
    write_run(world, "a", phase="PR_OPEN", tasks=["t_1"], qa={"task": "t_qa", "profile": "x"})
    write_run(world, "b", phase="MERGED", tasks=["t_2"], qa={"task": "t_done", "profile": "x", "verdict": "pass"})
    board_of(monkeypatch, {"t_1": "done", "t_qa": "running", "t_done": "running"})
    assert versions.running_task([world.project], world.state_dir_of) == "t_qa"


def test_a_role_running_after_the_merge_counts(world, monkeypatch):
    write_run(world, "a", phase="MERGED", tasks=["t_1"], after_merge={"base": "master"}, route_wait={"role": "r", "task": "t_after"})
    board_of(monkeypatch, {"t_1": "done", "t_after": "running"})
    assert versions.running_task([world.project], world.state_dir_of) == "t_after"


def test_a_merged_run_that_owes_roles_is_live_but_an_ended_one_is_not(world, monkeypatch):
    write_run(world, "a", phase="MERGED", tasks=["t_1"], after_merge={"base": "master"})
    write_run(world, "b", phase="DECLINED", tasks=["t_2"])
    write_run(world, "c", phase="REMOVED", tasks=["t_3"])
    board_of(monkeypatch, {"t_1": "running", "t_2": "running", "t_3": "running"})
    assert versions.running_task([world.project], world.state_dir_of) == "t_1"


def test_a_board_that_cannot_be_read_is_busy_whatever_else_it_answers(world, monkeypatch):
    write_run(world, "a", phase="RUNNING", tasks=["t_1"])
    write_run(world, "b", phase="RUNNING", tasks=["t_2"])
    board_of(monkeypatch, {"t_2": "done"})          # t_1 is unknown: the answer is incomplete
    assert "not readable" in versions.running_task([world.project], world.state_dir_of)


def test_an_unreadable_run_file_is_busy(world):
    (world.state / "kanban").mkdir(parents=True)
    (world.state / "kanban" / "a.json").write_text("{not json")
    assert "not readable" in versions.running_task([world.project], world.state_dir_of)


def test_nothing_running_is_idle_for_the_board(world, monkeypatch):
    write_run(world, "a", phase="RUNNING", tasks=["t_1"])
    board_of(monkeypatch, {"t_1": "blocked"})
    assert versions.running_task([world.project], world.state_dir_of) is None


def test_old_versions_are_pruned_but_the_running_and_waiting_ones_stay(world):
    first = world.install_first()
    commits = [first]
    for number in range(5):
        world.commit("x" * (number + 5))
        commits.append(versions.install(world.clone, world.root, world.bin, "singlepane"))
        os.utime(world.root / "versions" / commits[-1], (1_000_000 + number, 1_000_000 + number))
    versions.prune(world.root)
    left = {d.name for d in (world.root / "versions").iterdir()}
    assert first in left and commits[-1] in left and len(left) <= versions.KEEP + 1


def test_the_update_setting_ships_between_runs_and_is_layered():
    assert workflow.build().update.apply == "between_runs"
    built = workflow.build(machine={"update": {"apply": "manual"}}, project={}, project_name="p")
    assert (built.update.apply, built.layer("update.apply")) == ("manual", "machine defaults")
    mixed = workflow.build(machine={"update": {"apply": "manual"}}, project={"update": {"apply": "between_runs"}}, project_name="p")
    assert (mixed.update.apply, mixed.layer("update.apply")) == ("between_runs", "project p")
    with pytest.raises(workflow.WorkflowError, match="update.apply"):
        workflow.build(project={"update": {"apply": "sometimes"}}, project_name="p")


def test_the_follow_up_of_a_merge_into_the_target_installs_the_next_version(world, tmp_path):
    world.install_first()
    project = SimpleNamespace(name="p", repo=str(world.clone), target="master", workflow=workflow.build())
    seen = []
    handlers = Handlers([project], world.state_dir_of, None, lambda text: None,
                        fast_forward=lambda repo, base: (world.commit("two!") and "updated", ""),
                        update=lambda p: seen.append((p.repo, p.workflow.update.apply)))
    handlers.follow_clone(project, {"id": "r", "ref": "SP-1", "title": "t"}, {"baseRefName": "master"}, lambda text: None)
    assert seen == [(str(world.clone), "between_runs")]


def test_a_clone_left_behind_installs_nothing(world):
    project = SimpleNamespace(name="p", repo=str(world.clone), target="master", workflow=workflow.build())
    seen, told = [], []
    handlers = Handlers([project], world.state_dir_of, None, lambda text: None,
                        fast_forward=lambda repo, base: ("left", "dirty"), update=lambda p: seen.append(p))
    handlers.follow_clone(project, {"id": "r", "ref": "SP-1", "title": "t"}, {"baseRefName": "master"}, told.append)
    assert seen == [] and len(told) == 1


# ─── the tick and `singlepane update` ─────────────────────────────────────────

def machine_of(world, apply="between_runs"):
    project = SimpleNamespace(name="p", repo=str(world.clone), workflow=workflow.build(project={"update": {"apply": apply}}, project_name="p"))
    return SimpleNamespace(projects={"p": project}, workflow=workflow.build())


@pytest.fixture
def cli_world(world, monkeypatch):
    from singlepane import cli
    monkeypatch.setattr(cli, "state_dir_of", world.state_dir_of)
    monkeypatch.setattr(versions, "default_root", lambda: world.root)
    monkeypatch.setattr(versions, "sweep_lock_path", lambda: world.sweep)
    monkeypatch.setattr(versions, "running_task", lambda projects, state_dir_of: None)
    monkeypatch.setattr(cli.pathinstall, "user_bin", lambda: world.bin)
    monkeypatch.setattr(cli.pathinstall, "site_dirs", lambda: (world.root / "site", world.root / "stale"))
    return cli, world


def test_the_tick_switches_a_waiting_version_when_idle_and_not_before(cli_world):
    cli, world = cli_world
    old = world.install_first()
    with events.hold(world.state, "card:p#1"):
        new = world.merge()
        assert cli.update_pass(machine_of(world)) is None and world.runs_from() == old
    assert cli.update_pass(machine_of(world)) == new and world.runs_from() == new


def test_the_tick_does_not_wait_for_its_own_lock(cli_world):
    cli, world = cli_world
    old = world.install_first()
    with events.hold(world.state, "card:p#1"):
        new = world.merge()
    descriptor = os.open(world.sweep, os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        assert cli.update_pass(machine_of(world)) is None and world.runs_from() == old       # a lock of another process
        assert cli.update_pass(machine_of(world), lock_fd=descriptor) == new
    finally:
        os.close(descriptor)


def test_the_tick_of_a_manual_project_never_switches(cli_world):
    cli, world = cli_world
    old = world.install_first()
    world.merge(apply="manual")
    assert cli.update_pass(machine_of(world, "manual")) is None and world.runs_from() == old


class Reached(Exception):
    pass


class Replaced(BaseException):
    """What `os.execve` never returns, not caught by a pass's `except Exception`."""


def test_run_tick_runs_the_update_pass_first(cli_world, monkeypatch):
    cli, world = cli_world
    passes = []
    monkeypatch.setattr(cli, "update_pass", lambda machine, lock_fd=None: passes.append(lock_fd))

    def stop(*args, **kwargs):
        raise Reached
    monkeypatch.setattr(cli.workers, "reconcile", stop)         # the first thing after the pass, outside its error handling
    with pytest.raises(Reached):
        cli.run_tick(machine_of(world), lambda text: None, False, world.root / "mode.json", lock_fd=77)
    assert passes == [77]


def test_a_tick_that_switched_starts_over_from_the_command(cli_world, monkeypatch):
    cli, world = cli_world
    world.install_first()
    running = versions.current(world.root)
    world.merge(apply="manual")         # installed, waiting: the tick's own update pass switches
    monkeypatch.setattr(versions, "own_version", lambda root=None: running)       # this process runs the replaced version
    monkeypatch.setattr(cli, "invoked_with", ["--config", "/m.toml", "tick", "--lock-fd", "9"])
    calls = []
    monkeypatch.setattr(cli.os, "execve", lambda path, argv, env: calls.append((path, argv)) or (_ for _ in ()).throw(Reached()))
    monkeypatch.setattr(cli.os, "set_inheritable", lambda fd, flag: None)
    monkeypatch.setattr(cli.workers, "reconcile", lambda *a, **k: pytest.fail("the old code went on"))
    with pytest.raises(Reached):
        cli.run_tick(machine_of(world), lambda text: None, False, world.root / "mode.json", lock_fd=9)
    link = str(world.bin / "singlepane")
    assert calls == [(link, [link, "--config", "/m.toml", "tick", "--lock-fd", "9"])]


def test_a_reconcile_that_took_its_own_lock_passes_that_lock_on_when_it_switches(cli_world, monkeypatch, tmp_path):
    cli, world = cli_world
    world.install_first()
    running = versions.current(world.root)
    world.merge(apply="manual")
    monkeypatch.setattr(versions, "own_version", lambda root=None: running)
    monkeypatch.setattr(cli, "_sweep_lock_path", lambda: tmp_path / "locks" / "sweep.lock")
    monkeypatch.setattr(cli, "invoked_with", ["--config", "/m.toml", "reconcile"])       # no --lock-fd: the pass opens the lock itself
    calls = []
    monkeypatch.setattr(cli.os, "execve", lambda path, argv, env: calls.append(argv) or (_ for _ in ()).throw(Replaced()))
    monkeypatch.setattr(cli.workers, "reconcile", lambda *a, **k: pytest.fail("the old code went on"))
    monkeypatch.setattr(cli, "notifier", lambda machine: (lambda text: None))
    monkeypatch.setattr(cli.alarms, "report", lambda text: pytest.fail(text))
    with pytest.raises(Replaced):
        cli.run_reconcile(machine_of(world), "/m.toml")
    argv = calls[0]
    fd = int(argv[argv.index("--lock-fd") + 1])
    assert argv[argv.index("--config") + 1] == "/m.toml" and os.get_inheritable(fd)
    # the lock is the one the pass holds: a second open file description cannot take it
    import fcntl
    other = os.open(str(tmp_path / "locks" / "sweep.lock"), os.O_WRONLY)
    with pytest.raises(BlockingIOError):
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.close(other)
    # and the new process, given that fd, takes it again instead of reporting a running pass
    monkeypatch.setattr(cli, "run_tick", lambda *a, **k: 0)
    assert cli.run_reconcile(machine_of(world), "/m.toml", lock_fd=fd) == 0


def test_a_tick_that_switched_nothing_goes_on_in_the_same_process(cli_world, monkeypatch):
    cli, world = cli_world
    world.install_first()
    monkeypatch.setattr(versions, "own_version", lambda root=None: versions.current(world.root))
    monkeypatch.setattr(cli.os, "execve", lambda *a: pytest.fail("started over with nothing switched"))
    monkeypatch.setattr(cli.workers, "reconcile", lambda *a, **k: (_ for _ in ()).throw(Reached()))
    with pytest.raises(Reached):
        cli.run_tick(machine_of(world), lambda text: None, False, world.root / "mode.json", lock_fd=9)


def test_a_dry_run_tick_does_not_switch(cli_world, monkeypatch):
    cli, world = cli_world
    passes = []
    monkeypatch.setattr(cli, "update_pass", lambda machine, lock_fd=None: passes.append(lock_fd))

    def stop(*args, **kwargs):
        raise Reached
    monkeypatch.setattr(cli.modes, "load", stop)                # what the dry run reaches right after the skipped block
    with pytest.raises(Reached):
        cli.run_tick(machine_of(world), lambda text: None, True, world.root / "mode.json", lock_fd=78)
    assert passes == []


def test_update_installs_switches_the_first_time_and_keeps_the_command_afterwards(cli_world, capsys):
    cli, world = cli_world
    args = SimpleNamespace(clone=str(world.clone), switch=False)
    machine = machine_of(world)
    first = git(world.clone, "rev-parse", "HEAD")
    assert cli.run_update(args, machine) == 0 and world.runs_from() == first
    with events.hold(world.state, "busy"):
        world.commit("a later commit")
        later = git(world.clone, "rev-parse", "HEAD")
        assert cli.run_update(args, machine) == 0
        assert world.runs_from() == first and versions.pending(world.root) == later
        assert "busy" in capsys.readouterr().out
    assert cli.run_update(SimpleNamespace(clone=str(world.clone), switch=True), machine) == 0 and world.runs_from() == later


def test_update_of_a_manual_project_switches_only_with_the_flag(cli_world):
    cli, world = cli_world
    machine = machine_of(world, "manual")
    first = git(world.clone, "rev-parse", "HEAD")
    cli.run_update(SimpleNamespace(clone=str(world.clone), switch=False), machine)
    world.commit("a later commit")
    later = git(world.clone, "rev-parse", "HEAD")
    cli.run_update(SimpleNamespace(clone=str(world.clone), switch=False), machine)
    assert world.runs_from() == first
    cli.run_update(SimpleNamespace(clone=str(world.clone), switch=True), machine)
    assert world.runs_from() == later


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


BUILD = ("from singlepane.ports.registry import Registry; found = Registry().build('tracker', {'adapter': 'real', 'option': 7}, None); "
         "print(type(found).__module__, found.settings, found.answer)")


def test_a_version_keeps_the_adapter_and_its_dependency_installed_in_the_python_that_installed_it(adapter_python, tmp_path):
    commit = versions.install(REPO, tmp_path / "share", tmp_path / "bin", "singlepane", python=str(adapter_python))
    done = run_in_version(tmp_path / "share", commit, BUILD, tmp_path)
    assert (done.returncode, done.stdout.strip()) == (0, "real_adapter {'option': 7} 42"), done.stderr


def test_the_adapter_survives_the_switch_to_the_next_version(adapter_python, tmp_path):
    root, bin_dir = tmp_path / "share", tmp_path / "bin"
    first = versions.install(REPO, root, bin_dir, "singlepane", python=str(adapter_python))
    versions.switch(root, first, bin_dir, "singlepane")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(REPO), str(clone)], check=True, capture_output=True)
    git(clone, "commit", "-q", "--allow-empty", "-m", "next")
    # the installing python is now a version of singlepane itself: it passes on the sites its first install recorded
    installed = root / "current" / "venv" / "bin" / "python"
    second = versions.install(clone, root, bin_dir, "singlepane", python=str(installed))
    versions.switch(root, second, bin_dir, "singlepane")
    assert second != first
    done = run_in_version(root, second, BUILD, tmp_path)
    assert (done.returncode, done.stdout.strip()) == (0, "real_adapter {'option': 7} 42"), done.stderr


def test_a_version_without_those_directories_does_not_find_the_adapter(adapter_python, tmp_path):
    commit = versions.install(REPO, tmp_path / "share", tmp_path / "bin", "singlepane", python=str(adapter_python), sites=[])
    done = run_in_version(tmp_path / "share", commit, BUILD, tmp_path)
    assert done.returncode != 0 and "unknown adapter" in done.stderr


def test_the_sites_default_to_those_of_the_installing_python_and_are_recorded(world):
    import importlib.util
    commit = versions.install(world.clone, world.root, world.bin, "singlepane")
    recorded = versions.layout(world.root)["sites"]
    assert recorded and str(Path(importlib.util.find_spec("pytest").origin).parent.parent) in recorded
    pth = next((world.root / "versions" / commit / "venv").glob("lib/python*/site-packages/singlepane-adapters.pth")).read_text()
    assert all(site in pth for site in recorded)


def test_a_python_that_is_an_installed_version_passes_on_the_recorded_sites(world, monkeypatch):
    world.install_first()
    events.write_atomic(versions.layout_file(world.root), __import__("json").dumps(
        {**versions.layout(world.root), "sites": ["/recorded/site"]}))
    python = world.root / "current" / "venv" / "bin" / "python"
    assert versions.adapter_sites(str(python), world.root) == ["/recorded/site"]


# ─── no process starts between the check and the switch ──────────────────────

CHILD = "import sys; from singlepane.core import versions; versions.enter_activity(sys.argv[1]); print('entered', flush=True)"


def child(path, tmp_path):
    return subprocess.Popen([sys.executable, "-c", CHILD, str(path)], stdout=subprocess.PIPE, text=True, cwd=tmp_path,
                            env={**os.environ, "PYTHONPATH": str(REPO)})


def test_a_process_that_works_blocks_the_switch_and_a_released_one_does_not(world, tmp_path):
    lock = tmp_path / "activity.lock"
    fd = versions.enter_activity(lock)
    try:
        other = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(other, fcntl.LOCK_SH)               # a second working process
            versions.leave_activity()
            with versions.exclusive(lock) as quiet:
                assert quiet is False
        finally:
            os.close(other)
    finally:
        versions.leave_activity()
    with versions.exclusive(lock) as quiet:
        assert quiet is True


def test_the_own_hold_is_given_up_for_the_switch_and_taken_again(tmp_path):
    lock = tmp_path / "activity.lock"
    versions.enter_activity(lock)
    try:
        with versions.exclusive() as quiet:
            assert quiet is True
        probe = os.open(lock, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)       # the shared hold is back
        finally:
            os.close(probe)
    finally:
        versions.leave_activity()


def test_a_process_that_starts_during_the_check_waits_for_the_switch(world, tmp_path):
    old = world.install_first()
    new = world.merge(apply="manual")
    started = []

    def busy_check():
        started.append(child(tmp_path / "activity.lock", tmp_path))     # an `events run` starts while the check runs
        time.sleep(1.0)
        assert started[0].poll() is None, "it entered while the switch held the lock"
        return None
    assert versions.apply_pending([world.project], world.state_dir_of, "between_runs", root=world.root,
                                  sweep_lock=world.sweep, running=busy_check) == new
    out, _ = started[0].communicate(timeout=20)
    assert out.strip() == "entered" and world.runs_from() == new and old != new


def test_a_process_that_works_keeps_a_switch_from_starting(world, tmp_path):
    old = world.install_first()
    world.merge(apply="manual")
    other = child(tmp_path / "activity.lock", tmp_path)
    try:
        assert other.stdout.readline().strip() == "entered"             # it holds the shared lock now
        assert world.tick() is None and world.runs_from() == old
    finally:
        other.communicate(timeout=20)
    assert world.tick() is not None


# ─── what starts a process starts the installed command ──────────────────────

def test_the_command_to_start_is_the_installed_one_or_this_python(world):
    assert versions.command_argv(world.root) == [sys.executable, "-m", "singlepane"]
    world.install_first()
    assert versions.command_argv(world.root) == [str(world.bin / "singlepane")]


def test_a_child_does_not_inherit_the_path_of_the_version_that_starts_it(world):
    old = world.install_first()
    env = {"PATH": "/bin", "PYTHONPATH": f"{world.root / 'versions' / old / 'src'}{os.pathsep}/elsewhere"}
    assert versions.child_env(env, world.root) == {"PATH": "/bin", "PYTHONPATH": "/elsewhere"}
    assert "PYTHONPATH" not in versions.child_env({"PYTHONPATH": str(world.root / "versions" / old / "src")}, world.root)


def test_the_command_started_after_a_switch_runs_the_new_version(world):
    old = world.install_first()
    new = world.merge(apply="manual")
    versions.switch(world.root, new, world.bin, "singlepane")
    env = versions.child_env({**os.environ, "PYTHONPATH": str(world.root / "versions" / old / "src")}, world.root)
    done = subprocess.run(versions.command_argv(world.root), capture_output=True, text=True, cwd=world.root, env=env)
    assert done.stdout.strip() == "version 4"


@pytest.fixture
def installed(cli_world):
    cli, world = cli_world
    world.install_first()
    return cli, world


def test_the_inbox_runner_the_tick_and_the_hooks_start_the_installed_command(installed, monkeypatch, tmp_path):
    cli, world = installed
    link = str(world.bin / "singlepane")
    assert cli.events_argv("/m.toml") == [link, "--config", "/m.toml", "events", "run"]
    started = []

    class Fake:
        def __init__(self, argv, **kwargs):
            started.append((argv, kwargs))
            self.stdin = SimpleNamespace(write=lambda text: None, close=lambda: None)
    monkeypatch.setattr(cli.subprocess, "Popen", Fake)
    monkeypatch.setenv("PYTHONPATH", str(world.root / "versions" / "old" / "src"))
    cli._record_review_round("{}")
    assert started[0][0] == [link, "hook", "review-round"] and "PYTHONPATH" not in started[0][1]["env"]
    started.clear()
    monkeypatch.setenv("HARNESS_SWEEP_LOCK", str(tmp_path / "sweep.lock"))
    monkeypatch.delenv("HARNESS_SWEEP", raising=False)
    monkeypatch.setattr(cli, "_sweep_log_path", lambda: tmp_path / "log")
    monkeypatch.setattr(cli, "_record_review_round", lambda text: None)
    monkeypatch.setattr(cli, "append_board_done", lambda text, machine: None)
    monkeypatch.setattr(cli.sys, "stdin", __import__("io").StringIO(""))
    assert cli.run_board_done() == 0
    argv, kwargs = started[0]
    assert argv[:2] == [link, "tick"] and "PYTHONPATH" not in kwargs["env"]


def test_a_process_that_started_from_a_replaced_version_starts_over_from_the_command(installed, monkeypatch):
    cli, world = installed
    old = versions.current(world.root)
    new = world.merge(apply="manual")
    versions.switch(world.root, new, world.bin, "singlepane")
    monkeypatch.setattr(versions, "own_version", lambda root=None: old)
    monkeypatch.setenv("PYTHONPATH", str(world.root / "versions" / old / "src"))
    calls = []
    monkeypatch.setattr(cli.os, "execve", lambda path, argv, env: calls.append((path, argv, env)))
    monkeypatch.setattr(cli.os, "set_inheritable", lambda fd, flag: calls.append(("inheritable", fd, flag)))
    cli.work_under_current_version(["--config", "/m.toml", "tick", "--lock-fd", "9"], 9)
    assert calls[0] == ("inheritable", 9, True)
    path, argv, env = calls[1]
    assert (path, argv) == (str(world.bin / "singlepane"), [str(world.bin / "singlepane"), "--config", "/m.toml", "tick", "--lock-fd", "9"])
    assert "PYTHONPATH" not in env and not versions._shared


def test_a_process_on_the_current_version_goes_on_holding_the_activity_lock(installed, monkeypatch):
    cli, world = installed
    monkeypatch.setattr(versions, "own_version", lambda root=None: versions.current(world.root))
    monkeypatch.setattr(cli.os, "execve", lambda *a: pytest.fail("started over although it runs the current version"))
    try:
        cli.work_under_current_version(["tick"], None)
        assert versions._shared
    finally:
        versions.leave_activity()


def test_the_tick_the_reconcile_and_events_run_take_the_activity_lock_first_and_the_rest_do_not(installed, monkeypatch):
    cli, world = installed
    taken = []
    monkeypatch.setattr(cli, "work_under_current_version", lambda argv, lock_fd=None: taken.append((argv, lock_fd)))
    monkeypatch.setattr(cli.config, "load", lambda path: (_ for _ in ()).throw(Reached()))
    for argv in (["tick"], ["tick", "--lock-fd", "5"], ["reconcile"], ["events", "run"]):
        with pytest.raises(Reached):
            cli.run(argv)
    for argv in (["tick", "--dry-run"], ["events", "list"], ["doctor"]):
        with pytest.raises(Reached):
            cli.run(argv)
    assert taken == [(["tick"], None), (["tick", "--lock-fd", "5"], 5), (["reconcile"], None), (["events", "run"], None)]


def test_a_tick_from_an_installed_version_does_not_restart_when_the_clone_moves(monkeypatch):
    from singlepane import cli
    monkeypatch.setattr(cli, "own_repo", lambda machine: "/the/clone")
    monkeypatch.setattr(versions, "own_version", lambda root=None: None)
    assert cli.own_checkout(None) == "/the/clone"
    monkeypatch.setattr(versions, "own_version", lambda root=None: "abc")
    assert cli.own_checkout(None) is None


# ─── a real tracker adapter and a real start over ───────────────────────────

def adapter_package():
    """(package folder, tracker kind) of an external tracker adapter, or None. `SINGLEPANE_ADAPTER_SRC` (the package folder) and
    `SINGLEPANE_ADAPTER_KIND` name it; else a checkout `singlepane-<kind>` beside this repository holding `singlepane_<kind>`."""
    named, kind = os.environ.get("SINGLEPANE_ADAPTER_SRC"), os.environ.get("SINGLEPANE_ADAPTER_KIND")
    if named and kind:
        path = Path(named)
        return (path, kind) if (path / "__init__.py").is_file() else None
    for base in REPO.parents[:3]:
        for checkout in sorted(base.glob("singlepane-*")):
            kind = checkout.name.removeprefix("singlepane-")
            if (checkout / f"singlepane_{kind}" / "__init__.py").is_file():
                return checkout / f"singlepane_{kind}", kind
    return None


ADAPTER_BUILD = (
    "import sys, json; from pathlib import Path; from types import SimpleNamespace; import singlepane\n"
    "from singlepane.ports import tracker\n"
    "tracker.load_plugins([sys.argv[1]])\n"
    "Path(sys.argv[2]).write_text('key')\n"
    "found = tracker.build(SimpleNamespace(name='p', tracker=sys.argv[3], token_file=sys.argv[2], project_id='x', api='http://127.0.0.1:1', tracker_public=False))\n"
    "print(json.dumps([type(found).__name__, type(found).__module__, singlepane.__file__, found.project_id]))\n")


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
    first = versions.install(REPO, root, bin_dir, "singlepane")
    versions.switch(root, first, bin_dir, "singlepane")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(REPO), str(clone)], check=True, capture_output=True)
    git(clone, "commit", "-q", "--allow-empty", "-m", "next")
    second = versions.install(clone, root, bin_dir, "singlepane", python=str(root / "current" / "venv" / "bin" / "python"))
    assert second != first
    return root, bin_dir, first, second


def test_a_real_tracker_adapter_is_built_by_the_installed_version_and_by_the_next_one_after_the_switch(tmp_path):
    found = adapter_package()
    if found is None:
        pytest.skip("no adapter package here: put a `singlepane-<kind>` checkout beside this repository, or set SINGLEPANE_ADAPTER_SRC and SINGLEPANE_ADAPTER_KIND")
    package, kind = found
    root, bin_dir, first, second = install_two_versions(tmp_path)
    for commit in (first, second):
        if commit == second:
            versions.switch(root, second, bin_dir, "singlepane")
        name, module, where, project_id = build_adapter_in(root, commit, tmp_path, package, kind)
        assert (name, module.split(".")[0], project_id) == (kind.capitalize(), package.name, "x")
        assert where.startswith(str(root / "versions" / commit))


TRACE_PLUGIN = (
    "import os, sys\n"
    "import singlepane\n"
    "with open(os.environ['TRACE_FILE'], 'a') as trace:\n"
    "    trace.write(f'{os.getpid()} {singlepane.__file__} {\" \".join(sys.argv[1:])}\\n')\n")


def test_a_real_reconcile_switches_and_the_new_version_goes_on_with_the_same_process_lock_and_config(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    root, bin_dir, first, second = install_two_versions(tmp_path, root=home / ".local" / "share" / "singlepane")     # where the command looks
    config_repo = tmp_path / "config"
    (config_repo / "projects").mkdir(parents=True)
    (config_repo / "harness.toml").write_text("")
    (tmp_path / "trace.py").write_text(TRACE_PLUGIN)
    machine = tmp_path / "machine.toml"
    machine.write_text(f'config_repo = "{config_repo}"\ntrackers = ["{tmp_path / "trace.py"}"]\n[pools.c]\nclient = "claude"\n')
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TRACE_FILE": str(tmp_path / "trace"), "HARNESS_SWEEP_LOCK": str(tmp_path / "locks" / "sweep.lock"),
           "HARNESS_SWEEP_LOG": str(tmp_path / "sweep.log")}
    done = subprocess.run([str(bin_dir / "singlepane"), "--config", str(machine), "reconcile"], capture_output=True, text=True, cwd=tmp_path,
                          env=env, timeout=120)
    assert "reconcile crashed" not in done.stdout + done.stderr, done.stdout + done.stderr       # the new version ran the pass
    lines = [line.split(" ", 2) for line in (tmp_path / "trace").read_text().splitlines()]
    # the plugin the machine file lists ran twice, in one process: under the old version, then under the new one
    assert len(lines) == 2 and lines[0][0] == lines[1][0], done.stdout + done.stderr
    assert lines[0][1].startswith(str(root / "versions" / first)) and lines[1][1].startswith(str(root / "versions" / second))
    assert all(f"--config {machine}" in line[2] and "reconcile" in line[2] for line in lines)
    assert f"now runs version {second[:12]}" in done.stdout and "already running" not in done.stdout
    assert versions.current(root) == second
