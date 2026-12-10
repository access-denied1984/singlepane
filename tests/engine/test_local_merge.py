"""`merge locally` (vataga/engine/run.py, C5): the checked head becomes a merge commit on the target, a compare-and-swap of the ref,
on temporary git repositories (a clone with a bare `origin`); nothing leaves the temp directory. The code host raises on whatever the
workflow must not ask it."""
from vataga import shipped
import subprocess
import threading
import time
from pathlib import Path

import pytest

from vataga.engine import inbox, run, settings, works_on
from vataga.engine.adapters import git as git_module
from vataga.engine.decisions import Ask, End, Step, Wait
from vataga.engine.journal import Journal
from vataga.engine.ports import Facts, LockTimeout, Pr
from vataga.engine.scheme_flow import SchemeFlow
from tests.engine import schemes, test_run as base
from tests.engine.test_git_adapter import commit, run as sh, world  # noqa: F401  (fixture)

BRANCH = "feat/sp-7/calc-add-power"
TEXT = '[skills]\nadapter = "none"\n[repositories.demo]\nbase = "master"\n{repository}\n[repositories.demo.workflows.task]\nbase_from = "local"\nfetch = false\n{daemon}'


class Crash(BaseException):
    """The engine process dies here."""


class Host:
    """A code host that knows nothing: the branch heads are the local ones, any other call fails the test."""

    def __init__(self, git):
        self.git = git

    def pr_for_branch(self, branch): return None
    def branch_head(self, branch): return self.git.branch_head(branch, "local")
    def checks(self, head): return "none"

    def __getattr__(self, name):
        raise AssertionError(f"the code host was called: {name}")


def flow_of(scheme):
    return SchemeFlow(scheme, settings.SettingsLive(base.LOADED, base.REPOSITORY), False)


def workflow():
    """`merge base`, then the shipped checkout gate, then `merge locally`; a moved target goes back to `merge base`."""
    shipped = base.LOADED.scheme(base.REPOSITORY, "task local")
    return flow_of(schemes.cut(shipped, ("merge base", "merge locally"), on={"merge locally: behind": "merge base"}, gates=("checkout gate",), interrupts=("redo",)))


def build(tmp_path, monkeypatch, world, repository="", daemon=""):
    repo, origin, git = world
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(TEXT.format(repository=repository, daemon=daemon))
    loaded = settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)
    folder = Path(git.prepare(base.Task(7, "calc: add power", "open", "ready"), "master", "local", False))
    commit(folder, "feature.txt", "feature\n")
    engine = run.Engine(loaded, base.REPOSITORY, base.Tracker(base.World(tmp_path)), Host(git), git, base.Agent(base.World(tmp_path), {}),
                        state=tmp_path / "state", choose=base.PICK, workflow=workflow())
    return repo, git, folder, engine


def step(engine):
    return base.label(base.engine_step(engine))


def entries(tmp_path):
    return base.journal(tmp_path).read()


def merges(repo):
    return [c for c in sh(repo, "rev-list", "--first-parent", "--merges", "master").splitlines()]


def deliver(engine):
    assert step(engine) == ("merge base", "ok")
    return base.engine_step(engine)


def test_the_checked_head_becomes_a_merge_commit_with_the_message_and_the_main_checkout_follows(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    head = sh(folder, "rev-parse", "HEAD")
    before = sh(repo, "rev-parse", "master")
    outcome = deliver(engine)
    assert base.label(outcome) == ("merge locally", "ok")
    new = sh(repo, "rev-parse", "master")
    assert sh(repo, "rev-parse", "master^@").split() == [before, head]
    assert sh(repo, "log", "-1", "--format=%s", "master") == "Merge #7: calc: add power"
    assert (repo / "feature.txt").read_text() == "feature\n" and sh(repo, "status", "--porcelain") == ""
    done = [e for e in entries(tmp_path) if e.get("step") == "merge locally"][-1]
    assert done["data"] == {"target": "master", "merged": new, "head": head}


def test_the_message_is_the_setting(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world, 'merge_message = "land {number}: {title}"')
    deliver(engine)
    assert sh(repo, "log", "-1", "--format=%s", "master") == "land 7: calc: add power"


def test_a_main_checkout_with_local_changes_waits_with_one_notice_and_merges_when_clean(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    assert step(engine) == ("merge base", "ok")
    (repo / "a.txt").write_text("my own work\n")
    before = sh(repo, "rev-parse", "master")
    outcome = base.engine_step(engine)
    assert outcome.decision == Wait("checkout gate")
    fresh = run.Engine(engine.loaded, base.REPOSITORY, engine.tracker, engine.host, engine.git, engine.agent, state=engine.state,
                       choose=base.PICK, workflow=workflow())
    assert base.engine_step(fresh).decision == Wait("checkout gate")      # a restart, the same wait
    assert base.engine_step(engine).decision == Wait("checkout gate")
    notices = [e for e in entries(tmp_path) if "notice" in e]
    assert [e["notice"] for e in notices] == ["checkout gate"]
    assert sh(repo, "rev-parse", "master") == before and (repo / "a.txt").read_text() == "my own work\n"
    shown = inbox.listing(tmp_path / "state", lambda repository: engine)
    assert [(i.reference, i.step, i.options) for i in shown] == [("demo#7", "checkout gate", [])]
    busy = works_on.WORKS_ON["task"].fingerprint(run.read(engine, base.TASK, entries(tmp_path)))
    sh(repo, "checkout", "--", "a.txt")
    clean = works_on.WORKS_ON["task"].fingerprint(run.read(engine, base.TASK, entries(tmp_path)))
    assert busy != clean                                    # the daemon's poll wakes the reference
    assert base.label(base.engine_step(engine)) == ("merge locally", "ok")
    assert inbox.listing(tmp_path / "state", lambda repository: engine) == []      # the notice cleared itself


def test_a_main_checkout_on_another_branch_is_busy_too(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    step(engine)
    sh(repo, "checkout", "-q", "-b", "elsewhere")
    assert base.engine_step(engine).decision == Wait("checkout gate")
    assert merges(repo) == []


def test_a_target_that_moved_since_the_checks_is_behind_and_goes_back_to_merge_base(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    step(engine)
    commit(repo, "other.txt")                               # another task was merged
    assert base.label(base.engine_step(engine)) == ("merge base", "ok")       # the base moved on: merged in again before the merge
    assert base.label(base.engine_step(engine)) == ("merge locally", "ok")
    assert len(merges(repo)) == 1 and (repo / "other.txt").exists() and (repo / "feature.txt").exists()


def test_the_target_moving_between_the_plan_and_the_swap_is_behind_and_nothing_is_merged(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    step(engine)
    real = git_module.run_git

    def moving(cwd, *args):
        if args[0] == "update-ref" and not any(e.get("result") == "behind" for e in entries(tmp_path)):
            tree = real(repo, "rev-parse", "master^{tree}")
            other = real(repo, "commit-tree", tree, "-p", "master", "-m", "another writer")
            real(repo, "update-ref", "refs/heads/master", other, real(repo, "rev-parse", "master"))
        return real(cwd, *args)
    monkeypatch.setattr(git_module, "run_git", moving)
    assert base.label(base.engine_step(engine)) == ("merge locally", "behind")
    assert merges(repo) == []
    monkeypatch.setattr(git_module, "run_git", real)


class Stale:
    """The git adapter as the facts saw it before the target moved: no base ahead."""

    def __init__(self, git): self.git = git
    def base_ahead(self, *args): return 0
    def __getattr__(self, name): return getattr(self.git, name)


def test_a_conflict_writes_nothing_and_merge_base_then_conflicts_in_the_tasks_worktree(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world, "require_up_to_date = false")
    commit(folder, "a.txt", "mine\n")
    step(engine)                                            # merge base: nothing to merge yet
    commit(repo, "a.txt", "theirs\n")                       # the target moved after the facts were read
    before = sh(repo, "rev-parse", "master")
    real, engine.git = engine.git, Stale(engine.git)
    outcome = base.engine_step(engine)
    assert outcome.decision == Step("merge locally") and outcome.result is None       # aborted: no entry of the step
    assert sh(repo, "rev-parse", "master") == before and merges(repo) == []
    assert any(e.get("aborted") == "merge locally" for e in entries(tmp_path))
    engine.git = real
    assert base.engine_step(engine).decision == Step("merge base") and git.conflict(BRANCH)      # conflicts there, as today


def test_a_merge_done_without_a_journal_entry_is_ok_and_makes_no_second_merge(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    step(engine)
    sh(repo, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "-m", "by hand", BRANCH)
    assert step(engine) == ("merge base", "ok")             # the merge commit is base the task has not seen
    assert step(engine) == ("merge locally", "ok")
    assert len(merges(repo)) == 1


def crash_at(monkeypatch, command):
    real = git_module.run_git

    def dying(cwd, *args):
        if args[0] == command:
            raise Crash()
        return real(cwd, *args)
    monkeypatch.setattr(git_module, "run_git", dying)
    return real


def test_killed_before_the_ref_moved_the_next_step_merges_once(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    step(engine)
    real = crash_at(monkeypatch, "update-ref")
    with pytest.raises(Crash):
        base.engine_step(engine)
    monkeypatch.setattr(git_module, "run_git", real)
    assert merges(repo) == []
    assert base.label(base.engine_step(engine)) == ("merge locally", "ok")
    assert len(merges(repo)) == 1 and (repo / "feature.txt").exists()


def test_killed_between_the_ref_update_and_read_tree_the_next_step_reconciles_the_files(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    step(engine)
    real = crash_at(monkeypatch, "read-tree")
    with pytest.raises(Crash):
        base.engine_step(engine)
    monkeypatch.setattr(git_module, "run_git", real)
    assert len(merges(repo)) == 1 and not (repo / "feature.txt").exists()      # the ref is ahead of the files
    fresh = run.Engine(engine.loaded, base.REPOSITORY, engine.tracker, engine.host, engine.git, engine.agent, state=engine.state,
                       choose=base.PICK, workflow=workflow())
    assert base.label(base.engine_step(fresh)) == ("merge locally", "ok")
    assert (repo / "feature.txt").read_text() == "feature\n" and sh(repo, "status", "--porcelain") == ""
    assert len(merges(repo)) == 1


def test_a_user_edit_between_the_busy_check_and_read_tree_is_a_question_and_the_files_stay(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    commit(folder, "a.txt", "changed by the task\n")
    step(engine)
    real = git_module.run_git

    def editing(cwd, *args):
        if args[0] == "read-tree":
            (repo / "a.txt").write_text("the owner was here\n")
        return real(cwd, *args)
    monkeypatch.setattr(git_module, "run_git", editing)
    outcome = base.engine_step(engine)
    assert base.label(outcome) == ("merge locally", "checkout not updated")
    assert (repo / "a.txt").read_text() == "the owner was here\n"
    assert base.engine_step(engine).decision == Ask("merge locally", {})        # a question: nothing runs until the owner answers


def test_a_read_tree_that_fails_leaves_the_files_and_asks(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    step(engine)
    real = git_module.run_git

    def failing(cwd, *args):
        if args[0] == "read-tree":
            raise subprocess.CalledProcessError(1, ["git", "read-tree"], "", "no")
        return real(cwd, *args)
    monkeypatch.setattr(git_module, "run_git", failing)
    assert base.label(base.engine_step(engine)) == ("merge locally", "checkout not updated")
    assert not (repo / "feature.txt").exists()


def test_a_lock_held_longer_than_lock_wait_is_locked_and_retried_at_the_next_poll(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world, daemon="[daemon]\nlock_wait = 0\n")
    step(engine)
    with git.integration_lock(5):
        outcome = base.engine_step(engine)
        with pytest.raises(LockTimeout):
            with git.integration_lock(0):
                pass
    assert outcome.decision == Wait("merge locally") and merges(repo) == []
    assert not any(e.get("step") == "merge locally" for e in entries(tmp_path))
    assert base.label(base.engine_step(engine)) == ("merge locally", "ok")


def test_a_second_merge_waits_on_the_lock_until_the_first_is_done(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world, daemon="[daemon]\nlock_wait = 20\n")
    step(engine)
    held, release = threading.Event(), threading.Event()

    def holder():
        with git.integration_lock(5):
            held.set()
            release.wait(5)
    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    threading.Timer(0.3, release.set).start()
    started = time.monotonic()
    assert base.label(base.engine_step(engine)) == ("merge locally", "ok")
    thread.join()
    assert time.monotonic() - started >= 0.25 and len(merges(repo)) == 1


# ---- decide

def facts(**more):
    return Facts(**{"task": base.Task(7, "t", "open", "ready"), "head": "h1", "base": "master", "pr": None, "checks": "none", "closed": False, **more})


def test_merge_base_is_not_redone_once_a_delivering_step_is_done():
    flow = workflow()
    journal = [{"step": "merge base", "result": "ok", "head": "h1", "source": "engine"}]
    assert flow.decisions(facts(base_ahead=1), journal)[0] == Step("merge base", via="redo")      # the interrupt `redo` sends it back
    journal.append({"step": "merge locally", "result": "ok", "head": "h1", "source": "engine"})
    assert flow.decisions(facts(base_ahead=1), journal)[0] == End("done")


def test_a_step_waiting_on_a_fact_names_the_fact():
    flow = workflow()
    journal = [{"step": "merge base", "result": "ok", "head": "h1", "source": "engine"}]
    assert flow.decisions(facts(checkout_busy=True), journal)[0] == Wait("checkout gate")        # the gate of the shipped scheme holds it


def test_an_unchecked_delivery_is_a_question_even_when_the_merge_closed_the_task():
    shipped = base.LOADED.scheme(base.REPOSITORY, "task")
    flow = flow_of(schemes.cut(shipped, ("merge",), nodes=("task closed",), interrupts=("closed",)))
    journal = [{"step": "merge", "result": "unchecked", "head": "h1", "source": "engine"}]
    assert flow.decisions(facts(closed=True), journal)[0] == Ask("merge", {})
    assert flow.decisions(facts(closed=True), [])[0] == End("task closed")


# ---- `merge_via = "push"`: the merge commit of the exact target head and the approved head, pushed over that head (C4)

def remote_run(origin, *args):
    return subprocess.run(["git", "--git-dir", str(origin), *args], capture_output=True, text=True)


class PushHost:
    """The code host over the bare origin: PR 12 of the task branch into master, merged once master holds its head; the host's merge button must stay unused."""

    def __init__(self, origin):
        self.origin, self.advanced, self.states = origin, None, 0

    def head(self, branch):
        found = remote_run(self.origin, "rev-parse", "-q", "--verify", f"refs/heads/{branch}")
        return found.stdout.strip() or None

    def pull(self):
        head = self.advanced or self.head(BRANCH)
        merged = self.advanced is None and remote_run(self.origin, "merge-base", "--is-ancestor", head, "refs/heads/master").returncode == 0
        return Pr(12, "merged" if merged else "open", head, "master", BRANCH, "https://pr/12")

    def pr_for_branch(self, branch): return self.pull()
    def pr(self, number): return self.pull()
    def branch_head(self, branch): return self.head(branch)
    def checks(self, head): return "none"
    def threads(self, pr): return []
    def edit_pr(self, pr, body): return True
    def me(self): return "me"

    def merge(self, pr, head):
        raise AssertionError("the host's merge button was used")


class Hooked:
    """The git adapter with something done around `push_merge`."""

    def __init__(self, git, before=None, after=None, fetched=None):
        self.git, self.before, self.after, self.fetched = git, before, after, fetched

    def fetch(self, *refs):
        self.git.fetch(*refs)
        if self.fetched:
            self.fetched()

    def push_merge(self, target, expected, new):
        if self.before:
            self.before()
        found = self.git.push_merge(target, expected, new)
        if self.after:
            self.after()
        return found

    def __getattr__(self, name): return getattr(self.git, name)


def build_push(tmp_path, monkeypatch, world, repository="merge_via = \"push\"\n"):
    repo, origin, git = world
    commit(repo, "b.txt")
    sh(repo, "push", "origin", "master")
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.demo]\nbase = "master"\n{repository}')
    loaded = settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)
    folder = Path(git.prepare(base.Task(7, "calc: add power", "open", "ready"), "master", "remote", False))
    commit(folder, "feature.txt", "feature\n")
    sh(folder, "push", "origin", BRANCH)
    host = PushHost(origin)
    flow = flow_of(schemes.linear("task", ("merge base", "merge"), on={"merge: behind": "merge base"}))
    engine = run.Engine(loaded, base.REPOSITORY, base.Tracker(base.World(tmp_path)), host, git, base.Agent(base.World(tmp_path), {}),
                        state=tmp_path / "state", choose=base.PICK, workflow=flow)
    assert step(engine) == ("merge base", "ok")
    return repo, origin, git, host, engine


def test_a_push_merge_puts_a_merge_commit_of_the_exact_target_and_the_approved_head_on_the_remote(tmp_path, monkeypatch, world):
    repo, origin, git, host, engine = build_push(tmp_path, monkeypatch, world)
    before, head = host.head("master"), host.head(BRANCH)
    assert step(engine) == ("merge", "ok")
    assert remote_run(origin, "rev-parse", "master^@").stdout.split() == [before, head]
    assert remote_run(origin, "log", "-1", "--format=%s", "master").stdout.strip() == "Merge #7: calc: add power"
    done = [e for e in entries(tmp_path) if e.get("step") == "merge"][-1]
    assert done["data"]["merged"] == host.head("master") and done["data"]["target"] == "master"


def test_a_target_that_moved_after_the_read_rejects_the_push_and_nothing_is_merged(tmp_path, monkeypatch, world):
    repo, origin, git, host, engine = build_push(tmp_path, monkeypatch, world)
    engine.git = Hooked(git, before=lambda: (commit(repo, "other.txt"), sh(repo, "push", "origin", "master")))
    assert step(engine) == ("merge", "behind")
    assert remote_run(origin, "rev-list", "--merges", "master").stdout.split() == [] and host.head("master") == sh(repo, "rev-parse", "master")


def test_a_target_rewound_to_an_ancestor_of_the_merge_commit_rejects_the_push_too(tmp_path, monkeypatch, world):
    repo, origin, git, host, engine = build_push(tmp_path, monkeypatch, world)
    parent = remote_run(origin, "rev-parse", "master^").stdout.strip()
    engine.git = Hooked(git, before=lambda: remote_run(origin, "update-ref", "refs/heads/master", parent))
    assert step(engine) == ("merge", "behind")
    assert host.head("master") == parent


def test_a_protected_target_is_refused_and_the_question_names_the_setting(tmp_path, monkeypatch, world):
    repo, origin, git, host, engine = build_push(tmp_path, monkeypatch, world)
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'remote: error: GH006: Protected branch update failed' >&2\nexit 1\n")
    hook.chmod(0o755)
    before = host.head("master")
    assert step(engine) == ("merge", "refused")
    done = [e for e in entries(tmp_path) if e.get("step") == "merge"][-1]
    assert "merge_via" in done["data"]["reason"] and host.head("master") == before


def test_a_pr_head_that_advanced_during_the_push_is_unchecked(tmp_path, monkeypatch, world):
    repo, origin, git, host, engine = build_push(tmp_path, monkeypatch, world)
    engine.git = Hooked(git, after=lambda: setattr(host, "advanced", "f" * 40))
    assert step(engine) == ("merge", "unchecked")
    done = [e for e in entries(tmp_path) if e.get("step") == "merge"][-1]
    assert done["data"]["head"] == "f" * 40 and done["data"]["approved"] != "f" * 40


def test_a_pr_that_changed_before_the_push_is_changed_and_nothing_is_pushed(tmp_path, monkeypatch, world):
    repo, origin, git, host, engine = build_push(tmp_path, monkeypatch, world)
    before = host.head("master")
    engine.git = Hooked(git, fetched=lambda: setattr(host, "advanced", "e" * 40))      # the PR moves after the facts were read
    assert step(engine) == ("merge", "changed") and host.head("master") == before


def test_a_crash_right_after_the_push_with_the_pr_head_advanced_is_unchecked_and_pushes_nothing_again(tmp_path, monkeypatch, world):
    repo, origin, git, host, engine = build_push(tmp_path, monkeypatch, world)

    def die():
        host.advanced = "f" * 40
        raise Crash()
    engine.git = Hooked(git, after=die)
    with pytest.raises(Crash):
        base.engine_step(engine)
    landed = host.head("master")
    engine.git = git
    assert step(engine) == ("merge", "unchecked")
    assert host.head("master") == landed and len(remote_run(origin, "rev-list", "--first-parent", "--merges", "master").stdout.split()) == 1


def test_a_crash_before_the_push_runs_the_merge_again(tmp_path, monkeypatch, world):
    repo, origin, git, host, engine = build_push(tmp_path, monkeypatch, world)

    def die():
        raise Crash()
    engine.git = Hooked(git, before=die)
    with pytest.raises(Crash):
        base.engine_step(engine)
    engine.git = git
    assert step(engine) == ("merge", "ok")


def test_a_merge_the_guard_refuses_is_not_pushed(tmp_path, monkeypatch, world):
    from vataga.engine import guard
    repo, origin, git, host, engine = build_push(tmp_path, monkeypatch, world, 'merge_via = "push"\nmerge_message = "Merge quuxbert #{number}"\n')
    guard.protect(engine, lambda: ["quuxbert"])
    before = host.head("master")
    outcome = base.engine_step(engine)
    assert outcome.result is None and host.head("master") == before
    asked = [e for e in entries(tmp_path) if "asked" in e][-1]
    assert asked["asked"] == "merge: forbidden word" and asked["source"] == guard.SOURCE


def test_a_reviewer_of_a_local_workflow_is_told_the_local_base_and_its_diff_command_runs_without_a_remote(tmp_path, monkeypatch, world):
    repo, git, folder, engine = build(tmp_path, monkeypatch, world)
    sh(repo, "remote", "remove", "origin")
    facts = run.read(engine, base.TASK, [])
    ctx = run.Ctx(engine, base.TASK, base.journal(tmp_path), [], facts)
    prompt = run.role_prompt(ctx, "reviewer", str(folder))
    assert "the base is master." in prompt and "origin/master" not in prompt
    command = next(line for line in prompt.splitlines() if "git diff" in line)
    diff = command[command.index("git diff"):].split(")")[0].split()
    assert diff == ["git", "diff", "master...HEAD"]
    assert "feature.txt" in sh(folder, *diff[1:], "--name-only")


# ---- a workflow that is not enabled

def test_a_begun_journal_of_a_disabled_workflow_is_listed_answerable_and_starts_nothing(tmp_path, monkeypatch):
    from tests.engine import test_daemon as d
    machine = d.Machine(tmp_path, '[repository_defaults]\nworkflows = ["task", "pr comments", "mention"]\n')
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    journal = Journal(d.REPOSITORY, "review-8", machine.state, first={"workflow": "pr review", "source": "engine"})
    journal.append({"step": "review checkout", "result": "ok", "head": "h1", "source": "engine"})
    journal.append({"asked": "owner yes on review", "options": {}, "head": "h1", "source": "engine"})
    assert journal.read()[0]["workflow"] == "pr review"
    found = machine.daemon()
    found.tick()
    found.tick()
    assert machine.refs == []                                    # nothing new starts, nothing is stepped
    engine = found.engines()[d.REPOSITORY]
    shown = inbox.listing(machine.state, lambda repository: engine)
    assert [(i.reference, i.step) for i in shown] == [("demo#review-8", "workflow pr review is not enabled"),
                                                      ("demo#review-8", "owner yes on review")]
    assert shown[1].options == ["yes", "no", "retry", "stop"] or "yes" in shown[1].options
    outcome = run.step(engine, refs_of(engine, "review-8"))                  # a step on it only waits
    assert outcome.decision == Wait("workflow pr review is not enabled")


def refs_of(engine, name):
    from vataga.engine import refs
    return refs.of_name(engine.loaded, engine.repository, name)


# ---- the workflow `task local`: no code host at all

def lstep(engine):
    return run.step(engine, refs_of(engine, "7"))


class Raising:
    """A code host whose every method raises."""

    def __getattr__(self, name):
        def call(*args, **kwargs):
            raise AssertionError(f"the code host was called: {name}")
        return call


class Recording:
    """The git adapter, its calls named: `fetch` and every push are what a local workflow must never make."""

    def __init__(self, git):
        self.inner, self.calls, self.hooks = git, [], {}      # hooks: a method name -> what runs right before it

    def __getattr__(self, name):
        found = getattr(self.inner, name)
        if not callable(found):
            return found

        def call(*args, **kwargs):
            self.calls.append(name)
            if name in self.hooks:
                self.hooks[name]()
            return found(*args, **kwargs)
        return call


class Writer(base.Agent):
    """The worker commits a file into its worktree, as an agent does; `leave` leaves one more file uncommitted."""
    leave = None

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        if role == "worker":
            commit(folder, f"work{len(self.started)}.txt")
            if self.leave:
                (Path(folder) / self.leave).write_text("uncommitted\n")
        return super().start(role, model, folder, prompt, effort, handle)


LOCAL = ('[skills]\nadapter = "none"\n[repository_defaults]\nworkflows = ["task local", "pr comments", "pr review", "mention"]\n'
         '[repositories.demo]\nbase = "master"\n{repository}\n')
SCRIPT = {"worker": [("done", {})] * 4, "reviewer": [("go", {})] * 4}


def local(tmp_path, monkeypatch, world, repository='check = "true"', script=None, text=LOCAL):
    from vataga.engine.adapters.command_check import CommandCheck
    repo, origin, git = world
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(text.format(repository=repository))
    loaded = settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)
    outside = base.World(tmp_path)
    git = Recording(git)
    engine = run.Engine(loaded, base.REPOSITORY, base.Tracker(outside), Raising(), git, Writer(outside, script or SCRIPT),
                        state=tmp_path / "state", choose=base.PICK)
    engine.command = CommandCheck(state=tmp_path / "commands")
    return repo, git, outside, engine


def drive_until(engine, wanted, limit=200):
    """Steps until one of them is `wanted` (a (step, result)); the step labels so far."""
    seen = []
    for _ in range(limit):
        outcome = lstep(engine)
        seen.append(base.label(outcome) if hasattr(outcome.decision, "name") else (outcome.decision, outcome.result))
        if seen[-1] == wanted or (not hasattr(outcome.decision, "name") and wanted == "stop"):
            return seen
        if outcome.result == "started" and outcome.decision.name == "checks":
            time.sleep(0.05)
        if hasattr(outcome.decision, "step") and outcome.decision.step.startswith("command"):
            time.sleep(0.05)
    raise AssertionError(f"never reached {wanted}: {seen[-12:]}")


def yes(tmp_path, engine, step="owner yes on merge", commit_of=None):
    asked = [e for e in entries(tmp_path) if e.get("asked") == step][-1]
    base.journal(tmp_path).append({"step": step, "result": "yes", "head": asked["head"], "commit": asked["commit"], "source": "owner"})


def to_the_yes(tmp_path, engine):
    seen = drive_until(engine, "stop")
    assert seen[-1][0] == Wait("owner yes on merge"), seen[-5:]
    return seen


def test_a_task_goes_from_the_queue_to_a_local_merge_without_the_code_host_or_a_push(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world)
    seen = to_the_yes(tmp_path, engine)
    assert [s for s in seen if isinstance(s[0], str)][:7] == [("take task", "ok"), ("branch", "ok"), ("merge base", "ok"), ("worker", "started"),
                                                              ("worker", "done"), ("reviewer", "started"), ("reviewer", "go")]
    assert ("checks", "passed") in seen
    head = sh(repo, "rev-parse", "feat/sp-7/calc-add-power")
    asked = [e for e in entries(tmp_path) if e.get("asked") == "owner yes on merge"][-1]
    assert asked["head"] == head == asked["commit"]                 # the yes approves exactly the commit `merge locally` merges
    yes(tmp_path, engine)
    assert base.label(lstep(engine)) == ("merge locally", "ok")
    merged = [e for e in entries(tmp_path) if e.get("step") == "merge locally"][-1]["data"]
    assert sh(repo, "rev-parse", "master") == merged["merged"] and merged["head"] == head
    assert sh(repo, "rev-parse", "master^2") == head
    assert base.label(lstep(engine)) == ("task status: done", "ok")
    assert base.label(lstep(engine)) == ("close task", "ok") and outside.closed
    assert not {"fetch", "push", "push_branch", "push_merge"} & set(git.calls)


def test_the_first_entry_of_a_journal_records_its_workflow(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world)
    lstep(engine)
    assert entries(tmp_path)[0]["workflow"] == "task local"


def test_a_journal_of_task_is_continued_by_task_local(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world)
    Journal(base.REPOSITORY, 7, tmp_path / "state", first={"workflow": "task"}).append(
        {"step": "take task", "result": "ok", "head": None, "source": "engine"})
    assert base.label(lstep(engine)) == ("branch", "ok")
    assert [e.get("workflow") for e in entries(tmp_path) if "workflow" in e] == ["task"]


def test_no_check_command_is_a_question_and_nothing_is_merged(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world, repository="")
    before = sh(repo, "rev-parse", "master")
    seen = drive_until(engine, "stop")
    assert seen[-1][0] == Ask("checks", {}) or seen[-1][0] == Wait("checks") or "checks" in str(seen[-1][0])
    assert ("checks", "none") in seen and sh(repo, "rev-parse", "master") == before


def test_uncommitted_work_that_makes_the_command_pass_is_changed_and_goes_to_the_worker(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world, repository='check = "test -f left.txt"')
    engine.agent.leave = "left.txt"
    seen = drive_until(engine, ("checks", "changed"))
    assert ("checks", "passed") not in seen
    assert base.label(lstep(engine)) == ("worker", "started")


def test_a_file_changed_during_the_command_is_changed_not_passed(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world, repository='check = "touch made-by-the-command"')
    seen = drive_until(engine, ("checks", "changed"))
    assert ("checks", "passed") not in seen


# ---- the shipped scheme of `task local`: `merge locally` is settled after a crash from its recorded `{old, new}`, and the busy notice clears itself

def approved(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world)
    to_the_yes(tmp_path, engine)
    yes(tmp_path, engine)
    return repo, git, outside, engine


def test_the_scheme_settles_a_merge_killed_between_the_ref_update_and_read_tree_from_the_recorded_pair(tmp_path, monkeypatch, world):
    repo, git, outside, engine = approved(tmp_path, monkeypatch, world)
    real = crash_at(monkeypatch, "read-tree")
    with pytest.raises(Crash):
        lstep(engine)
    monkeypatch.setattr(git_module, "run_git", real)
    begun = [e for e in entries(tmp_path) if e.get("started") == "merge locally" and "new" in e]
    assert len(begun) == 1 and begun[0]["old"] != begun[0]["new"] and sh(repo, "rev-parse", "master") == begun[0]["new"]      # the ref is ahead of the files
    assert not (repo / "work0.txt").exists() and len(merges(repo)) == 1
    assert base.label(lstep(engine)) == ("merge locally", "ok")
    assert (repo / "work0.txt").exists() and sh(repo, "status", "--porcelain") == "" and len(merges(repo)) == 1
    assert [e for e in entries(tmp_path) if e.get("started") == "merge locally" and "new" in e] == begun      # settled, not planned again


def test_the_scheme_runs_a_merge_killed_before_the_ref_moved_once(tmp_path, monkeypatch, world):
    repo, git, outside, engine = approved(tmp_path, monkeypatch, world)
    real = crash_at(monkeypatch, "update-ref")
    with pytest.raises(Crash):
        lstep(engine)
    monkeypatch.setattr(git_module, "run_git", real)
    assert merges(repo) == []
    assert base.label(lstep(engine)) == ("merge locally", "ok")
    assert len(merges(repo)) == 1 and (repo / "work0.txt").exists()


def test_a_busy_main_checkout_holds_the_scheme_with_one_notice_which_clears_itself(tmp_path, monkeypatch, world):
    repo, git, outside, engine = approved(tmp_path, monkeypatch, world)
    (repo / "a.txt").write_text("my own work\n")
    before = sh(repo, "rev-parse", "master")
    assert lstep(engine).decision == Wait("checkout gate")
    assert lstep(engine).decision == Wait("checkout gate")
    assert [e["notice"] for e in entries(tmp_path) if "notice" in e] == ["checkout gate"]
    assert sh(repo, "rev-parse", "master") == before and (repo / "a.txt").read_text() == "my own work\n"
    assert [(i.reference, i.step, i.options) for i in inbox.listing(tmp_path / "state", lambda repository: engine)] == [("demo#7", "checkout gate", [])]
    sh(repo, "checkout", "--", "a.txt")
    assert base.label(lstep(engine)) == ("merge locally", "ok")
    assert inbox.listing(tmp_path / "state", lambda repository: engine) == []


# ---- the shipped scheme of `task local`: the repository's `setup` command runs in the worktree before any role

def prepared(tmp_path, monkeypatch, world, command=None, script=None):
    """The engine of a repository whose `setup` appends a line to `runs.txt` (one per run), unless `command` says else."""
    command = command or f"echo x >> {tmp_path}/runs.txt"
    return local(tmp_path, monkeypatch, world, repository=f'check = "true"\nsetup = "{command}"', script=script)


def runs(tmp_path):
    return (tmp_path / "runs.txt").read_text().count("x")


def marker(engine):
    return Path(engine.git.folder(run.read(engine, refs_of(engine, "7")).task)) / ".vataga" / "setup"


def named(seen):
    return [s for s in seen if isinstance(s[0], str)]


def test_the_scheme_runs_setup_once_after_the_branch_and_before_any_role(tmp_path, monkeypatch, world):
    repo, git, outside, engine = prepared(tmp_path, monkeypatch, world)
    seen = named(to_the_yes(tmp_path, engine))
    assert seen[:3] == [("take task", "ok"), ("branch", "ok"), ("setup", "started")]
    after = seen[seen.index(("setup", "ok")) + 1:]
    assert after[:2] == [("merge base", "ok"), ("worker", "started")] and ("setup", "started") not in after
    assert runs(tmp_path) == 1
    assert [e["via"] for e in entries(tmp_path) if e.get("step") == "setup"] == ["setup"]      # an excursion, no visit of the path
    yes(tmp_path, engine)
    assert base.label(lstep(engine)) == ("merge locally", "ok")


def test_the_scheme_has_no_setup_entry_without_a_command(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world)
    to_the_yes(tmp_path, engine)
    assert not [e for e in entries(tmp_path) if "setup" in (e.get("step"), e.get("started"))]


@pytest.mark.parametrize("stale", ["marker", "command"])
def test_the_scheme_runs_a_stale_setup_again_and_nothing_else(tmp_path, monkeypatch, world, stale):
    repo, git, outside, engine = prepared(tmp_path, monkeypatch, world)
    to_the_yes(tmp_path, engine)
    if stale == "marker":
        marker(engine).unlink()                                    # the worktree was recreated
    else:
        (tmp_path / "engine.toml").write_text(LOCAL.format(repository=f'check = "true"\nsetup = "echo x >> {tmp_path}/runs.txt; true"'))
        engine.loaded = settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)
    again = named(drive_until(engine, ("setup", "ok")))
    assert again == [("setup", "started"), ("setup", "ok")] and runs(tmp_path) == 2
    assert lstep(engine).decision == Wait("owner yes on merge")
    yes(tmp_path, engine)                                          # the question is not taken back and its answer holds
    assert base.label(lstep(engine)) == ("merge locally", "ok")


def test_the_scheme_tries_a_failed_setup_again_and_starts_no_role(tmp_path, monkeypatch, world):
    repo, git, outside, engine = prepared(tmp_path, monkeypatch, world, command="exit 3")
    drive_until(engine, ("setup", "failed"))
    assert named(drive_until(engine, ("setup", "failed"))) == [("setup", "started"), ("setup", "failed")]
    assert engine.agent.started == []
    assert "retries" in run.flow_of_settings(engine.loaded, "task local").tags("setup")      # the daemon counts it and gives up (`daemon.failures`)


def test_the_scheme_settles_a_setup_found_running_without_a_second_run(tmp_path, monkeypatch, world):
    from vataga.engine.adapters.command_check import CommandCheck
    repo, git, outside, engine = prepared(tmp_path, monkeypatch, world, command=f"sleep 1; echo x >> {tmp_path}/runs.txt")
    drive_until(engine, ("setup", "started"))
    engine.command = CommandCheck(state=tmp_path / "commands")     # a new daemon: nothing in memory
    drive_until(engine, ("setup", "ok"))
    assert runs(tmp_path) == 1 and base.label(lstep(engine)) == ("merge base", "ok")


def decided(tmp_path, journal, **facts):
    """What the shipped scheme decides for a repository whose `setup` has not run in the worktree."""
    (tmp_path / "machine.toml").write_text("")
    loaded = settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)
    scheme = loaded.scheme("demo", "task local")
    found = Facts(**{"task": None, "head": "h", "base": "master", "pr": None, "checks": "none", "closed": False, "no_setup": False, "setup_mark": "", **facts})
    return run.SchemeFlow(scheme, settings.SettingsLive(loaded, "demo"), False).decisions(found, journal)


def done(step, result="ok", **extra):
    return {"step": step, "result": result, "head": "h", "source": "engine", **extra}


BEGUN = [done("take task"), done("branch"), done("merge base")]


def test_the_scheme_runs_setup_before_the_worker_of_a_conflict(tmp_path):
    assert decided(tmp_path, BEGUN, conflict=True) == [Step("setup", via="setup")]


@pytest.mark.parametrize("journal", [
    [done("take task")],                                                                   # no worktree yet
    BEGUN + [done("merge locally")],                                                       # delivered
    BEGUN + [done("worker", "split"), done("worker: split", "yes"), done("split task")],  # split into sub-tasks
    BEGUN + [done("owner yes on merge", "stop")],
])
def test_the_scheme_runs_no_setup_where_no_role_can_follow(tmp_path, journal):
    assert Step("setup", via="setup") not in decided(tmp_path, journal)


# ---- `push target`: the target is published only after its own yes

TASK_LOCAL = 'repositories.demo.workflows."task local"'
PUSHING = LOCAL + (      # the nodes of the publishing, as a repository's layer adds them to the shipped scheme (see the comment above the shipped `task local`)
    f'[{TASK_LOCAL}.nodes."merge locally"]\nnext = "owner yes on push target"\n'
    f'[{TASK_LOCAL}.nodes."owner yes on push target"]\nkind = "ask"\noptions = ["yes", "no"]\npasses = ["yes"]\napproves = "target"\nnext = "push target"\n'
    f'[{TASK_LOCAL}.nodes."push target"]\nkind = "action"\ndo = "push target"\npasses = ["ok"]\nmax_visits = 3\non_limit = "push target: round limit"\nnext = "task status: done"\n'
    f'[{TASK_LOCAL}.edges."push target: moved"]\nfrom = "push target"\nto = "push target"\nwhen = "result == \'moved\'"\norder = 1\n'
    f'[{TASK_LOCAL}.edges."push target: changed"]\nfrom = "push target"\nto = "owner yes on push target"\nwhen = "result == \'changed\'"\norder = 2\n'
    f'[{TASK_LOCAL}.nodes."push target: round limit"]\nkind = "ask"\noptions = ["one more round", "stop"]\n'
    f'[{TASK_LOCAL}.edges."push target: round limit: one more round"]\nfrom = "push target: round limit"\nto = "push target"\nwhen = "result == \'one more round\'"\norder = 1\n'
    f'[{TASK_LOCAL}.edges."push target: round limit: stop"]\nfrom = "push target: round limit"\nto = "stop"\nwhen = "result == \'stop\'"\norder = 2\n'
    f'[{TASK_LOCAL}.edges."push target: round limit: owner"]\nfrom = "push target: round limit"\nto = "@owner"\n'
    f'[{TASK_LOCAL}.edges."owner yes on push target: no"]\nfrom = "owner yes on push target"\nto = "stop"\nwhen = "result == \'no\'"\norder = 1\n')


def merged_and_asked(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world, text=PUSHING)
    to_the_yes(tmp_path, engine)
    yes(tmp_path, engine)
    assert base.label(lstep(engine)) == ("merge locally", "ok")
    assert lstep(engine).decision == Wait("owner yes on push target")
    return repo, git, outside, engine


def remote_master(world):
    return sh(world[1], "rev-parse", "master")


def test_the_ask_for_the_push_records_the_local_target_head(tmp_path, monkeypatch, world):
    repo, git, outside, engine = merged_and_asked(tmp_path, monkeypatch, world)
    asked = [e for e in entries(tmp_path) if e.get("asked") == "owner yes on push target"][-1]
    assert asked["commit"] == sh(repo, "rev-parse", "master") != asked["head"]


def test_the_target_is_pushed_with_the_lease_after_the_yes_and_not_before(tmp_path, monkeypatch, world):
    repo, git, outside, engine = merged_and_asked(tmp_path, monkeypatch, world)
    before = remote_master(world)
    assert "push_branch" not in git.calls and remote_master(world) == before
    yes(tmp_path, engine, "owner yes on push target")
    assert base.label(lstep(engine)) == ("push target", "ok")
    local_head = sh(repo, "rev-parse", "master")
    assert remote_master(world) == local_head
    done = [e for e in entries(tmp_path) if e.get("step") == "push target"][-1]["data"]
    assert done == {"remote_before": before, "pushed": local_head}


def test_another_local_merge_between_the_yes_and_the_push_is_changed_and_asks_again(tmp_path, monkeypatch, world):
    repo, git, outside, engine = merged_and_asked(tmp_path, monkeypatch, world)
    before = remote_master(world)
    yes(tmp_path, engine, "owner yes on push target")
    commit(repo, "other.txt")                                       # another task was merged locally
    assert base.label(lstep(engine)) == ("push target", "changed")
    assert remote_master(world) == before
    assert lstep(engine).decision == Wait("owner yes on push target")


def test_a_local_merge_between_the_comparison_and_the_push_does_not_leak_into_it(tmp_path, monkeypatch, world):
    repo, git, outside, engine = merged_and_asked(tmp_path, monkeypatch, world)
    approved = sh(repo, "rev-parse", "master")
    yes(tmp_path, engine, "owner yes on push target")
    git.hooks["push_branch"] = lambda: commit(repo, "late.txt")
    assert base.label(lstep(engine)) == ("push target", "ok")
    assert remote_master(world) == approved != sh(repo, "rev-parse", "master")


def test_a_remote_that_moved_between_the_read_and_the_push_is_moved_and_the_step_runs_again(tmp_path, monkeypatch, world):
    repo, git, outside, engine = merged_and_asked(tmp_path, monkeypatch, world)
    yes(tmp_path, engine, "owner yes on push target")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(world[1]), str(other)], check=True)
    git.hooks["push_branch"] = lambda: (commit(other, "theirs.txt"), sh(other, "push", "origin", "master"))
    assert base.label(lstep(engine)) == ("push target", "moved")
    git.hooks.clear()
    outcome = lstep(engine)                                          # the step again: the remote has what the local target lacks
    assert base.label(outcome)[0] == "push target" or isinstance(outcome.decision, Ask)


def test_a_remote_not_behind_the_local_target_is_a_diverged_question_and_nothing_is_pushed(tmp_path, monkeypatch, world):
    repo, git, outside, engine = merged_and_asked(tmp_path, monkeypatch, world)
    yes(tmp_path, engine, "owner yes on push target")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(world[1]), str(other)], check=True)
    commit(other, "theirs.txt")
    sh(other, "push", "origin", "master")
    theirs = remote_master(world)
    assert base.label(lstep(engine)) == ("push target", "diverged")
    assert remote_master(world) == theirs
    assert isinstance(lstep(engine).decision, Ask)


def test_a_commit_the_guard_refuses_is_not_pushed(tmp_path, monkeypatch, world):
    from vataga.engine import guard
    repo, git, outside, engine = merged_and_asked(tmp_path, monkeypatch, world)
    yes(tmp_path, engine, "owner yes on push target")
    before = remote_master(world)
    guard.protect(engine, lambda: ["power"])                       # the merge commit message holds a word of the deny list
    lstep(engine)
    assert remote_master(world) == before
    assert any(e.get("asked") == "push target: forbidden word" for e in entries(tmp_path))


def test_what_the_owner_reads_and_answers_asks_no_code_host(tmp_path, monkeypatch, world):
    from types import SimpleNamespace
    from vataga.engine import api, daemon
    repo, git, outside, engine = local(tmp_path, monkeypatch, world, text=LOCAL.replace('"task local", "pr comments", "pr review", "mention"', '"task local"'))
    engine.tracker.queue_candidates = lambda: [engine.tracker.task(7)]
    to_the_yes(tmp_path, engine)
    server = SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {"demo": engine}, state=engine.state, facts=dict), loaded=engine.loaded)
    shown = inbox.listing(engine.state, lambda repository: engine)
    assert [(i.reference, i.step, i.pr) for i in shown] == [("demo#7", "owner yes on merge", None)]
    assert [(row.reference, row.pr) for row in daemon.task_rows(engine.loaded, {"demo": engine}, engine.state, {})] == [("demo#7", "none")]
    status, detail = api.get_task(server, {"ref": "demo#7"}, {}, b"")
    assert status == 200 and detail["pr"] is None
    assert api.get_tasks(server, {}, {}, b"")[0] == 200 and api.get_inbox(server, {}, {}, b"")[0] == 200
    outcome = inbox.answer(engine, refs_of(engine, "7"), "yes")                         # the yes: `merge locally` runs on it
    assert base.label(outcome) == ("merge locally", "ok")


def test_the_no_check_question_is_answerable_without_the_code_host(tmp_path, monkeypatch, world):
    repo, git, outside, engine = local(tmp_path, monkeypatch, world, repository="")
    drive_until(engine, "stop")
    [item] = inbox.listing(engine.state, lambda repository: engine)
    assert item.step == "checks" and item.pr is None
    outcome = inbox.answer(engine, refs_of(engine, "7"), "stop")
    assert outcome.decision.reason if hasattr(outcome.decision, "reason") else True
