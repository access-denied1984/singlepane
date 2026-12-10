"""The engine's git adapter on temporary repositories (a bare `origin` and a clone); nothing leaves the temp directory."""
from vataga import shipped
import subprocess
from pathlib import Path

import pytest

from tests.engine.numbered import Numbered
from vataga.engine import ports
from vataga.engine.adapters.git import GitAdapter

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
    git = GitAdapter(repo, "master", tmp_path / "work", "origin", "feat/sp-{number}/{slug}", "sp-{number}")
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


def test_base_ahead_of_a_branch_that_does_not_exist_yet_is_zero(world):
    repo, origin, git = world
    assert git.base_ahead(git.branch(TASK)) == 0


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

    class Tracker(Numbered):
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


# ---- the adapter is built from the repository settings

def load(tmp_path, monkeypatch, engine, machine=""):
    from vataga.engine import settings
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(machine + engine.replace("[repositories.demo]\n", ""))   # the machine layer
    return settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)


def test_connect_reads_path_base_root_templates_and_remote_from_settings(world, tmp_path, monkeypatch):
    from vataga.engine.adapters import git as git_module
    repo = world[0]
    loaded = load(tmp_path, monkeypatch,
                  '[repositories.demo]\nbase = "master"\nbranch = "work/{number}-{slug}"\nfolder = "t{number}"\n'
                  'remote = "origin"\n',
                  f'[repositories.demo]\npath = "{repo}"\nworktrees = "{tmp_path / "trees"}"\n')
    git = git_module.connect(loaded, "demo")
    assert git.repo == repo and git.base == "master" and git.remote == "origin"
    assert git.branch(TASK) == "work/161-engine-git-adapter"
    assert git.folder(TASK) == tmp_path / "trees" / "t161"
    assert Path(git.prepare(TASK)) == tmp_path / "trees" / "t161"


def test_connect_defaults_are_the_shipped_values_and_a_base_is_not_asked_of_the_code_host(world, tmp_path, monkeypatch):
    from vataga.engine.adapters import git as git_module
    repo = world[0]
    loaded = load(tmp_path, monkeypatch, "", f'[repositories.demo]\npath = "{repo}"\n')

    class Host:
        def default_branch(self): raise AssertionError("asked")

    git = git_module.connect(loaded, "demo", Host())
    assert git.base is None and git.remote == "origin"
    assert git.branch(TASK) == "feat/sp-161/engine-git-adapter"
    assert git.folder(TASK) == repo.parent / "repo-worktrees" / "sp-161"


def test_connect_without_a_base_has_none_and_asks_no_host(world, tmp_path, monkeypatch):
    """The target is resolved per task by `targets` and journalled; the adapter holds no guess of it."""
    from vataga.engine.adapters import git as git_module
    loaded = load(tmp_path, monkeypatch, "", f'[repositories.demo]\npath = "{world[0]}"\n')
    assert git_module.connect(loaded, "demo").base is None


@pytest.mark.parametrize("key,value", [
    ("branch", "work/{slug}"), ("branch", "work/{number}-{id}"), ("branch", "work/{number"),
    ("folder", "shared"), ("folder", "t{number}-{slug}"), ("folder", "{id}-{number}")])
def test_a_bad_template_is_a_settings_error_naming_the_key(tmp_path, monkeypatch, key, value):
    from vataga.engine import settings
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[repositories.demo]\n{key} = "{value}"\n')
    with pytest.raises(settings.SettingsError, match=f"repositories.demo.{key}"):
        settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)


def test_a_bad_shipped_style_template_is_refused_in_the_repository_defaults_too(tmp_path, monkeypatch):
    from vataga.engine import settings
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text('[repository_defaults]\nfolder = "same"\n')
    with pytest.raises(settings.SettingsError, match="repository_defaults.folder"):
        settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)


def test_the_shipped_settings_alone_give_the_shipped_rules(world, tmp_path, monkeypatch):
    from vataga.engine import settings
    from vataga.engine.adapters import github as github_module, git as git_module
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[repositories.demo]\npath = "{world[0]}"\nbase = "master"\n'
                                          'tracker = "github:o/n"\n')
    loaded = settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)
    git = git_module.connect(loaded, "demo")
    assert git.branch(TASK) == "feat/sp-161/engine-git-adapter"
    assert git.folder(TASK).name == "sp-161" and git.remote == "origin"
    tracker, host = github_module.connect(loaded, "demo")
    assert tracker.prefix == "status/" and host.merge_method == "merge"
    assert loaded.layer("repository_defaults.remote") == "shipped"


def test_no_constant_of_the_shipped_rules_is_left_in_the_adapters():
    from vataga.engine.adapters import github as github_module, git as git_module
    for module, names in ((git_module, ("BRANCH", "FOLDER", "REMOTE")), (github_module, ("STATUS_PREFIX", "MERGE_METHOD"))):
        assert not [n for n in names if hasattr(module, n)]


def test_a_stacked_task_starts_from_its_blockers_branch_and_counts_and_merges_that_base(world):
    repo, origin, git = world
    blocker = ports.Task(number=160, title="Blocker", state="open", status="ready")
    folder = git.prepare(blocker)
    commit(folder, "first.txt")
    run(folder, "push", "origin", f"HEAD:refs/heads/{git.branch(blocker)}")
    mine = git.prepare(TASK, git.branch(blocker))
    assert (Path(mine) / "first.txt").exists()                      # branched from the blocker's branch, not master
    commit(mine, "second.txt")
    assert git.base_ahead(git.branch(TASK), git.branch(blocker)) == 0
    commit(folder, "more.txt")
    run(folder, "push", "origin", f"HEAD:refs/heads/{git.branch(blocker)}")
    assert git.base_ahead(git.branch(TASK), git.branch(blocker)) == 1
    assert git.merge_base(mine, git.branch(blocker)) == "merged" and (Path(mine) / "more.txt").exists()


def test_worktree_makes_one_folder_per_branch_and_reuses_it(world, tmp_path):
    repo, origin, git = world
    folder = git.worktree("feat/x", str(tmp_path / "work" / "pr-1"), None)
    assert Path(folder).is_dir() and run(folder, "branch", "--show-current") == "feat/x"
    assert run(folder, "rev-parse", "HEAD") == run(repo, "rev-parse", "origin/master")      # from the remote's base when it has no such branch
    again = git.worktree("feat/x", str(tmp_path / "work" / "other"), None)
    assert again == folder and not (tmp_path / "work" / "other").exists()


def test_worktree_starts_from_the_remote_branch_or_from_start(world, tmp_path):
    repo, origin, git = world
    run(repo, "checkout", "-q", "-b", "feat/y")
    commit(repo, "y.txt")
    run(repo, "push", "-q", "origin", "feat/y")
    run(repo, "checkout", "-q", "master")
    run(repo, "branch", "-D", "feat/y")
    folder = git.worktree("feat/y", "pr-2", None)         # a relative folder is under the worktrees directory
    assert folder == str(tmp_path / "work" / "pr-2") and (Path(folder) / "y.txt").exists()
    assert not (Path(git.worktree("feat/z", "pr-3", "origin/master")) / "y.txt").exists()


def fake_pull(repo, origin):
    """A commit of `refs/pull/1/head` in the origin that no branch there holds, as GitHub keeps a fork's PR."""
    run(repo, "checkout", "-q", "-b", "from-fork")
    commit(repo, "fork.txt")
    sha = run(repo, "rev-parse", "HEAD")
    run(repo, "push", "-q", "origin", f"{sha}:refs/pull/1/head")
    run(repo, "checkout", "-q", "master")
    run(repo, "branch", "-D", "from-fork")
    return sha


def test_checkout_commit_gives_a_detached_worktree_at_the_commit(world, tmp_path):
    repo, origin, git = world
    sha = fake_pull(repo, origin)
    folder = git.checkout_commit("pull/1/head", sha, str(tmp_path / "work" / "review-1"))
    assert run(folder, "rev-parse", "HEAD") == sha and run(folder, "branch", "--show-current") == ""
    assert (Path(folder) / "fork.txt").exists()
    assert git.checkout_commit("pull/1/head", sha, folder) == folder       # repeated: the same


def test_checkout_commit_refuses_a_commit_the_ref_does_not_hold(world, tmp_path):
    repo, origin, git = world
    fake_pull(repo, origin)
    with pytest.raises(ValueError, match="0{40}"):
        git.checkout_commit("pull/1/head", "0" * 40, str(tmp_path / "work" / "review-1"))
    assert not (tmp_path / "work" / "review-1").exists()


def test_changed_paths_three_dot(world):
    repo, origin, git = world
    run(repo, "checkout", "-b", "feat")
    (repo / "a").mkdir()
    commit(repo, "a/x.js")
    run(repo, "checkout", "master")
    commit(repo, "later.txt")       # the base moved on: its own change is not the branch's
    assert git.changed_paths("master", "feat") == ["a/x.js"]


def test_changed_lines_are_the_ranges_of_both_sides_of_the_hunks(world):
    repo, origin, git = world
    commit(repo, "f.txt", "".join(f"line {n}\n" for n in range(1, 21)))
    run(repo, "checkout", "-b", "feat")
    text = [f"line {n}\n" for n in range(1, 21)]
    text[4:6] = ["five\n", "six\n", "six and a half\n"]      # lines 5-6 become three lines (5-7)
    del text[-1]                                             # the last line goes
    commit(repo, "f.txt", "".join(text))
    run(repo, "checkout", "master")
    commit(repo, "later.txt")
    assert git.changed_lines("master", "feat", "f.txt") == [(5, 6), (5, 7), (20, 20)]
    assert git.changed_lines("master", "feat", "a.txt") == []


def test_changed_lines_of_a_pure_insertion_are_its_lines_in_the_head_only(world):
    repo, origin, git = world
    run(repo, "checkout", "-b", "feat")
    commit(repo, "a.txt", "one\ntwo\nthree\n")
    assert git.changed_lines("master", "feat", "a.txt") == [(2, 3)]
