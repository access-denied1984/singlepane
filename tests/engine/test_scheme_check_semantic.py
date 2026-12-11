"""The scheme check, the semantic part (vataga/engine/scheme_check.py): expressions, registries, branch rules."""
import sys
import types
from dataclasses import replace

from vataga.engine.scheme import Edge, parse
from vataga.engine.scheme_check import check, facts_used, needs_host


class FakeLive:
    def __init__(self, writers=(), settings=("known",)):
        self.writers, self.settings = set(writers), set(settings)

    def passes(self, role):
        return frozenset()

    def rounds(self, role):
        return None

    def setting(self, key):
        return None

    def setting_known(self, key):
        return key in self.settings

    def verdicts(self, role):
        return {"worker": ("done",), "reviewer": ("go", "no_go")}.get(role, ())

    def writes_code(self, role):
        return role in self.writers


def table():
    return {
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


def scheme(t):
    return parse("task", t)


def run(t, live=None, host=None):
    return check(scheme(t), live or FakeLive(), host)


def at(problems, path, key, level="error"):
    return [p for p in problems if (p.path, p.key, p.level) == (path, key, level)]


EDGE = "workflows.task.edges.review: go"
NODE = "workflows.task.nodes."


def test_a_sound_scheme_has_no_problems():
    assert run(table()) == []


def test_a_typo_in_a_result_literal_is_a_load_error():
    t = table()
    t["edges"]["review: go"]["when"] = "result == 'no_gp'"
    assert at(run(t), EDGE, "when")


def test_a_result_in_the_domain_passes_and_data_is_any():
    t = table()
    t["edges"]["review: go"]["when"] = "result == 'no_go' && data.x == 'y'"
    assert run(t) == []


def test_a_condition_with_a_type_error_is_named():
    t = table()
    t["edges"]["review: go"]["when"] = "result == 3"
    assert at(run(t), EDGE, "when")


def test_result_and_data_are_unknown_outside_an_edge_guard():
    t = table()
    t["interrupts"] = {"i": {"phase": "first", "when": "result == 'go'", "to": "done"}}
    assert at(run(t), "workflows.task.interrupts.i", "when")
    t["interrupts"]["i"]["when"] = "closed"
    assert run(t) == []


def test_when_until_starts_when_must_be_bool():
    t = table()
    t["starts_when"] = "pr"
    assert at(run(t), "workflows.task", "starts_when")
    t = table()
    t["nodes"]["wait"] = {"kind": "wait", "until": "pr"}
    t["edges"]["w"] = {"from": "work", "to": "wait", "when": "false"}
    t["edges"]["wait: n"] = {"from": "wait", "to": "done"}
    assert at(run(t), NODE + "wait", "until")
    t["nodes"]["wait"]["until"] = "pr != null"
    assert not at(run(t), NODE + "wait", "until")


def test_done_when_must_be_bool():
    t = table()
    t["nodes"]["cmd"] = {"kind": "command", "run": ["true"], "done_when": "pr"}
    t["edges"]["c"] = {"from": "work", "to": "cmd", "when": "false"}
    t["edges"]["cmd: n"] = {"from": "cmd", "to": "done"}
    assert at(run(t), NODE + "cmd", "done_when")


def test_journal_fact_arguments_are_checked():
    t = table()
    t["edges"]["review: go"]["when"] = "visits('nowhere') > 1"
    assert at(run(t), EDGE, "when")
    t["edges"]["review: go"]["when"] = "visits('work') > 1"
    assert run(t) == []
    t["edges"]["review: go"]["when"] = "fired('nope') > 0"
    assert at(run(t), EDGE, "when")


def test_setting_must_be_known_and_not_secret():
    t = table()
    t["edges"]["review: go"]["when"] = "setting('unknown') == 'a'"
    assert at(run(t), EDGE, "when")
    t["edges"]["review: go"]["when"] = "setting('known') == 'a'"
    assert run(t) == []
    t["edges"]["review: go"]["when"] = "setting('api_token') == 'a'"
    assert at(run(t), EDGE, "when")
    assert at(run(t, FakeLive(settings=("api_token",))), EDGE, "when")


def test_a_boolean_setting_is_a_condition_of_its_own():
    class Flag(FakeLive):
        def setting(self, key):
            return True

    t = table()
    t["edges"]["review: go"]["when"] = "result == 'go' && setting('known')"
    assert run(t, Flag()) == []
    assert at(run(t), EDGE, "when")       # a setting that is no boolean is no condition
    t["edges"]["review: go"]["when"] = "setting('known') == 'true'"
    assert at(run(t, Flag()), EDGE, "when")       # a boolean never equals a string


def test_the_domain_of_an_action_command_and_ask_node():
    t = table()
    t["nodes"]["push"] = {"kind": "action", "do": "push"}
    t["edges"]["p"] = {"from": "work", "to": "push", "when": "false"}
    t["edges"]["push: bad"] = {"from": "push", "to": "done", "when": "result == 'nope'"}
    t["edges"]["push: rest"] = {"from": "push", "to": "done"}
    assert at(run(t), "workflows.task.edges.push: bad", "when")
    t["edges"]["push: bad"]["when"] = "result == 'moved'"
    assert run(t) == []


def test_a_command_domain_is_ok_failed_timeout():
    t = table()
    t["nodes"]["cmd"] = {"kind": "command", "run": ["true"], "repeat": "safe"}
    t["edges"]["c"] = {"from": "work", "to": "cmd", "when": "false"}
    t["edges"]["cmd: a"] = {"from": "cmd", "to": "done", "when": "result == 'timeout'"}
    t["edges"]["cmd: b"] = {"from": "cmd", "to": "done"}
    assert run(t) == []
    t["edges"]["cmd: a"]["when"] = "result == 'good'"
    assert at(run(t), "workflows.task.edges.cmd: a", "when")


def ask_table():
    t = table()
    t["nodes"]["q"] = {"kind": "ask", "text": "t", "options": ["yes", "no"]}
    t["edges"]["w"] = {"from": "work", "to": "q", "when": "false"}
    t["edges"]["q: yes"] = {"from": "q", "to": "done", "when": "result == 'yes'"}
    t["edges"]["q: no"] = {"from": "q", "to": "done", "when": "result == 'no'"}
    t["edges"]["q: rest"] = {"from": "q", "to": "@owner"}
    return t


def test_an_ask_option_needs_an_edge_or_a_default():
    t = ask_table()
    assert run(t) == []
    for id in ("q: yes", "q: no", "q: rest"):
        del t["edges"][id]
    assert at(run(t), NODE + "q", "options")
    t["edges"]["q: only"] = {"from": "q", "to": "done"}
    assert not at(run(t), NODE + "q", "options")


def test_an_ask_named_by_on_limit_lists_stop_or_leads_to_an_end():
    t = ask_table()
    t["nodes"]["work"].update(max_visits=2, on_limit="q")
    assert not at(run(t), NODE + "work", "on_limit")
    t["edges"]["q: yes"]["to"] = "work"
    t["edges"]["q: no"]["to"] = "work"
    assert at(run(t), NODE + "work", "on_limit")
    t["nodes"]["q"]["options"] = ["yes", "no", "stop"]
    t["edges"]["q: stop"] = {"from": "q", "to": "work", "when": "result == 'stop'"}
    assert not at(run(t), NODE + "work", "on_limit")


def test_a_command_needs_repeat_safe_or_done_when():
    t = table()
    t["nodes"]["cmd"] = {"kind": "command", "run": ["true"]}
    t["edges"]["c"] = {"from": "work", "to": "cmd", "when": "false"}
    t["edges"]["cmd: n"] = {"from": "cmd", "to": "done"}
    assert at(run(t), NODE + "cmd", "repeat")
    t["nodes"]["cmd"]["repeat"] = "safe"
    assert run(t) == []
    del t["nodes"]["cmd"]["repeat"]
    t["nodes"]["cmd"]["done_when"] = "pr != null"
    assert run(t) == []


def test_do_must_exist_in_actions_and_default_is_the_node_id():
    t = table()
    t["nodes"]["push"] = {"kind": "action"}
    t["edges"]["p"] = {"from": "work", "to": "push", "when": "false"}
    t["edges"]["push: n"] = {"from": "push", "to": "done"}
    assert run(t) == []
    t["nodes"]["push"]["do"] = "teleport"
    assert at(run(t), NODE + "push", "do")


def test_a_role_needs_verdicts():
    t = table()
    t["nodes"]["work"]["role"] = "ghost"
    assert at(run(t), NODE + "work", "role")


def approval_table(ask_on_path=True):
    t = table()
    t["nodes"]["owner yes on push"] = {"kind": "ask", "text": "t", "options": ["yes"]}
    t["nodes"]["push"] = {"kind": "action", "do": "push"}
    t["edges"] = {
        "review: go": {"from": "review", "to": "owner yes on push" if ask_on_path else "push", "when": "result == 'go'"},
        "review: rest": {"from": "review", "to": "@owner"},
        "ask: yes": {"from": "owner yes on push", "to": "push"},
        "push: n": {"from": "push", "to": "done"},
        "w2": {"from": "owner yes on push", "to": "done", "when": "result == 'no'"},
    }
    return t


def test_approved_by_must_dominate():
    t = approval_table()
    t["nodes"]["owner yes on push"]["options"] = ["yes", "no"]
    assert not at(run(t), NODE + "push", "approved_by")
    t = approval_table(ask_on_path=False)
    assert at(run(t), NODE + "push", "approved_by")


def test_approved_by_is_not_required_when_the_scheme_lacks_the_ask():
    t = approval_table(ask_on_path=False)
    del t["edges"]["ask: yes"], t["edges"]["w2"]
    del t["nodes"]["owner yes on push"]
    assert not at(run(t), NODE + "push", "approved_by")


def test_needs_host_collects_actions_and_named_live_facts():
    t = table()
    t["nodes"]["merge"] = {"kind": "action", "do": "merge"}
    t["edges"]["m"] = {"from": "work", "to": "merge", "when": "false"}
    t["edges"]["merge: n"] = {"from": "merge", "to": "done"}
    assert needs_host(scheme(t)) == ("merge",)
    t["edges"]["m"]["when"] = "needs_work"
    assert set(needs_host(scheme(t))) == {"merge", "threads"}
    t = table()
    assert needs_host(scheme(t)) == ()
    t["edges"]["review: go"]["when"] = "closed"
    assert needs_host(scheme(t)) == ()


def test_a_missing_host_method_is_named():
    t = table()
    t["edges"]["review: go"]["when"] = "needs_work"
    found = at(run(t, host=frozenset({"merge"})), EDGE, "when")
    assert found and "threads" in found[0].message
    assert run(t, host=frozenset({"threads"})) == []
    t = table()
    t["nodes"]["merge"] = {"kind": "action", "do": "merge"}
    t["edges"]["m"] = {"from": "work", "to": "merge", "when": "false"}
    t["edges"]["merge: n"] = {"from": "merge", "to": "done"}
    found = at(run(t, host=frozenset()), NODE + "merge", "do")
    assert found and "merge" in found[0].message and "merge" in found[0].path


def test_facts_used_names_the_facts_of_conditions():
    t = table()
    t["edges"]["review: go"]["when"] = "checks == 'passed' && visits('work') > 0"
    assert set(facts_used(scheme(t))) == {"checks", "visits", "passed"}


def test_per_names_facts_with_a_per_kind():
    t = table()
    t["nodes"]["review"]["per"] = ["head"]
    assert run(t) == []
    t["nodes"]["review"]["per"] = ["title"]
    assert at(run(t), NODE + "review", "per")
    t["nodes"]["review"]["per"] = ["nope"]
    assert at(run(t), NODE + "review", "per")


def test_the_old_threads_rule():
    t = table()
    t["nodes"]["work"]["per"] = ["threads"]
    assert run(t) == []
    t = table()
    t["nodes"]["pre"] = {"kind": "action", "do": "push", "per": ["threads"]}
    t["edges"]["pre: n"] = {"from": "pre", "to": "work"}
    t["start"] = "pre"
    found = at(run(t), NODE + "pre", "per")
    assert found and "role" in found[0].message


def test_again_when_has_a_per_kind():
    t = table()
    t["again_when"] = "head"
    assert run(t) == []
    t["again_when"] = "title"
    assert at(run(t), "workflows.task", "again_when")


def fork_scheme(drop=(), nodes=None, edges=()):
    """A fork with two branches. `parse` allows one edge without when per node, so the fork's own edges and any further edge
    that would be a second default are added to the parsed scheme."""
    t = {
        "start": "f",
        "nodes": {
            "f": {"kind": "fork"},
            "a": {"kind": "role", "role": "worker"},
            "b": {"kind": "role", "role": "reviewer"},
            "j": {"kind": "join", "join": {"of": "f"}},
            "done": {"kind": "end"},
        },
        "edges": {
            "a: j": {"from": "a", "to": "j"}, "b: j": {"from": "b", "to": "j"}, "j: d": {"from": "j", "to": "done"},
        },
    }
    for id in drop:
        t["nodes"].pop(id, None)
        t["edges"] = {k: v for k, v in t["edges"].items() if id not in (v["from"], v["to"])}
    t["nodes"].update(nodes or {})
    s = scheme(t)
    more = [Edge("f: a", "f", "a"), Edge("f: b", "f", "b"), *(Edge(f"{a}->{b}", a, b) for a, b in edges)]
    return replace(s, edges=s.edges + tuple(more))


def runs(s, live=None):
    return check(s, live or FakeLive())


def test_a_sound_fork_has_no_problems():
    assert runs(fork_scheme()) == []


def test_a_fork_needs_exactly_one_join():
    s = fork_scheme(nodes={"j2": {"kind": "join", "join": {"of": "f"}}})
    assert at(runs(s), NODE + "f", "join")
    s = fork_scheme(drop=("j",))
    assert at(runs(s), NODE + "f", "join")


def test_an_edge_out_of_a_branch_is_refused():
    assert at(runs(fork_scheme(edges=[("a", "done")])), "workflows.task.edges.a->done", "to")
    assert at(runs(fork_scheme(edges=[("a", "@owner")])), "workflows.task.edges.a->@owner", "to")


def test_an_edge_into_a_branch_is_refused():
    assert at(runs(fork_scheme(edges=[("done", "a")])), "workflows.task.edges.done->a", "to")


def test_a_branch_has_one_exit():
    s = fork_scheme(nodes={"a2": {"kind": "role", "role": "worker"}}, edges=[("a", "a2"), ("a2", "j")])
    assert at(runs(s), NODE + "f", "edges")


def test_a_node_in_two_branches_is_refused():
    assert at(runs(fork_scheme(edges=[("a", "b")])), NODE + "b", "id")


def test_two_writing_nodes_in_a_fork_are_refused():
    s = fork_scheme()
    assert runs(s, FakeLive(writers=("worker",))) == []
    assert at(runs(s, FakeLive(writers=("worker", "reviewer"))), NODE + "f", "writes")
    s = fork_scheme(nodes={"b": {"kind": "action", "do": "push"}})
    assert at(runs(s, FakeLive(writers=("worker",))), NODE + "f", "writes")


def test_a_join_of_a_node_that_is_no_fork_is_refused():
    s = fork_scheme(nodes={"j": {"kind": "join", "join": {"of": "a"}}})
    assert at(runs(s), NODE + "j", "join_of")


def test_an_unknown_tag_is_a_warning(monkeypatch):
    t = table()
    t["nodes"]["work"]["tags"] = ["mystery"]
    assert at(run(t), NODE + "work", "tags", "warning")
    t["nodes"]["work"]["tags"] = ["publishes"]
    assert run(t) == []


def _when(expr):
    t = table()
    t["edges"]["review: go"]["when"] = expr
    return run(t)


def test_live_fact_with_args_must_be_called():
    assert _when("touched('a/**')") == []
    assert at(_when("touched"), EDGE, "when")


def test_touched_needs_one_string_arg():
    for bad in ("touched()", "touched('a', 'b')", "touched(1)"):
        assert at(_when(bad), EDGE, "when"), bad


def test_live_fact_without_args_still_refuses_call():
    assert at(_when("checks('passed') == 'x'"), EDGE, "when")
    assert at(_when("closed()"), EDGE, "when")


def test_a_list_setting_is_a_list_of_strings_for_in():
    class Lists(FakeLive):
        def setting(self, key):
            return ["a", "b"] if key == "known" else "text"

    t = table()
    t["edges"]["review: go"]["when"] = "data('review', 'k') in setting('known')"
    assert not [p for p in run(t, Lists()) if "list" in p.message or "`in`" in p.message]
    t["edges"]["review: go"]["when"] = "data('review', 'k') in setting('known') && result == 'go'"
    assert not [p for p in run(t, Lists()) if "`in`" in p.message]
    assert [p for p in run(t, FakeLive(settings=("known",))) if "`in`" in p.message]      # a setting that is no list stays a string


def test_scheme_condition_names_scenario_tags():
    t = table()
    t["edges"]["review: go"]["when"] = "'web' in scenario_tags"
    assert run(t) == []
