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
