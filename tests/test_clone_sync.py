"""The clone of a merged PR's repository follows `origin/<target>` without touching work in progress."""
import subprocess

import pytest

from singlepane.core import clone_sync

ID = ["-c", "user.name=t", "-c", "user.email=t@example.test"]


def git(cwd, *args):
    return subprocess.run(["git", *ID, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def clones(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "master", str(origin))
    clone, other = tmp_path / "clone", tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    (clone / "x.py").write_text("x = 1\n")
    git(clone, "add", "x.py")
    git(clone, "commit", "-q", "-m", "base")
    git(clone, "push", "-q", "origin", "master")
    git(tmp_path, "clone", "-q", str(origin), str(other))
    (other / "x.py").write_text("x = 2\n")
    git(other, "commit", "-q", "-am", "merged elsewhere")
    git(other, "push", "-q", "origin", "master")
    return clone, other


def test_a_clean_clone_on_the_target_is_fast_forwarded(clones):
    clone, other = clones
    assert clone_sync.fast_forward(clone, "master") == ("updated", "")
    assert git(clone, "rev-parse", "HEAD") == git(other, "rev-parse", "HEAD")


def test_a_clone_that_is_up_to_date_is_current(clones):
    clone, _ = clones
    clone_sync.fast_forward(clone, "master")
    assert clone_sync.fast_forward(clone, "master") == ("current", "")


def test_a_dirty_tree_is_left_alone(clones):
    clone, other = clones
    before = git(clone, "rev-parse", "HEAD")
    (clone / "y.py").write_text("work\n")
    state, why = clone_sync.fast_forward(clone, "master")
    assert (state, "uncommitted" in why) == ("left", True)
    assert git(clone, "rev-parse", "HEAD") == before and (clone / "y.py").read_text() == "work\n"


def test_another_checked_out_branch_is_left_alone(clones):
    clone, _ = clones
    git(clone, "checkout", "-q", "-b", "feat/a")
    before = git(clone, "rev-parse", "master")
    state, why = clone_sync.fast_forward(clone, "master")
    assert (state, "feat/a" in why) == ("left", True)
    assert git(clone, "rev-parse", "master") == before


def test_a_detached_head_is_left_alone(clones):
    clone, _ = clones
    git(clone, "checkout", "-q", "--detach")
    assert clone_sync.fast_forward(clone, "master")[0] == "left"


def test_a_local_branch_that_diverged_is_left_alone(clones):
    clone, _ = clones
    (clone / "z.py").write_text("local\n")
    git(clone, "add", "z.py")
    git(clone, "commit", "-q", "-m", "local only")
    before = git(clone, "rev-parse", "HEAD")
    state, why = clone_sync.fast_forward(clone, "master")
    assert (state, "fast-forward" in why) == ("left", True)
    assert git(clone, "rev-parse", "HEAD") == before


def test_an_unreachable_remote_is_left_alone(clones):
    clone, _ = clones
    git(clone, "remote", "set-url", "origin", "/nonexistent")
    assert clone_sync.fast_forward(clone, "master")[0] == "left"
