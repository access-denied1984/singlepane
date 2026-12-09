"""The action registry `ACTIONS` beside `STEPS` (singlepane/engine/run.py): every action points at the function the old tables call."""
import ast
from pathlib import Path
from types import SimpleNamespace

from singlepane.engine import run
from singlepane.engine.decide import RETARGET_STEP

RENAMED = {"take task": "set status", "task status: done": "set status", "tasks status: done": "members", "close tasks": "members"}
OLD_KINDS = ("git", "codehost", "tracker")
ASK_ONLY = {"yes"}      # `pass_owner_yes` records an ask step's yes by setting: an ask is no action of the registry


def old_action_steps():
    return {name for name, spec in run.STEPS.items() if spec.kind in OLD_KINDS}


def test_every_old_action_step_is_an_action_or_renamed():
    missing = {name for name in old_action_steps() if name not in run.ACTIONS}
    assert missing == set(RENAMED)
    assert all(target in run.ACTIONS for target in RENAMED.values())
    assert "pr branch" in run.ACTIONS
    assert {name: a.kind for name, a in run.ACTIONS.items() if a.kind not in OLD_KINDS} == {"setup": "command"}      # the one action that runs a process


def test_every_done_literal_is_a_declared_result():
    tree = ast.parse(Path(run.__file__).read_text())
    literals = {node.args[0].value for node in ast.walk(tree)
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Done" and node.args
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)}
    declared = set().union(*(action.results for action in run.ACTIONS.values())) | ASK_ONLY
    assert literals - declared == set()
    assert run.KEPT in run.ACTIONS["cleanup"].results


def test_each_action_calls_the_function_the_old_table_calls():
    for name, function in run.GIT.items():
        assert run.ACTIONS[name].run is function and run.ACTIONS[name].kind == "git"
        assert run.ACTIONS[name].recover is run.git_recover
    for name, function in run.HOST.items():
        key = "retarget" if name == RETARGET_STEP else name
        assert run.ACTIONS[key].run is function and run.ACTIONS[key].kind == "codehost"
        assert run.ACTIONS[key].recover is run.host_recover
    assert run.ACTIONS["set status"].run is run.run_set_status
    assert run.ACTIONS["close task"].run is run.run_close
    assert run.ACTIONS["split task"].run is run.run_split
    assert run.ACTIONS["members"].run is run.run_members
    for name in old_action_steps() & set(run.ACTIONS):
        spec, action = run.STEPS[name], run.ACTIONS[name]
        assert (action.needs_host, action.approved_by, action.consumes) == (spec.needs_host, spec.approved_by, spec.consumes)


class Works:
    def __init__(self):
        self.written = []

    def set_status(self, engine, facts, status):
        self.written.append(("status", status))

    def close(self, engine, facts, reason):
        self.written.append(("close", reason))


def test_set_status_reads_its_status_from_args():
    calls = []
    tracker = SimpleNamespace(set_status=lambda number, status: calls.append((number, status)))
    works = SimpleNamespace(set_status=lambda engine, facts, status: tracker.set_status(7, status))
    ctx = SimpleNamespace(works=works, engine=None, facts=None, args={"status": "taken"})
    assert run.run_set_status(ctx, "set status") == run.Done("ok")
    ctx.args = {"status": "done"}
    run.run_set_status(ctx, "set status")
    assert calls == [(7, "taken"), (7, "done")]


class Epic:
    def __init__(self):
        self.tasks = {n: SimpleNamespace(state="open", status="todo") for n in (1, 2)}
        self.wrote = []

    def task(self, number):
        return self.tasks[number]

    def set_status(self, number, status):
        self.tasks[number].status = status
        self.wrote.append(("status", number, status))

    def close(self, number, reason):
        self.tasks[number].state = "closed"
        self.wrote.append(("close", number))


def test_members_reads_what_from_args(monkeypatch):
    monkeypatch.setattr(run, "epic_members", lambda ctx: (1, 2))
    loaded = SimpleNamespace(repository_value=lambda repository, key: "done")
    tracker = Epic()
    ctx = SimpleNamespace(tracker=tracker, loaded=loaded, engine=SimpleNamespace(repository="demo"), args={"what": "done"})
    assert run.run_members(ctx, "members") == run.Done("ok")
    assert tracker.wrote == [("status", 1, "done"), ("status", 2, "done")]
    tracker = ctx.tracker = Epic()
    ctx.args = {"what": "closed"}
    run.run_members(ctx, "members")
    assert tracker.wrote == [("close", 1), ("close", 2)]


def test_git_branch_journals_the_target_only_when_asked_by_args(monkeypatch):
    made = []
    monkeypatch.setattr(run, "workspace", lambda ctx, base=None: made.append(base))
    facts = SimpleNamespace(epic=None, target="main", wanted=None)
    ctx = SimpleNamespace(task=object(), facts=facts, args={}, do="branch")
    assert run.git_branch(ctx, "branch") == run.Done("ok", {"target": "main"})
    ctx.do = "pr branch"
    assert run.git_branch(ctx, "pr branch") == run.Done("ok")
    ctx.args = {"journal_target": True}
    assert run.git_branch(ctx, "pr branch") == run.Done("ok", {"target": "main"})
    ctx.args, ctx.do = {"journal_target": False}, "branch"
    assert run.git_branch(ctx, "branch") == run.Done("ok")
    assert made == ["main", None, "main", None]


# ---- `checkout target`: a detached worktree at the head of the target of a run (an epic with no branch of its own)
import pytest   # noqa: E402

from singlepane.engine import works_on   # noqa: E402
from tests.engine.test_epic_workflow import EPIC_LOCAL, EPIC_REMOTE, NO_BRANCH_EPIC, EpicHarness, WideHost   # noqa: E402
from tests.engine.test_epic_branch import LOCAL_FLOW, PR_FLOW   # noqa: E402
from tests.engine.test_git_adapter import commit, run as sh, world   # noqa: E402,F401  (fixture)

CHECK = (("[repositories.demo]", '[repositories.demo]\ncheck = "true"'),)
COMMAND_EPIC = NO_BRANCH_EPIC[0][0], '[workflows.epic]\nneeds_epic_branch = false\nchecks_from = "command"\n'
LOCAL_NO_BRANCH = (("{more}", '[workflows."epic local"]\nneeds_epic_branch = false\n'),)


def remote_epic(tmp_path, monkeypatch, world, replace=NO_BRANCH_EPIC):   # noqa: F811
    return EpicHarness(tmp_path, monkeypatch, world, EPIC_REMOTE, PR_FLOW, host=WideHost, text_replace=replace)


def local_epic(tmp_path, monkeypatch, world):   # noqa: F811
    return EpicHarness(tmp_path, monkeypatch, world, EPIC_LOCAL, LOCAL_FLOW, host=WideHost, text_replace=LOCAL_NO_BRANCH)


def epic_ctx(h):
    journal = h.epic_journal()
    run.journal_target(h.engine, h.epic_ref, journal, journal.read())
    entries = journal.read()
    return run.Ctx(h.engine, h.epic_ref, journal, entries, works_on.WORKS_ON["epic"].facts(h.engine, h.epic_ref, entries))


def checkout(h):
    """`checkout target` run and journalled as the engine does; the `Done` and a fresh context."""
    ctx = epic_ctx(h)
    ctx.do = "checkout target"
    done = run.ACTIONS["checkout target"].run(ctx, "checkout target")
    run.record(ctx, "checkout target", done)
    return done, epic_ctx(h)


def test_checkout_target_is_a_git_action():
    assert run.ACTIONS["checkout target"].kind == "git"
    assert run.ACTIONS["checkout target"].results == {"ok", "no target"}


def test_detached_at_remote_target_head(tmp_path, monkeypatch, world):   # noqa: F811
    repo, origin, _ = world
    h = remote_epic(tmp_path, monkeypatch, world)
    commit(repo, "ahead.txt")        # local only: the remote target does not have it
    done, _ = checkout(h)
    folder = done.data["folder"]
    assert done.result == "ok"
    assert sh(folder, "rev-parse", "HEAD") == sh(origin, "rev-parse", "refs/heads/master") != sh(repo, "rev-parse", "master")
    assert sh(folder, "branch", "--show-current") == ""


def test_local_base_from_uses_local_head(tmp_path, monkeypatch, world):   # noqa: F811
    repo, _, _ = world
    h = local_epic(tmp_path, monkeypatch, world)
    commit(repo, "ahead.txt")
    done, _ = checkout(h)
    assert done.data["head"] == sh(repo, "rev-parse", "master")
    assert sh(done.data["folder"], "rev-parse", "HEAD") == done.data["head"]


def test_no_target_result(tmp_path, monkeypatch, world):   # noqa: F811
    h = remote_epic(tmp_path, monkeypatch, world)
    ctx = run.Ctx(h.engine, h.epic_ref, h.epic_journal(), [], works_on.WORKS_ON["epic"].facts(h.engine, h.epic_ref, []))
    done = run.ACTIONS["checkout target"].run(ctx, "checkout target")      # nothing journalled: no target
    assert done.result == "no target"


def test_recorded_head_and_folder(tmp_path, monkeypatch, world):   # noqa: F811
    _, origin, _ = world
    h = remote_epic(tmp_path, monkeypatch, world)
    done, _ = checkout(h)
    entry = [e for e in h.entries() if e.get("step") == "checkout target"][-1]
    assert entry["result"] == "ok"
    assert entry["data"] == {"head": sh(origin, "rev-parse", "refs/heads/master"), "folder": done.data["folder"]}


def test_later_role_runs_in_it(tmp_path, monkeypatch, world):   # noqa: F811
    h = remote_epic(tmp_path, monkeypatch, world)
    done, ctx = checkout(h)
    assert run.workspace(ctx) == done.data["folder"]


def test_command_check_runs_in_it(tmp_path, monkeypatch, world):   # noqa: F811
    h = remote_epic(tmp_path, monkeypatch, world, NO_BRANCH_EPIC[:0] + CHECK + (COMMAND_EPIC,))
    done, ctx = checkout(h)
    ctx.do = "checks"
    pending = run.ACTIONS["checks"].run(ctx, "checks")
    started = [e for e in ctx.journal.read() if e.get("started") == "checks"]
    assert started[-1]["folder"] == done.data["folder"]
    assert started[-1]["head"] == started[-1]["commit"] == done.data["head"]
    assert getattr(pending, "started", False)


def test_cleanup_removes_it(tmp_path, monkeypatch, world):   # noqa: F811
    h = remote_epic(tmp_path, monkeypatch, world)
    done, ctx = checkout(h)
    ctx.do = "cleanup"
    run.ACTIONS["cleanup"].run(ctx, "cleanup")      # the epic is not delivered: its own folder is kept, the checkout goes
    assert not Path(done.data["folder"]).exists()
    assert str(done.data["folder"]) not in sh(h.repo, "worktree", "list", "--porcelain")


def test_checkout_head_is_run_head(tmp_path, monkeypatch, world):   # noqa: F811
    h = remote_epic(tmp_path, monkeypatch, world, CHECK + (COMMAND_EPIC,))
    before = epic_ctx(h).facts
    assert before.head is None and before.commit is None
    done, ctx = checkout(h)
    assert ctx.facts.head == ctx.facts.commit == done.data["head"]
    ctx.do = "checks"
    assert isinstance(run.ACTIONS["checks"].run(ctx, "checks"), run.Pending)      # an enabled command check runs instead of `none`
    entry = [e for e in ctx.journal.read() if e.get("started") == "checks"][-1]
    assert entry["head"] == done.data["head"]


def test_qa_part_shows_the_check_of_the_checkout_head(tmp_path, monkeypatch, world):   # noqa: F811
    from singlepane.engine.qa_scenarios import Selection
    h = remote_epic(tmp_path, monkeypatch, world, CHECK + (COMMAND_EPIC,))
    done, ctx = checkout(h)
    ctx.do = "checks"
    run.ACTIONS["checks"].run(ctx, "checks")
    run.record(ctx, "checks", run.Done("passed", {"command": "true", "tail": "all fine"}, head=done.data["head"]))
    text = run.qa_text(epic_ctx(h), "qa", Selection())
    assert "Checks of this head: passed" in text and "Command: true" in text and "all fine" in text


def test_checkout_refuses_an_epic_with_a_branch_pair(tmp_path, monkeypatch, world):   # noqa: F811
    h = remote_epic(tmp_path, monkeypatch, world)
    h.epic_journal().append({"epic_branch": "epic/own", "target": "master"})
    ctx = epic_ctx(h)
    ctx.do = "checkout target"
    assert run.ACTIONS["checkout target"].run(ctx, "checkout target").result == "no target"
