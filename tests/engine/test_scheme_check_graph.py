"""The scheme check, the graph part (singlepane/engine/scheme_check.py): one failing scheme per check."""
from singlepane.engine.scheme import parse
from singlepane.engine.scheme_check import Problem, check_graph


class FakeLive:
    def __init__(self, rounds=None):
        self._rounds = rounds or {}

    def passes(self, role):
        return frozenset()

    def rounds(self, role):
        return self._rounds.get(role)

    def setting(self, key):
        return None

    def setting_known(self, key):
        return False


def table(**over):
    t = {
        "start": "work",
        "nodes": {
            "work": {"kind": "role", "role": "worker", "next": "review"},
            "review": {"kind": "role", "role": "reviewer", "passes": ["go"]},
            "done": {"kind": "end"},
        },
        "edges": {
            "review: go": {"from": "review", "to": "done", "when": "result == 'go'"},
            "review: rest": {"from": "review", "to": "@owner"},
        },
    }
    t.update(over)
    return t


def run(t, live=None):
    return check_graph(parse("task", t), live or FakeLive())


def at(problems, path, key):
    return [p for p in problems if (p.path, p.key) == (path, key)]


def test_a_sound_scheme_has_no_problems():
    assert run(table()) == []


def test_a_problem_is_a_frozen_record():
    p = Problem("error", "a", "b", "c")
    assert (p.level, p.path, p.key, p.message) == ("error", "a", "b", "c")


def test_an_edge_to_a_missing_node_is_named():
    t = table()
    t["edges"]["review: go"]["to"] = "nowhere"
    found = at(run(t), "workflows.task.edges.review: go", "to")
    assert [p.level for p in found] == ["error"]


def test_an_edge_from_a_missing_node_is_named():
    t = table()
    t["edges"]["ghost"] = {"from": "ghost", "to": "done"}
    assert at(run(t), "workflows.task.edges.ghost", "from")


def test_an_edge_to_the_owner_is_allowed():
    assert not at(run(table()), "workflows.task.edges.review: rest", "to")


def test_an_unreachable_node_is_named():
    t = table()
    t["nodes"]["lost"] = {"kind": "end"}
    found = at(run(t), "workflows.task.nodes.lost", "id")
    assert found and found[0].level == "error"


def test_a_node_reached_by_an_interrupt_or_on_limit_or_resets_is_reachable():
    t = table()
    t["nodes"]["a"] = {"kind": "end"}
    t["nodes"]["b"] = {"kind": "ask", "text": "t", "options": ["x"]}
    t["nodes"]["c"] = {"kind": "end"}
    t["nodes"]["work"]["on_limit"] = "b"
    t["nodes"]["work"]["max_visits"] = 2
    t["nodes"]["review"]["resets"] = ["c"]
    t["edges"]["b: x"] = {"from": "b", "to": "done"}
    t["interrupts"] = {"i": {"phase": "first", "when": "true", "to": "a"}}
    assert [p for p in run(t) if p.key == "id"] == []


def test_a_node_that_cannot_reach_an_end_is_named():
    t = table()
    t["nodes"]["loop"] = {"kind": "wait"}
    t["edges"]["to loop"] = {"from": "work", "to": "loop", "when": "false"}
    t["edges"]["loop: self"] = {"from": "loop", "to": "loop"}
    assert at(run(t), "workflows.task.nodes.loop", "id")


def test_the_default_edge_is_mandatory_for_a_guarded_node():
    t = table()
    del t["edges"]["review: rest"]
    found = at(run(t), "workflows.task.nodes.review", "edges")
    assert found and found[0].level == "error"


def test_an_xor_needs_its_default_too():
    t = table()
    t["nodes"]["pick"] = {"kind": "xor"}
    t["edges"]["w: pick"] = {"from": "work", "to": "pick", "when": "false"}
    t["edges"]["pick: a"] = {"from": "pick", "to": "done", "when": "true"}
    assert at(run(t), "workflows.task.nodes.pick", "edges")


def test_a_fork_edge_carries_no_when():
    t = table()
    t["nodes"]["f"] = {"kind": "fork"}
    t["edges"]["w: f"] = {"from": "work", "to": "f", "when": "false"}
    t["edges"]["f: a"] = {"from": "f", "to": "done", "when": "true"}
    assert at(run(t), "workflows.task.edges.f: a", "when")


def cyclic():
    t = table()
    t["nodes"]["fix"] = {"kind": "action", "do": "x"}
    t["edges"]["review: no"] = {"from": "review", "to": "fix", "when": "result == 'no'"}
    t["edges"]["fix: back"] = {"from": "fix", "to": "work"}
    return t


def test_a_cycle_through_a_limited_role_passes_and_through_an_unlimited_action_fails():
    t = cyclic()
    t["nodes"]["ask"] = {"kind": "ask", "text": "t", "options": ["x"]}
    t["edges"]["ask: x"] = {"from": "ask", "to": "done"}
    t["nodes"]["work"]["on_limit"] = "ask"
    problems = run(t, FakeLive({"worker": 3}))
    assert [p for p in problems if "cycle" in p.message] == []
    t["nodes"]["work"]["on_limit"] = ""
    found = [p for p in run(t) if "cycle" in p.message]
    assert found and found[0].level == "error"
    assert "fix" in found[0].message and "review" in found[0].message


def test_max_visits_with_an_ask_limits_a_node():
    t = cyclic()
    t["nodes"]["ask"] = {"kind": "ask", "text": "t", "options": ["x"]}
    t["edges"]["ask: x"] = {"from": "ask", "to": "done"}
    t["nodes"]["fix"].update(max_visits=2, on_limit="ask")
    assert [p for p in run(t) if "cycle" in p.message] == []


def test_a_limit_without_on_limit_does_not_break_a_cycle():
    t = cyclic()
    t["nodes"]["fix"]["max_visits"] = 2
    assert [p for p in run(t) if "cycle" in p.message]


def test_on_limit_must_be_an_ask():
    t = table()
    t["nodes"]["work"]["on_limit"] = "done"
    t["nodes"]["work"]["max_visits"] = 2
    found = at(run(t), "workflows.task.nodes.work", "on_limit")
    assert found and found[0].level == "error"


def test_on_limit_naming_no_node_is_an_error():
    t = table()
    t["nodes"]["work"]["on_limit"] = "nope"
    assert at(run(t), "workflows.task.nodes.work", "on_limit")


def interrupted(when, resets=()):
    t = table()
    t["nodes"]["back"] = {"kind": "action", "do": "x", "resets": list(resets)}
    t["edges"]["back: n"] = {"from": "back", "to": "done"}
    t["interrupts"] = {"i": {"phase": "first", "when": when, "to": "back", "return": True}}
    return t


def test_a_returning_interrupt_without_a_bound_is_a_warning():
    found = at(run(interrupted("head_moved")), "workflows.task.interrupts.i", "when")
    assert [p.level for p in found] == ["warning"]


def test_a_returning_interrupt_bounded_by_fired_passes():
    assert not at(run(interrupted("head_moved && !fired('i')")), "workflows.task.interrupts.i", "when")


def test_a_returning_interrupt_bounded_by_a_fact_the_target_changes_passes():
    assert not at(run(interrupted("head_moved", resets=["head_moved"])), "workflows.task.interrupts.i", "when")


def test_a_start_that_does_not_exist_is_named():
    s = parse("task", table())
    from dataclasses import replace
    problems = check_graph(replace(s, start="gone"), FakeLive())
    assert at(problems, "workflows.task", "start")
