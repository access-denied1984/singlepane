"""`SchemeFlow` (singlepane/engine/scheme_flow.py) and the choice of flow in `run.step` and the daemon."""
import copy
from types import SimpleNamespace

from singlepane.engine import daemon, flow as flow_module, pin, run, scheme_check
from singlepane.engine.decide import Workflow
from singlepane.engine.decisions import Ask, End, Step, Wait
from singlepane.engine.journal import Journal
from singlepane.engine.ports import Facts, Task
from singlepane.engine.refs import Ref
from singlepane.engine.scheme import parse
from singlepane.engine.scheme_flow import SchemeFlow
from tests.engine.golden import oracle
from tests.engine.test_run import REPOSITORY, TASK, build, journal as task_journal

TABLE = {
    "start": "work",
    "on_end": "cleanup",
    "again_when": "head",
    "nodes": {
        "work": {"kind": "role", "role": "worker", "tags": ["pr_summary"], "per": ["head"], "next": "owner yes on review"},
        "owner yes on review": {"kind": "ask", "options": ["yes", "no"], "passes": ["yes"], "shows": "draft", "auto_yes": "auto", "next": "post"},
        "post": {"kind": "action", "do": "post review", "passes": ["ok"], "next": "pause"},
        "pause": {"kind": "wait", "until": "members_not_ready", "next": "hold"},
        "hold": {"kind": "wait", "until": "checks == 'passed'", "interruptible": True, "next": "tell"},
        "tell": {"kind": "action", "do": "reply in threads", "passes": ["ok"], "next": "run it"},
        "run it": {"kind": "command", "run": ["true"], "passes": ["ok"], "next": "done"},
        "done": {"kind": "end", "reason": "done"},
        "cleanup": {"kind": "action", "do": "cleanup"},
    },
    "interrupts": {"gone": {"phase": "first", "when": "closed", "to": "done"}},
}


def scheme(**over):
    return parse("task", {**copy.deepcopy(TABLE), **over})


def facts(**kw):
    base = dict(task=Task(1, "a task", "open", None), head="h1", base="master", pr=None, checks="none", closed=False)
    return Facts(**{**base, **kw})


FLOW = SchemeFlow(scheme(), None, False)


def test_the_facade_methods_of_schemeflow():
    assert isinstance(FLOW, flow_module.Flow)
    assert FLOW.name == "task"
    assert FLOW.decisions(facts(), []) == [Step("work")]
    assert FLOW.round_of(facts(), []) == ([], None)
    assert [FLOW.node_kind(n) for n in ("work", "owner yes on review", "post", "run it", "pause", "done", "nope")] == \
        ["role", "ask", "codehost", "command", None, None, None]
    assert (FLOW.role_of_node("work"), FLOW.role_of_node("post")) == ("worker", "")
    assert FLOW.per_facts() == ("head",)
    assert (FLOW.per_of("work"), FLOW.per_of("post")) == (("head",), ())
    assert FLOW.per_first("head") == "work"
    assert FLOW.approver_of("post") == run.ACTIONS["post review"].approved_by == "owner yes on review"
    assert FLOW.approver_of("tell") == ""
    assert FLOW.approves("owner yes on review") == "head"
    assert (FLOW.consumes("owner yes on review"), FLOW.consumes("tell"), FLOW.consumes("post")) == ("draft", "replies", "draft")
    assert (FLOW.auto_yes("owner yes on review"), FLOW.auto_yes("work")) == ("auto", "")
    assert FLOW.tags("work") == frozenset({"pr_summary"}) and FLOW.tags("nope") == frozenset()
    assert FLOW.own_options("owner yes on review", {"options": {"x": 1}}) == ["yes", "no"]
    assert FLOW.own_options("work", {"options": {"x": 1}}) == ["x"]
    assert (FLOW.retryable("work"), FLOW.retryable("nope")) == (True, False)
    assert FLOW.repinnable() is True
    assert FLOW.reads("members_not_ready") and FLOW.reads("checks") and FLOW.reads("closed") and not FLOW.reads("conflict")
    assert FLOW.wakes(facts(members_open=(2,), members_in=(1,))) != FLOW.wakes(facts(members_open=(), members_in=(1,)))
    assert FLOW.needs_host() == scheme_check.needs_host(scheme()) and FLOW.needs_host()
    assert FLOW.again_when() == "head" and FLOW.on_end() == "cleanup"
    assert FLOW.waiting(Wait("pause")) and not FLOW.waiting(Wait("hold")) and not FLOW.waiting(Wait("stopping"))
    assert not FLOW.waiting(Step("pause"))
    assert FLOW.waits_on_fact(Wait("pause")) and FLOW.waits_on_fact(Wait("hold"))
    assert not FLOW.waits_on_fact(Wait("owner yes on review")) and not FLOW.waits_on_fact(Wait("stopping"))
    assert FLOW.replies() is True
    assert FLOW.active_tokens(facts(), []) == [""]


def test_flow_of_returns_a_workflow_for_the_old_format_and_a_schemeflow_for_a_scheme():
    old = SimpleNamespace(workflow=Workflow.from_settings(oracle.settings(), "task", run.STEPS), loaded=Loaded(None), repository=REPOSITORY)
    assert isinstance(run.flow_of(old, Ref(REPOSITORY, "task", "7", ""), []), Workflow)
    new = engine_of(scheme())
    found = run.flow_of(new, TASK, [])
    assert isinstance(found, SchemeFlow) and found.name == "task" and found.pinned is False


class Loaded:
    """The settings as far as the choice of a flow reads them."""

    def __init__(self, current):
        self.current = current

    def is_scheme(self, repository, workflow):
        return self.current is not None

    def scheme(self, repository, workflow):
        return self.current

    def value(self, key, default=None):
        return default

    def workflow_value(self, repository, workflow, key, default=None):
        return default

    def repository_value(self, repository, key):
        return None

    def names(self, table):
        return []


def engine_of(current, state=None):
    return SimpleNamespace(workflow=None, loaded=Loaded(current), repository=REPOSITORY, state=state)


def edge_scheme(target):
    t = copy.deepcopy(TABLE)
    del t["nodes"]["work"]["next"]
    t["edges"] = {"w": {"from": "work", "to": target}}
    return parse("task", t)


def test_a_task_started_before_an_edit_keeps_its_pinned_edge_and_a_new_task_gets_the_new_one():
    before, after = edge_scheme("owner yes on review"), edge_scheme("post")
    started = [{"scheme": pin.pin_record(before)}, {"step": "work", "result": "done", "head": "h1", "source": "role"}]
    engine = engine_of(after)
    old = run.flow_of(engine, TASK, started)
    assert old.pinned is True and old.scheme.edges == before.edges
    assert old.decisions(facts(), started)[0].step == "owner yes on review"
    fresh = run.flow_of(engine, TASK, [])
    assert fresh.pinned is False and fresh.scheme.edges == after.edges
    assert fresh.decisions(facts(), started[1:])[0] == Step("post")


def test_a_scheme_zero_journal_is_decided_on_the_current_scheme_and_pinned_at_its_next_write(tmp_path):
    current = parse("task", {"start": "owner", "nodes": {"owner": {"kind": "ask", "options": ["yes"]}}})
    world, agent, engine = build(tmp_path, workflow=SchemeFlow(current, None, False))
    seed = task_journal(tmp_path)
    seed.append({"step": "legacy", "result": "ok"})           # a round of scheme 0: no pin
    assert pin.pin_of(seed.read()) is None
    assert run.flow_of(engine, TASK, seed.read()).pinned is False
    run.step(engine, TASK)
    entries = task_journal(tmp_path).read()
    assert pin.pin_of(entries)["name"] == "task"
    assert [("scheme" in e, "asked" in e) for e in entries[-2:]] == [(True, False), (False, True)]


def test_a_pin_the_engine_cannot_serve_waits_with_one_notice(tmp_path):
    record = pin.pin_record(scheme())
    record["registry"] = pin.REGISTRY + 1
    journal = Journal(REPOSITORY, TASK.name(), tmp_path)
    journal.append({"scheme": record})
    engine = engine_of(scheme(), tmp_path)
    for _ in range(2):
        found = run.flow_of(engine, TASK, journal.read())
        assert found.decision == Wait("pin refused") and "registry" in found.note
    assert sum("notice" in e for e in journal.read()) == 1


def test_the_daemon_wakes_when_a_live_fact_a_condition_names_changes(tmp_path, monkeypatch):
    named = SchemeFlow(scheme(), None, False)
    plain = SchemeFlow(parse("task", {"start": "owner", "nodes": {"owner": {"kind": "ask", "options": ["yes"]}}}), None, False)
    assert plain.wakes(facts(members_open=(), members_in=(1,))) == plain.wakes(facts(members_open=(2,), members_in=(1,))) == ()
    for flow, expected in ((named, True), (plain, False)):
        engine = SimpleNamespace(workflow=flow, repository=REPOSITORY, state=tmp_path)
        seen = iter([facts(members_open=(), members_in=(1,)), facts(members_open=(2,), members_in=(1,))])
        known = SimpleNamespace(ref=TASK, fingerprint=None)
        poll = SimpleNamespace(journal=lambda e, r: SimpleNamespace(read=lambda: []), clock=lambda: 0, pr_of=lambda *a: None)
        monkeypatch.setattr(run, "read", lambda e, r, entries=None: next(seen))
        monkeypatch.setattr(run, "works_on_of", lambda e, r: SimpleNamespace(fingerprint=lambda f: ()))
        daemon.Daemon.changed(poll, engine, known)
        assert daemon.Daemon.changed(poll, engine, known) is expected


def test_fingerprint_changes_when_changed_paths_change():
    flow = SchemeFlow(scheme(nodes={**TABLE["nodes"], "hold": {"kind": "wait", "until": "touched('a/**')", "next": "tell"}}), None, False)
    assert flow.wakes(facts(changed_paths=("b",))) != flow.wakes(facts(changed_paths=("b", "a/new")))
    assert flow.wakes(facts(changed_paths=("b",))) == flow.wakes(facts(changed_paths=("b",)))
