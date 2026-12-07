"""The scheme model (singlepane/engine/scheme.py): parse, shorthand, canonical form, digest."""
import json

import pytest

from singlepane.engine.scheme import Edge, Interrupt, ResetOn, Scheme, SchemeError, body, canonical, digest, from_body, parse


def table(**over):
    t = {
        "start": "work",
        "nodes": {
            "work": {"kind": "role", "role": "worker", "next": "review"},
            "review": {"kind": "role", "role": "reviewer", "passes": ["go"]},
            "done": {"kind": "end"},
        },
        "edges": {"review: go": {"from": "review", "to": "done", "when": "result == 'go'"}},
    }
    t.update(over)
    return t


def test_next_shorthand_expands_to_two_edges():
    s = parse("task", table())
    nxt = next(e for e in s.edges if e.id == "work: next")
    other = next(e for e in s.edges if e.id == "work: else")
    assert (nxt.from_, nxt.to, nxt.order, nxt.when) == ("work", "review", 1000, "passed()")
    assert (other.from_, other.to, other.order, other.when) == ("work", "@owner", 1001, "")
    assert [e.id for e in s.edges_from("work")] == ["work: next", "work: else"]


def test_a_node_with_its_own_default_gets_no_else():
    t = table()
    t["edges"]["work: own"] = {"from": "work", "to": "done"}
    s = parse("task", t)
    assert "work: else" not in {e.id for e in s.edges}
    assert "work: next" in {e.id for e in s.edges}


def test_next_on_a_wait_is_a_default_edge():
    t = table()
    t["nodes"]["pause"] = {"kind": "wait", "next": "done"}
    s = parse("task", t)
    e = next(e for e in s.edges if e.id == "pause: next")
    assert (e.when, e.to, e.from_) == ("", "done", "pause")
    assert "pause: else" not in {e.id for e in s.edges}


@pytest.mark.parametrize("kind", ["end", "fork", "join"])
def test_next_on_an_end_is_an_error(kind):
    t = table()
    t["nodes"]["x"] = {"kind": kind, "next": "done"}
    with pytest.raises(SchemeError) as e:
        parse("task", t)
    assert (e.value.path, e.value.key) == ("workflows.task.nodes.x", "next")


def test_a_node_with_next_and_nothing_to_pass_is_an_error():
    t = table()
    t["nodes"]["c"] = {"kind": "command", "run": ["true"], "next": "done"}
    with pytest.raises(SchemeError) as e:
        parse("task", t)
    assert e.value.key == "next"


def test_disabled_removes_an_edge_a_node_an_interrupt():
    t = table()
    t["nodes"]["gone"] = {"kind": "end", "disabled": True}
    t["edges"]["review: go"]["disabled"] = True
    t["interrupts"] = {
        "i1": {"phase": "first", "when": "true", "to": "done", "disabled": True},
        "i2": {"phase": "first", "when": "true", "to": "done"},
    }
    s = parse("task", t)
    assert "gone" not in s.nodes
    assert "review: go" not in {e.id for e in s.edges}
    assert [i.id for i in s.interrupts] == ["i2"]


@pytest.mark.parametrize("where", ["nodes", "edges", "interrupts"])
def test_ids_with_a_dot_are_refused(where):
    t = table()
    t.setdefault(where, {})["a.b"] = {"kind": "end", "from": "work", "to": "done", "phase": "first", "when": "true"}
    with pytest.raises(SchemeError) as e:
        parse("task", t)
    assert e.value.path == f"workflows.task.{where}.a.b"


def test_a_missing_start_unknown_kind_and_unknown_key_are_refused():
    t = table()
    del t["start"]
    with pytest.raises(SchemeError) as e:
        parse("task", t)
    assert e.value.key == "start"
    t = table()
    t["nodes"]["work"]["kind"] = "banana"
    with pytest.raises(SchemeError) as e:
        parse("task", t)
    assert (e.value.path, e.value.key) == ("workflows.task.nodes.work", "kind")
    t = table()
    t["nodes"]["work"]["steps"] = 1
    with pytest.raises(SchemeError) as e:
        parse("task", t)
    assert (e.value.path, e.value.key) == ("workflows.task.nodes.work", "steps")
    with pytest.raises(SchemeError):
        parse("task", table(bogus=1))


def test_the_digest_ignores_key_order_and_changes_with_a_when():
    a = parse("task", table())
    t = table()
    t["nodes"] = dict(reversed(list(t["nodes"].items())))
    assert digest(parse("task", t)) == digest(a)
    assert len(digest(a)) == 16
    t = table()
    t["edges"]["review: go"]["when"] = "result == 'no_go'"
    assert digest(parse("task", t)) != digest(a)
    assert canonical(a) == json.dumps(body(a), sort_keys=True, separators=(",", ":"))


def test_body_round_trips():
    t = table()
    t["nodes"]["work"].update(tags=["a", "b"], timeout=5, args={"k": [1]})
    t["nodes"]["j"] = {"kind": "join", "join": {"of": "f"}}
    t["nodes"]["f"] = {"kind": "fork"}
    t["interrupts"] = {"i": {"phase": "before", "when": "true", "to": "done", "order": 2, "return": True, "reset_on": {"node": "work", "result": "x", "clean": False}}}
    t["on_end"] = "cleanup"
    s = parse("task", t)
    assert s.nodes["j"].join_of == "f"
    assert s.interrupts[0].return_ and s.interrupts[0].reset_on == ResetOn("work", "x", False)
    assert from_body("task", json.loads(canonical(s))) == s
    assert from_body("task", body(s)) == s
    assert isinstance(s, Scheme) and isinstance(s.edges[0], Edge) and isinstance(s.interrupts[0], Interrupt)


def test_edges_from_orders_guarded_then_default():
    t = table()
    t["edges"] = {
        "d": {"from": "review", "to": "done", "order": -5},
        "b": {"from": "review", "to": "done", "when": "true", "order": 1},
        "a": {"from": "review", "to": "done", "when": "true", "order": 1},
        "c": {"from": "review", "to": "done", "when": "true"},
    }
    assert [e.id for e in parse("task", t).edges_from("review")] == ["c", "a", "b", "d"]


def test_a_malformed_when_is_a_scheme_error_naming_the_edge():
    t = table()
    t["edges"]["review: go"]["when"] = "result =="
    with pytest.raises(SchemeError) as e:
        parse("task", t)
    assert (e.value.path, e.value.key) == ("workflows.task.edges.review: go", "when")
    for key, where in (("until", "work"), ("done_when", "work")):
        t = table()
        t["nodes"][where][key] = "(("
        with pytest.raises(SchemeError) as e:
            parse("task", t)
        assert e.value.key == key
    with pytest.raises(SchemeError) as e:
        parse("task", table(starts_when="&&"))
    assert e.value.key == "starts_when"


def test_kind_or_is_refused_as_deferred():
    t = table()
    t["nodes"]["x"] = {"kind": "or"}
    with pytest.raises(SchemeError) as e:
        parse("task", t)
    assert "deferred" in str(e.value) and "spec §7" in str(e.value)
