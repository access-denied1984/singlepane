"""Replay of a round onto a scheme (singlepane/engine/replay.py) and the journal facts (journal_facts.py)."""
import pytest

from singlepane.engine import journal_facts  # noqa: F401  (registers the facts)
from singlepane.engine.fact_registry import FACTS
from singlepane.engine.replay import Replay, Visit, replay
from singlepane.engine.scheme import parse


class FakeLive:
    def __init__(self, passes=None, settings=None):
        self._passes, self._settings = passes or {}, settings or {}

    def passes(self, role):
        return frozenset(self._passes.get(role, ()))

    def rounds(self, role):
        return None

    def setting(self, key):
        return self._settings.get(key)

    def setting_known(self, key):
        return key in self._settings


def scheme(**over):
    t = {
        "start": "take",
        "on_end": "tidy",
        "nodes": {
            "take": {"kind": "action", "do": "take"},
            "worker": {"kind": "role", "role": "worker", "tags": ["write"]},
            "push": {"kind": "action", "do": "push"},
            "reviewer": {"kind": "role", "role": "reviewer", "passes": ["go"], "tags": ["review"]},
            "critic": {"kind": "role", "role": "critic", "tags": ["review"]},
            "reviewer: round limit": {"kind": "ask", "options": ["stop", "go on"]},
            "tidy": {"kind": "action", "do": "cleanup"},
            "done": {"kind": "end"},
        },
        "edges": {"a": {"from": "take", "to": "worker"}},
    }
    t.update(over)
    return parse("task", t)


def run(entries, live=None, s=None):
    return replay(s or scheme(), entries, live or FakeLive({"worker": ["ok"]}))


def fact(name, r, *args):
    return FACTS[name].read(r, *args)


def step(name, result, **more):
    return {"step": name, "result": result, **more}


CUT = [step("take", "ok"), step("worker", "ok"), step("push", "ok"), step("reviewer", "no_go"), step("worker", "ok")]


def test_a_node_visited_again_cuts_the_path_back():
    r = run(CUT)
    assert [v.node for v in r.path] == ["take", "worker"]
    assert r.path[-1] == Visit("worker", CUT[4], 4)
    assert r.visits("worker") == 2
    assert not r.on_path("push") and r.on_path("take")
    assert [e["result"] for e in r.history("reviewer")] == ["no_go"]      # a cut entry stays in the history
    assert r.latest("reviewer") is None


def test_retry_cuts_and_zeroes():
    r = run(CUT[:4] + [{"step": "worker", "result": "retry", "action": "retry"}])
    assert [v.node for v in r.path] == ["take"]
    assert r.visits("worker") == 0
    assert len(r.history("worker")) == 1
    assert run(CUT[:4] + [{"step": "worker", "action": "retry"}, step("worker", "ok")]).visits("worker") == 1


def test_stop_ends():
    r = run(CUT[:2] + [{"action": "stop", "reason": "stopped by the owner"}, step("push", "ok")])
    assert r.ended == "stopped by the owner"
    assert [v.node for v in r.path] == ["take", "worker"]
    assert run(CUT).ended is None


def test_owner_answer_shapes_b_and_c_map_to_the_ask_node():
    b = run([{"step": "reviewer", "answer": "stop", "result": "round limit"}])
    c = run([{"step": "reviewer: round limit", "result": "stop"}])
    for r in (b, c):
        assert r.on_path("reviewer: round limit")
        assert r.latest("reviewer: round limit")["result"] == "stop"
        assert not r.on_path("reviewer")
    assert run([{"step": "reviewer", "answer": "go on"}]).latest("reviewer")["result"] == "go on"


def test_unknown_entries_are_ignored():
    junk = [{"started": "worker"}, {"asked": "reviewer: round limit", "options": {}}, {"scheme": "abc", "repin": True},
            {"token": "t1", "via": "x", "role": "worker"}, {"notice": "hi"}, {"ended": "done"}, {"run": "r"},
            {"step": "no such node", "result": "ok"}, {"step": 5}, {}, "torn", None, {"step": "worker", "token": "t1", "result": "ok"}]
    r = run(junk)
    assert [v.node for v in r.path] == ["worker"]
    assert r.visits("worker") == 1
    assert r.node_of({"step": "no such node"}) is None and r.node_of({"started": "worker"}) is None


def test_passed_uses_node_passes_else_live_role_passes():
    entries = [step("worker", "ok"), step("reviewer", "go"), step("critic", "fine")]
    r = run(entries, FakeLive({"worker": ["ok"], "critic": ["fine"]}))
    assert r.passed("reviewer") and r.passed("worker") and r.passed("critic")
    r = run([step("worker", "bad"), step("reviewer", "ok")], FakeLive({"worker": ["ok"], "reviewer": ["ok"]}))
    assert not r.passed("worker")
    assert not r.passed("reviewer")      # the node's own passes win over the live ones
    assert not r.passed("critic")        # not visited


def test_result_and_passed_facts():
    r = run([step("worker", "ok"), step("reviewer", "no_go")])
    assert fact("result", r, "reviewer") == "no_go"
    assert fact("result", r, "critic") == ""
    assert fact("passed", r, "worker") is True and fact("passed", r, "reviewer") is False


def test_visits_and_data_facts():
    r = run([step("worker", "ok", data={"topic": "a"}), step("worker", "ok", data={"topic": "b"})])
    assert fact("visits", r, "worker") == 2
    assert fact("data", r, "worker", "topic") == "b"
    assert fact("data", r, "worker", "none") is None
    assert fact("data", r, "critic", "topic") is None


def test_after_abort_is_about_the_latest_visit_of_the_node():
    abort = {"aborted": "push"}
    assert fact("after_abort", run([abort, step("push", "ok")]), "push") is True
    assert fact("after_abort", run([abort, step("worker", "ok"), step("push", "ok")]), "push") is True
    assert fact("after_abort", run([step("push", "ok")]), "push") is False
    assert fact("after_abort", run([abort]), "push") is False      # no visit yet
    assert fact("after_abort", run([abort, step("push", "ok"), step("push", "ok")]), "push") is False
    assert fact("after_abort", run([step("push", "ok"), abort]), "push") is False      # the abort follows the visit
    assert fact("after_abort", run([step("push", "ok"), abort, step("push", "ok", via="x")]), "push") is False
    assert fact("after_abort", run([abort, step("push", "ok", via="x"), step("push", "ok")]), "push") is False      # the excursion took it
    assert fact("after_abort", run([{"aborted": "worker"}, step("push", "ok")]), "push") is False


def test_repeats_on_data_topic():
    def made(*topics):
        return run([step("critic", "no_go", data={"topic": t} if t is not None else {}) for t in topics])
    assert fact("repeats", made("a", "a"), "critic", "topic") is True
    assert fact("repeats", made("a", "b"), "critic", "topic") is False
    assert fact("repeats", made("a"), "critic", "topic") is False
    assert fact("repeats", made("", ""), "critic", "topic") is False
    assert fact("repeats", made(None, None), "critic", "topic") is False
    assert fact("repeats", made("a", "b", "b"), "critic", "topic") is True


def test_visited_reached_and_passed_any_over_tags():
    live = FakeLive({"worker": ["ok"], "critic": ["fine"]})
    r = run([step("worker", "failed"), step("critic", "no_go")], live)
    assert fact("visited", r, "write") is True and fact("visited", r, "review") is True and fact("visited", r, "other") is False
    assert fact("reached", r, "write") is False      # its latest result is `failed`
    assert fact("reached", r, "review") is True
    assert fact("passed_any", r, "review") is False
    r = run([step("worker", "ok"), step("critic", "fine")], live)
    assert fact("passed_any", r, "review") is True and fact("passed_any", r, "write") is True
    assert fact("passed_any", r, "other") is False


def test_begun_and_cleaned_and_setting():
    assert fact("begun", run([])) is False
    assert fact("begun", run([step("tidy", "ok")])) is False      # the on_end node alone is no round
    assert fact("begun", run([step("worker", "ok")])) is True
    assert fact("cleaned", run([step("tidy", "ok")])) is True
    assert fact("cleaned", run([step("tidy", "kept")])) is True
    assert fact("cleaned", run([step("tidy", "failed")])) is False
    assert fact("cleaned", run([step("worker", "ok")])) is False
    r = run([], FakeLive(settings={"k": "v"}))
    assert fact("setting", r, "k") == "v"


@pytest.mark.parametrize("name", ["result", "passed", "visits", "data", "repeats", "visited", "reached", "passed_any", "begun", "cleaned", "setting", "waiting", "after_abort"])
def test_every_journal_fact_is_registered(name):
    assert FACTS[name].kind == "journal"
