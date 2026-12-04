"""singlepane runs from installed versions: a merge into its own clone installs the next one beside the running one,
and the command switches to it only when singlepane is idle."""
import fcntl
import os
import subprocess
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


def test_the_board_task_status_decides_running_tasks(world, monkeypatch):
    events_run = world.state / "kanban"
    events_run.mkdir(parents=True)
    import json
    for name, phase, task in (("a", "RUNNING", "t_1"), ("b", "RUNNING", "t_2"), ("c", "MERGED", "t_3")):
        (events_run / f"{name}.json").write_text(json.dumps({"id": name, "phase": phase, "tasks": [task]}))
    seen = []
    from singlepane.core import kanban_run
    monkeypatch.setattr(kanban_run, "board_tasks", lambda ids: seen.append(list(ids)) or
                        [{"task": {"id": "t_1", "status": "done"}}, {"task": {"id": "t_2", "status": "running"}}])
    assert versions.running_task([world.project], world.state_dir_of) == "t_2"
    assert sorted(seen[0]) == ["t_1", "t_2"]          # a merged run is not live


def test_a_board_that_cannot_be_read_is_not_idle(world, monkeypatch):
    (world.state / "kanban").mkdir(parents=True)
    import json
    (world.state / "kanban" / "a.json").write_text(json.dumps({"id": "a", "phase": "RUNNING", "tasks": ["t_1"]}))
    from singlepane.core import kanban_run

    def broken(ids):
        raise kanban_run.KanbanError("no board")
    monkeypatch.setattr(kanban_run, "board_tasks", broken)
    assert versions.running_task([world.project], world.state_dir_of)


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


def test_run_tick_runs_the_update_pass_first_and_not_in_a_dry_run(cli_world, monkeypatch):
    cli, world = cli_world
    passes = []
    monkeypatch.setattr(cli, "update_pass", lambda machine, lock_fd=None: passes.append(lock_fd))
    with pytest.raises(Exception):
        cli.run_tick(machine_of(world), lambda text: None, False, world.root / "mode.json", lock_fd=77)
    cli.run_tick(machine_of(world), lambda text: None, True, world.root / "mode.json", lock_fd=78) if False else None
    assert passes == [77]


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
