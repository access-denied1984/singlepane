"""The inbox, `works_on`, the daemon and the settings read a workflow only through the `Flow` facade (singlepane/engine/flow.py)."""
from types import SimpleNamespace

import pytest

from singlepane.engine import daemon, inbox, run, settings as settings_module, works_on
from singlepane.engine.decide import Workflow
from singlepane.engine.ports import Facts, IncompleteRead, Pr, Task
from singlepane.engine.refs import Ref
from tests.engine.golden import oracle


def build(name):
    return Workflow.from_settings(oracle.settings(), name, run.STEPS)


class StubFlow:
    """A flow that is not a `Workflow`: it answers what the consumers ask, nothing else."""
    name = "stub"

    def __init__(self, options=("alpha",), retry=False, per=("threads",), round_=None, on_end="tidy", read=()):
        self.options, self.retry, self.per, self.round_, self.end, self.read = list(options), retry, per, round_ or [], on_end, read

    def own_options(self, node, asked): return list(self.options)
    def retryable(self, node): return self.retry
    def per_facts(self): return self.per
    def round_of(self, facts, entries): return self.round_, None
    def on_end(self): return self.end
    def needs_host(self): return ("stubbed_method",)
    def reads(self, fact): return fact in self.read


def test_inbox_options_come_from_the_flow():
    engine = SimpleNamespace(loaded=SimpleNamespace(value=lambda key, default=None: ["retry", "stop"]))
    asked = {"asked": "merge"}
    assert inbox.actions_of(engine, StubFlow(retry=False), asked) == ["stop"]
    assert inbox.actions_of(engine, StubFlow(retry=True), asked) == ["retry", "stop"]
    assert inbox.own_options(StubFlow(options=("x", "y")), asked) == ["x", "y"]


def test_stale_fact_reads_per_facts_and_the_round_through_the_flow(monkeypatch):
    seen = []
    monkeypatch.setattr(run, "read", lambda engine, ref, entries: Facts(task=None, head="h", base="b", pr=None, checks="none", closed=False))
    monkeypatch.setattr(run, "approved_commit", lambda *a: "c")
    monkeypatch.setattr(inbox, "workflow_of", lambda engine, ref: StubFlow(round_=[{"step": "marker"}]))
    probe = lambda facts, rnd: seen.append(rnd) or "now"
    probe.answers_stale = True
    monkeypatch.setitem(inbox.PER, "threads", probe)
    asked = {"asked": "merge", "commit": "c", "head": "h", "per": {"threads": "before"}}
    assert inbox.stale_fact(SimpleNamespace(), None, asked, []) == "threads"
    assert seen == [[{"step": "marker"}]]


def engine_for(flow, threads):
    loaded = oracle.settings()
    host = SimpleNamespace(threads=threads, me=lambda: "me")
    return SimpleNamespace(
        loaded=loaded, repository="demo", workflow=flow, host=host, git=SimpleNamespace(branch=lambda task: "b", main_checkout=lambda: "",
                                                                                        checkout_busy=lambda *a: False),
        tracker=SimpleNamespace(task=lambda n: Task(n, "t", "open", None)), state=None)


def task_ref(workflow):
    return Ref("demo", workflow, "7")


def stub_reads(monkeypatch):
    found = Facts(task=Task(7, "t", "open", None), head="h", base="b", pr=9, checks="none", closed=False, target="master")
    monkeypatch.setattr(works_on, "read_facts", lambda *a, **k: found)
    monkeypatch.setattr(works_on.epics, "route", lambda *a, **k: None)
    monkeypatch.setattr(works_on, "journalled_target", lambda flow, entries: "master")


@pytest.mark.parametrize("workflow, calls", [("task local", 0), ("task", 1)])
def test_a_live_fact_is_read_only_when_the_flow_names_it(monkeypatch, workflow, calls):
    stub_reads(monkeypatch)
    counted = []
    engine = engine_for(build(workflow), lambda number: counted.append(number) or [])
    works_on.task_facts(engine, task_ref(workflow), [])
    assert len(counted) == calls


def test_a_flow_that_does_not_read_a_fact_is_not_asked_for_it(monkeypatch):
    stub_reads(monkeypatch)
    counted = []
    engine = engine_for(build("task"), lambda number: counted.append(number) or [])
    monkeypatch.setattr(run, "workflow_of", lambda engine, ref: StubFlow(read=()))
    works_on.task_facts(engine, task_ref("task"), [])
    assert counted == []
    monkeypatch.setattr(run, "workflow_of", lambda engine, ref: StubFlow(read=("needs_work",)))
    works_on.task_facts(engine, task_ref("task"), [])
    assert len(counted) == 1


def test_an_unreadable_live_fact_decides_nothing():
    def broken(number):
        raise IncompleteRead("threads")
    host = SimpleNamespace(pr=lambda n: Pr(n, "open", "h", "master", "b", "https://pr", commits=1), threads=broken, me=lambda: "me")
    engine = SimpleNamespace(host=host, git=None, loaded=oracle.settings(), repository="demo")
    with pytest.raises(IncompleteRead):
        works_on.pr_facts(engine, task_ref("pr comments"), [])


def test_check_host_uses_the_flows_needs_host(monkeypatch):
    found = settings_module.Settings({}, {}, None)
    failed = []
    monkeypatch.setattr(settings_module.Settings, "fail", lambda self, path, message, repository=None: failed.append(message))
    monkeypatch.setattr(settings_module.Settings, "workflow_value", lambda self, repository, name, key, default=None: default)
    monkeypatch.setattr(settings_module.Settings, "repository_value", lambda self, repository, key, default=None: "forge")
    monkeypatch.setattr(run, "flow_of_settings", lambda loaded, name, repository=None: StubFlow())
    monkeypatch.setattr("singlepane.engine.refs.enabled", lambda loaded, repository: ["task"])
    monkeypatch.setattr("singlepane.engine.trackers.host_supports", lambda loaded, repository: {"checks"})
    found.check_host("demo")
    assert len(failed) == 1 and "stubbed_method" in failed[0] and "'task'" in failed[0]
