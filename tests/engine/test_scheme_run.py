"""The runner on a scheme workflow: action nodes by the registry, the `on_end` action, `auto_yes` and `approves` (vataga/engine/run.py).

The workflow is `probe` (tests/schemes/probe.toml), a machine-layer scheme, on the fakes of test_run.py.
"""
from vataga import shipped
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga.engine import inbox, run, scheme, settings
from vataga.engine.decisions import End, Wait
from vataga.engine.refs import Ref
from vataga.engine.scheme_flow import SchemeFlow
from tests.engine.test_run import REPOSITORY, Crash, build, label

PROBE = (Path(__file__).parents[1] / "schemes" / "probe.toml").read_text()
HEADER = '[workflows."probe"]\n'
REF = Ref(REPOSITORY, "probe", "7", "p-")
MERGE_ASK = "owner yes on merge"
SCRIPT = {"worker": [("done", {})], "reviewer": [("go", {})]}


def load(tmp_path, text=PROBE, repository=""):
    """The settings with `text` as the scheme `probe` of the machine layer; `repository` are lines of the repository's table."""
    text = text.replace(HEADER, HEADER + 'works_on = "task"\nprefix = "p-"\nid_pattern = "[0-9]+"\n', 1)
    (tmp_path / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repository_defaults]\nworkflows = ["probe"]\n[repositories.{REPOSITORY}]\npath = "/x"\n{repository}{text}')
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def probe(tmp_path, text=PROBE, script=SCRIPT, repository=""):
    world, agent, engine = build(tmp_path, script)
    engine.loaded = load(tmp_path, text, repository)
    return world, agent, engine


def journal(engine):
    return run.Journal(REPOSITORY, REF.name(), engine.state).read()


def steps(engine, count):
    return [label(run.step(engine, REF)) for _ in range(count)]


def to_the_merge_ask(engine):
    """Every step up to and with the one that finds the owner's yes wanted."""
    for _ in range(20):
        outcome = run.step(engine, REF)
        if outcome.decision == Wait(MERGE_ASK):
            return outcome
    raise AssertionError(f"no ask: {journal(engine)}")


def results(engine, step):
    return [e["result"] for e in journal(engine) if e.get("step") == step]


# ---- actions

@pytest.mark.parametrize("status", ["taken", "queue"])        # "queue": no step name of the engine says it, only the node's args
def test_a_node_with_do_and_args_runs_the_registered_action(tmp_path, status):
    world, agent, engine = probe(tmp_path, PROBE.replace('status = "taken"', f'status = "{status}"'))
    assert steps(engine, 1) == [("take task", "ok")]
    assert world.statuses == [status] and world.status == status


def test_a_started_action_is_settled_by_its_recover(tmp_path, monkeypatch):
    seen = []

    def recover(ctx, node, started):
        seen.append((node, dict(ctx.args), len(started)))
        return run.Done("ok")

    def die(ctx, node):
        raise Crash()

    monkeypatch.setitem(run.ACTIONS, "set status", replace(run.ACTIONS["set status"], run=die, recover=recover))
    world, agent, engine = probe(tmp_path)
    with pytest.raises(Crash):
        run.step(engine, REF)
    assert steps(engine, 1) == [("take task", "ok")]
    assert seen == [("take task", {"status": "taken"}, 1)] and results(engine, "take task") == ["ok"]


def test_a_node_named_other_than_its_action_is_recovered_as_the_action(tmp_path):
    text = PROBE.replace('"open PR"', '"publish"').replace('do = "publish"', 'do = "open PR"')
    world, agent, engine = probe(tmp_path, text)
    world.crash = "open_pr"
    with pytest.raises(Crash):
        steps(engine, 20)
    world.crash = None
    outcome = run.step(engine, REF)
    assert label(outcome) == ("publish", "ok") and outcome.note == "found PR #12" and world.created == 1


def test_an_action_reads_what_it_consumes_from_the_flow_not_from_its_node_name():
    table = {"start": "answer", "nodes": {"answer": {"kind": "action", "do": "reply in threads"},
                                          "close threads": {"kind": "action", "do": "resolve threads"}}}
    flow = SchemeFlow(scheme.parse("w", table), None, False)
    ctx = SimpleNamespace(flow=flow, loaded=SimpleNamespace(names=lambda table: ()), entries=[])
    for node, do in (("answer", "reply in threads"), ("close threads", "resolve threads")):
        assert isinstance(run.ACTIONS[do].run(ctx, node), run.Aborted)


def test_a_review_is_posted_by_a_node_of_any_name():
    table = {"start": "send", "nodes": {"send": {"kind": "action", "do": "post review"},
                                        "checkout": {"kind": "action", "do": "review checkout", "tags": ["head_made"]}}}
    posted = []
    host = SimpleNamespace(pr=lambda number: SimpleNamespace(state="open", head="h1"),
                           post_review=lambda pr, head, draft, marker: posted.append(draft) or "r1")
    ctx = SimpleNamespace(flow=SchemeFlow(scheme.parse("w", table), None, False), host=host, ref=REF, entries=[],
                          loaded=SimpleNamespace(names=lambda table: ("critic",)), facts=SimpleNamespace(pr=3, head="h1"),
                          round=[{"step": "checkout", "result": "ok", "head": "h1"}, {"step": "critic", "data": {"draft": {"body": "b"}}}])
    assert run.ACTIONS["post review"].run(ctx, "send").result == "ok" and posted == [{"body": "b"}]


@pytest.mark.parametrize("node, do, data", [("checkout", "branch", {"target": "main"}), ("branch", "pr branch", {})])
def test_the_target_is_journalled_by_the_action_of_the_node_not_by_its_name(monkeypatch, node, do, data):
    monkeypatch.setattr(run, "workspace", lambda ctx, base=None: None)
    flow = SchemeFlow(scheme.parse("w", {"start": node, "nodes": {node: {"kind": "action", "do": do}}}), None, False)
    ctx = SimpleNamespace(flow=flow, task=object(), facts=SimpleNamespace(epic=None, target="main", wanted=None))
    done = run.executor(ctx, node).run(ctx, node)
    assert done.result == "ok" and (done.data or {}) == data


# ---- the end

def stop_at_the_merge_ask(engine):
    to_the_merge_ask(engine)
    inbox.record(engine, REF, "stop")


def test_stop_ends_and_the_on_end_action_runs_once(tmp_path):
    world, agent, engine = probe(tmp_path)
    stop_at_the_merge_ask(engine)
    outcomes = [run.step(engine, REF) for _ in range(3)]
    assert {o.decision for o in outcomes} == {End(f"{MERGE_ASK}: stop")}
    assert world.cleanups == 1 and results(engine, "cleanup") == ["ok"] and not world.merged


@pytest.mark.parametrize("again", ["", 'again_when = "head"\n'])
def test_an_on_end_action_of_another_name_gets_no_args_and_runs_once(tmp_path, monkeypatch, again):
    seen = []

    def tidy(ctx, node):
        seen.append((node, dict(ctx.args)))
        return run.Done("ok")

    monkeypatch.setitem(run.ACTIONS, "tidy", run.Action("git", tidy, results=frozenset({"ok"})))
    text = PROBE.replace('on_end = "cleanup"\n', f'on_end = "tidy"\n{again}')
    world, agent, engine = probe(tmp_path, text)
    stop_at_the_merge_ask(engine)
    steps(engine, 3)
    assert seen == [("tidy", {})] and results(engine, "tidy") == ["ok"] and world.cleanups == 0
    assert [e["started"] for e in journal(engine) if e.get("started") == "tidy"] == ["tidy"]
    assert len([e for e in journal(engine) if "ended" in e]) == 1


def test_a_started_on_end_action_is_settled_by_its_recover(tmp_path, monkeypatch):
    seen = []

    def die(ctx, node):
        raise Crash()

    def recover(ctx, node, started):
        seen.append((node, dict(ctx.args)))
        return run.Done("ok")

    monkeypatch.setitem(run.ACTIONS, "cleanup", replace(run.ACTIONS["cleanup"], run=die, recover=recover))
    world, agent, engine = probe(tmp_path)
    stop_at_the_merge_ask(engine)
    with pytest.raises(Crash):
        run.step(engine, REF)
    assert steps(engine, 1) == [("cleanup", "ok")] and seen == [("cleanup", {})]


def test_a_scheme_without_on_end_runs_nothing_at_its_end(tmp_path):
    world, agent, engine = probe(tmp_path, PROBE.replace('on_end = "cleanup"\n', ""))
    stop_at_the_merge_ask(engine)
    assert run.step(engine, REF).decision == End(f"{MERGE_ASK}: stop")
    assert world.cleanups == 0 and not [e for e in journal(engine) if e.get("started") == ""]


def test_an_on_end_that_names_no_action_is_refused_by_name(tmp_path):
    world, agent, engine = probe(tmp_path, PROBE.replace('on_end = "cleanup"\n', 'on_end = "sweep"\n'))
    stop_at_the_merge_ask(engine)
    with pytest.raises(ValueError, match="no step kind for 'sweep'"):
        run.step(engine, REF)


# ---- the owner's yes

def test_auto_yes_passes_the_ask_by_the_repository_setting_and_a_flip_takes_effect_without_repin(tmp_path):
    world, agent, engine = probe(tmp_path)
    to_the_merge_ask(engine)
    assert results(engine, MERGE_ASK) == []
    engine.loaded = load(tmp_path, repository="merge_without_owner = true\n")
    assert steps(engine, 1) == [(MERGE_ASK, "yes")]
    entry = [e for e in journal(engine) if e.get("step") == MERGE_ASK][0]
    assert entry["source"] == "setting" and entry["head"] == world.remote[world.branch]
    assert len([e for e in journal(engine) if "scheme" in e]) == 1
    assert steps(engine, 1) == [("merge", "ok")] and world.merged


@pytest.mark.parametrize("approves, commit", [("head", "c1"), ("target", "t1")])
def test_approved_commit_follows_the_approves_key_of_the_node(tmp_path, approves, commit):
    node = f'[workflows."probe".nodes."{MERGE_ASK}"]\nkind = "ask"\n'
    text = PROBE.replace(node, f'{node}approves = "{approves}"\n')
    world, agent, engine = probe(tmp_path, text)
    target = {"head": "t1"}
    engine.git.branch_head = lambda branch, where: target["head"]
    to_the_merge_ask(engine)
    asked = inbox.open_ask(journal(engine))
    assert asked["commit"] == commit
    assert inbox.stale_fact(engine, REF, asked, journal(engine)) is None
    other = "target" if approves == "head" else "head"      # the settings change: the pinned node still says what was approved
    engine.loaded = load(tmp_path, PROBE.replace(node, f'{node}approves = "{other}"\n'))
    assert inbox.stale_fact(engine, REF, asked, journal(engine)) is None
    target["head"] = "t2"
    assert inbox.stale_fact(engine, REF, asked, journal(engine)) == ("commit" if approves == "target" else None)


def test_a_pin_this_engine_cannot_serve_leaves_the_current_scheme_to_compare_with(tmp_path):
    world, agent, engine = probe(tmp_path)
    to_the_merge_ask(engine)
    entries = journal(engine)
    newer = [{"scheme": {**e["scheme"], "registry": 999}} if "scheme" in e else e for e in entries]
    assert inbox.stale_fact(engine, REF, inbox.open_ask(entries), newer) is None
