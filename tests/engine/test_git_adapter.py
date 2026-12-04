"""The engine's git adapter on temporary repositories (a bare `origin` and a clone); nothing leaves the temp directory."""
import subprocess
from pathlib import Path

import pytest

from singlepane.engine import ports
from singlepane.engine.adapters.git import GitAdapter

TASK = ports.Task(number=161, title="Engine git adapter", state="open", status="ready")


def run(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(cwd, name, text="x\n"):
    (Path(cwd) / name).write_text(text)
    run(cwd, "add", name)
    run(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", f"add {name}")


@pytest.fixture
def world(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "master", str(origin)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    run(repo, "checkout", "-b", "master")
    commit(repo, "a.txt", "one\n")
    run(repo, "push", "origin", "master")
    git = GitAdapter(repo, base="master", root=tmp_path / "work")
    return repo, origin, git


def move_base(repo, name, text="y\n"):
    commit(repo, name, text)
    run(repo, "push", "origin", "master")


def test_prepare_makes_worktree_on_task_branch_and_is_repeatable(world):
    repo, origin, git = world
    folder = git.prepare(TASK)
    assert Path(folder).is_dir()
    assert run(folder, "branch", "--show-current") == git.branch(TASK) == "feat/sp-161/engine-git-adapter"
    assert git.prepare(TASK) == folder


def test_base_moved_twice_is_merged_twice_without_agent(world):
    repo, origin, git = world
    folder = git.prepare(TASK)
    commit(folder, "mine.txt")
    branch = git.branch(TASK)
    assert git.base_ahead(branch) == 0
    move_base(repo, "b1.txt")
    assert git.base_ahead(branch) == 1
    assert git.merge_base(folder) == "merged"
    move_base(repo, "b2.txt")
    assert git.base_ahead(branch) == 1
    assert git.merge_base(folder) == "merged"
    assert git.base_ahead(branch) == 0
    assert (Path(folder) / "b1.txt").exists() and (Path(folder) / "b2.txt").exists()
    assert git.merge_base(folder) == "merged"          # nothing to merge: still merged


def test_conflicting_change_is_conflict_and_stays_for_the_agent(world):
    repo, origin, git = world
    folder = git.prepare(TASK)
    commit(folder, "a.txt", "mine\n")
    move_base(repo, "a.txt", "theirs\n")
    assert git.merge_base(folder) == "conflict"
    assert git.conflict(git.branch(TASK)) is True
    assert git.merge_base(folder) == "conflict"        # still unresolved
    (Path(folder) / "a.txt").write_text("resolved\n")
    run(folder, "add", "a.txt")
    run(folder, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--no-edit")
    assert git.conflict(git.branch(TASK)) is False
    assert git.merge_base(folder) == "merged"


def test_push_with_expected_remote_head(world):
    repo, origin, git = world
    folder = git.prepare(TASK)
    commit(folder, "mine.txt")
    assert git.push(folder, None) is True              # new remote branch
    first = run(folder, "rev-parse", "HEAD")
    assert run(origin, "rev-parse", git.branch(TASK)) == first
    commit(folder, "more.txt")
    assert git.push(folder, first) is True
    assert run(origin, "rev-parse", git.branch(TASK)) == run(folder, "rev-parse", "HEAD")


def test_push_refused_when_remote_head_changed(world, tmp_path):
    repo, origin, git = world
    folder = git.prepare(TASK)
    commit(folder, "mine.txt")
    git.push(folder, None)
    first = run(folder, "rev-parse", "HEAD")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-b", git.branch(TASK), str(origin), str(other)], check=True, capture_output=True)
    commit(other, "theirs.txt")
    run(other, "push", "origin", git.branch(TASK))
    moved = run(origin, "rev-parse", git.branch(TASK))
    commit(folder, "more.txt")
    with pytest.raises(ports.RemoteMoved):
        git.push(folder, first)
    with pytest.raises(ports.RemoteMoved):
        git.push(folder, None)
    assert run(origin, "rev-parse", git.branch(TASK)) == moved


def test_cleanup_removes_worktree_and_branch(world):
    repo, origin, git = world
    folder = git.prepare(TASK)
    commit(folder, "mine.txt")
    git.cleanup(TASK)
    assert not Path(folder).exists()
    assert git.branch(TASK) not in run(repo, "branch", "--list")
    git.cleanup(TASK)                                   # repeatable


def test_facts_carry_base_ahead_and_conflict(world):
    repo, origin, git = world

    class Tracker:
        def task(self, number): return TASK

    class Host:
        def pr_for_branch(self, branch): return None
        def branch_head(self, branch): return "abc"
        def checks(self, head): return "none"
        def default_branch(self): return "master"

    folder = git.prepare(TASK)
    commit(folder, "a.txt", "mine\n")
    move_base(repo, "a.txt", "theirs\n")
    facts = ports.read_facts(Tracker(), Host(), 161, git.branch(TASK), git=git)
    assert (facts.base_ahead, facts.conflict) == (1, False)
    git.merge_base(folder)
    facts = ports.read_facts(Tracker(), Host(), 161, git.branch(TASK), git=git)
    assert facts.conflict is True
    assert ports.read_facts(Tracker(), Host(), 161, None, git=git).base_ahead == 0
