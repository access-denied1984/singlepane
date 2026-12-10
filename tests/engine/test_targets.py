"""The target branch of a repository and every remote contact are settings (vataga/engine/targets.py, C1)."""
from vataga import shipped
import subprocess
from datetime import date
from pathlib import Path

import pytest

from vataga.engine import run, settings, targets
from vataga.engine.adapters.git import GitAdapter
from vataga.engine.journal import Journal
from vataga.engine.targets import NoTarget, resolve
from tests.engine import test_run as base
from tests.engine.test_git_adapter import commit, run as git_run, world  # noqa: F401  (fixture)

TODAY = date(2026, 12, 5)
GLOB = "release-*"
DATED = r"release-(?P<day>\d{1,2})-(?P<month>\d{1,2})"
OLD_RULE = [["name date", "commit date"], ["name version", "commit date"]]


def pick(names, order=None, pattern="", glob=GLOB):
    return resolve(glob, order or [["name version", "commit date"]], pattern, names, TODAY)


# ---- the old git_tools.resolve_target as settings

def test_a_name_without_a_glob_is_itself():
    assert resolve("master", [["name version", "commit date"]], "", [], TODAY) == "master"


def test_dates_without_a_year_pick_the_nearest_to_today_so_5_december_beats_26_november():
    assert pick([("release-26-11", 100), ("release-05-12", 1)], OLD_RULE, DATED) == "release-05-12"


def test_the_same_date_is_decided_by_the_newer_commit():
    assert pick([("release-05-12", 1), ("release-5-12", 2)], OLD_RULE, DATED) == "release-5-12"
    assert pick([("release-5-12", 2), ("release-05-12", 1)], OLD_RULE, DATED) == "release-5-12"


def test_equal_keys_and_equal_commit_time_are_decided_by_the_greater_name_whatever_the_order():
    rows = [("release-1", 5), ("release-01", 5)]
    assert pick(rows) == "release-1"
    assert pick(rows[::-1]) == "release-1"


def test_a_name_with_no_date_drops_to_the_second_alternative_the_highest_version():
    rows = [("release-05-12", 1), ("release-9", 500), ("release-26-11", 900)]
    assert pick(rows, OLD_RULE, DATED) == "release-26-11"     # versions compare as numbers: 26 > 9 > 5


def test_equal_versions_are_decided_by_the_newer_commit():
    assert pick([("release-2", 1), ("release-02", 9)]) == "release-02"


def test_versions_compare_numbers_as_numbers_and_text_after_numbers():
    assert pick([("release-9", 1), ("release-10", 1)]) == "release-10"
    assert pick([("release-1.2", 1), ("release-1.2rc", 1)]) == "release-1.2rc"


def test_an_impossible_date_is_not_dated():
    rows = [("release-31-02", 1), ("release-05-12", 2)]
    # 31-02 is no date: the date key does not apply to the set, the versions decide (31 > 5)
    assert pick(rows, OLD_RULE, DATED) == "release-31-02"


def test_the_date_pattern_matching_only_some_names_skips_that_key_for_the_set():
    rows = [("release-05-12", 1), ("release-hot", 2)]
    assert pick(rows, [["name date", "commit date"]], DATED) == "release-hot"      # no alternative applies: string order


def test_no_alternative_applies_then_the_name_decides():
    assert pick([("release-b", 1), ("release-a", 9)], [["name date"]], "") == "release-b"


def test_no_matching_branch_is_no_target():
    with pytest.raises(NoTarget):
        pick([("hotfix-1", 1)])
    with pytest.raises(NoTarget):
        pick([])


def test_a_commit_date_alone_picks_the_newest_commit():
    assert pick([("release-9", 1), ("release-1", 2)], [["commit date"]]) == "release-1"


# ---- the settings

def loaded_with(tmp_path, monkeypatch, text):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(text)
    return settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)


def test_shipped_values_keep_todays_behaviour(tmp_path, monkeypatch):
    loaded = loaded_with(tmp_path, monkeypatch, "")
    assert loaded.repository_value("demo", "base_order") == [["name version", "commit date"]]
    assert loaded.repository_value("demo", "base_date_pattern") == ""
    for name in ("task", "pr comments", "pr review"):
        assert loaded.workflow_value("demo", name, "base_from") == "remote"
        assert loaded.workflow_value("demo", name, "fetch") is True


def test_the_new_settings_are_validated(tmp_path, monkeypatch):
    for text in ('[repositories.demo]\nbase_order = ["name version"]\n',
                 '[repositories.demo.workflows.task]\nbase_from = "nearby"\n',
                 '[repositories.demo.workflows.task]\nfetch = "no"\n'):
        with pytest.raises(settings.SettingsError):
            loaded_with(tmp_path, monkeypatch, text)
    with pytest.raises(settings.SettingsError, match="no such sort key"):
        loaded_with(tmp_path, monkeypatch, '[repositories.demo]\nbase_order = [["name vibes"]]\n')


# ---- the git adapter

def test_branches_read_the_remote_or_the_local_refs_and_fetch_only_when_asked(world):
    repo, origin, git = world
    git_run(repo, "branch", "release-1")
    git_run(repo, "push", "origin", "release-1")
    git_run(repo, "branch", "-D", "release-1")
    git_run(repo, "branch", "release-local")
    assert [n for n, _ in git.branches(GLOB, "remote", True)] == ["release-1"]
    assert [n for n, _ in git.branches(GLOB, "local", False)] == ["release-local"]
    assert all(isinstance(stamp, int) for _, stamp in git.branches(GLOB, "remote", False))


def test_fetch_false_runs_no_git_fetch_and_base_from_local_reads_local_refs(world, monkeypatch):
    repo, origin, git = world
    calls = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda args, *a, **k: (calls.append(list(args)), real(args, *a, **k))[1])
    calls.clear()
    git.branches(GLOB, "remote", False)
    git.base_ahead("nobranch", "master", "remote", False)
    git.branches(GLOB, "remote", True)
    fetches = [c for c in calls if "fetch" in c]
    assert len(fetches) == 1
    git_run(repo, "branch", "feat", "master")
    git_run(repo, "checkout", "-q", "feat")
    commit(repo, "f.txt")
    git_run(repo, "checkout", "-q", "master")
    commit(repo, "m.txt")                                   # local master is ahead of feat; origin/master is not
    assert git.base_ahead("feat", "master", "local", False) == 1
    assert git.base_ahead("feat", "master", "remote", False) == 0


def test_branch_head_reads_a_ref_without_a_worktree(world):
    repo, origin, git = world
    head = git_run(repo, "rev-parse", "master")
    assert git.branch_head("master", "local") == head
    assert git.branch_head("master", "remote") == head
    assert git.branch_head("nope", "local") is None


def test_a_local_workflow_prepares_its_worktree_from_the_local_ref_without_fetch(world, monkeypatch):
    repo, origin, git = world
    commit(repo, "only-local.txt")                           # not pushed
    task = base.Task(5, "t", "open", "ready")
    calls = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda args, *a, **k: (calls.append(list(args)), real(args, *a, **k))[1])
    folder = git.prepare(task, "master", "local", False)
    assert (Path(folder) / "only-local.txt").exists()
    assert not [c for c in calls if "fetch" in c]


# ---- the engine: the step `branch` journals the target

class Git(base.Git):
    def __init__(self, world, rows=None):
        super().__init__(world)
        self.rows, self.calls, self.prepared = rows or [], [], []

    def branches(self, pattern, where, fetch):
        self.calls.append(("branches", pattern, where, fetch))
        return list(self.rows)

    def branch_head(self, branch, where):
        return None         # a local workflow reads the head from git: the branch does not exist yet

    def prepare(self, task, base=None, base_from="remote", fetch=True):
        self.prepared.append((base, {"base_from": base_from, "fetch": fetch}))
        return super().prepare(task, base)


class Host(base.Host):
    def default_branch(self):
        raise AssertionError("the code host was asked for its default branch")


def engine_with(tmp_path, monkeypatch, repository_toml, rows=None, host=None, workflow_toml=""):
    loaded = loaded_with(tmp_path, monkeypatch,
                         '[skills]\nadapter = "none"\n[repositories.demo]\n' + repository_toml + workflow_toml)
    world = base.World(tmp_path)
    git = Git(world, rows)
    engine = run.Engine(loaded, base.REPOSITORY, base.Tracker(world), (host or base.Host)(world), git, base.Agent(world, {}),
                        state=tmp_path / "state", choose=base.PICK)
    return world, git, engine


def target_entry(tmp_path):
    return next(e for e in base.journal(tmp_path).read() if e.get("step") == "branch" and "result" in e)


def go_to_branch(engine):
    assert base.label(base.engine_step(engine)) == ("take task", "ok")
    return base.engine_step(engine)


def test_the_step_branch_resolves_a_glob_and_journals_the_target(tmp_path, monkeypatch):
    world, git, engine = engine_with(tmp_path, monkeypatch, f'base = "{GLOB}"\n', [("release-1", 1), ("release-2", 1)], Host)
    assert base.label(go_to_branch(engine)) == ("branch", "ok")
    assert target_entry(tmp_path)["data"]["target"] == "release-2"
    assert git.calls == [("branches", GLOB, "remote", True)]
    assert git.prepared[0][0] == "release-2"


def test_a_journalled_target_is_kept_after_a_newer_release_appears(tmp_path, monkeypatch):
    world, git, engine = engine_with(tmp_path, monkeypatch, f'base = "{GLOB}"\n', [("release-1", 1)], Host)
    go_to_branch(engine)
    git.rows = [("release-1", 1), ("release-2", 2)]
    facts = run.read(engine, base.TASK, base.journal(tmp_path).read())
    assert facts.target == "release-1" and facts.wanted == "release-1"
    base.engine_step(engine)
    assert all(base_ != "release-2" for base_, _ in git.prepared)


def test_a_literal_base_makes_no_git_call_and_the_host_is_not_asked(tmp_path, monkeypatch):
    world, git, engine = engine_with(tmp_path, monkeypatch, 'base = "master"\n', host=Host)
    go_to_branch(engine)
    assert target_entry(tmp_path)["data"]["target"] == "master" and git.calls == []


def test_an_unset_base_is_the_hosts_default_for_a_remote_workflow(tmp_path, monkeypatch):
    world, git, engine = engine_with(tmp_path, monkeypatch, "")
    go_to_branch(engine)
    assert target_entry(tmp_path)["data"]["target"] == "main"


def test_an_unset_base_with_a_local_workflow_is_no_target_and_no_host_call(tmp_path, monkeypatch):
    world, git, engine = engine_with(tmp_path, monkeypatch, "", host=Host,
                                     workflow_toml='[repositories.demo.workflows.task]\nbase_from = "local"\nfetch = false\n')
    outcome = go_to_branch(engine)
    assert base.label(outcome) == ("branch", "no target")
    assert "base" in outcome.note


def test_a_glob_matching_no_branch_is_no_target_naming_base(tmp_path, monkeypatch):
    world, git, engine = engine_with(tmp_path, monkeypatch, f'base = "{GLOB}"\n', [], Host)
    outcome = go_to_branch(engine)
    assert base.label(outcome) == ("branch", "no target") and "base" in outcome.note
    assert not [e for e in base.journal(tmp_path).read() if "target" in (e.get("data") or {})]


def test_the_workflows_fetch_and_base_from_reach_the_adapter(tmp_path, monkeypatch):
    world, git, engine = engine_with(tmp_path, monkeypatch, f'base = "{GLOB}"\n', [("release-1", 1)], Host,
                                     '[repositories.demo.workflows.task]\nbase_from = "local"\nfetch = false\n')
    go_to_branch(engine)
    assert git.calls == [("branches", GLOB, "local", False)]
    assert git.prepared[0][1] == {"base_from": "local", "fetch": False}
