"""The pure helpers `decide.py` shares live in their own modules (task 6a of the constructor)."""


def test_the_shared_helpers_live_in_their_modules():
    from singlepane.engine import decide, decisions, per, rounds
    from singlepane.engine.decisions import Ask, End, Step, Wait
    from singlepane.engine.per import PER, entry_value, new_work, recorded_value, work_digest
    from singlepane.engine.ports import blocked_reason
    from singlepane.engine.rounds import NOTHING, begun, last_ended

    assert decide.Step is decisions.Step is Step
    assert decide.Wait is Wait and decide.Ask is Ask and decide.End is End
    assert decide.PER is per.PER is PER
    assert decide.work_digest is work_digest and decide.new_work is new_work
    assert decide.entry_value is entry_value and decide.recorded_value is recorded_value
    assert decide.begun is rounds.begun is begun and decide.last_ended is last_ended and decide.NOTHING == NOTHING
    assert decide.blocked_reason is blocked_reason
    assert blocked_reason([3, "unreadable"]) == "blocked by #3; unreadable"
    assert last_ended([{"step": "a"}, {"ended": "x"}, {"step": "b"}]) == 1


def test_decisions_have_a_token_and_a_via_that_default_to_empty():
    from singlepane.engine.decisions import Ask, Step, Wait

    assert Step("x") == Step("x", "", "")
    assert Step("x").token == "" and Step("x").via == ""
    assert Wait("x").token == ""
    assert Ask("a", {}).token == ""


def test_begun_ignores_the_given_on_end_entries():
    from singlepane.engine.rounds import begun
    from singlepane.engine.vocabulary import CLEANUP, own

    assert begun([{"step": "c"}], on_end="c") is False
    assert begun([{"step": "c"}]) is True
    assert begun([{"step": own(CLEANUP)}]) is False


MOVED = {"Step", "Wait", "Ask", "End", "Decision", "PER", "work_digest", "new_work", "entry_value",
         "recorded_value", "NOTHING", "last_ended", "begun", "blocked_reason"}


def test_no_engine_module_but_decide_imports_the_moved_names_from_decide():
    import ast
    import pathlib

    import singlepane.engine as engine

    found = []
    for path in sorted(pathlib.Path(engine.__file__).parent.glob("*.py")):
        if path.name == "decide.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "decide":
                found += [f"{path.name}: {a.name}" for a in node.names if a.name in MOVED]
    assert found == []


def test_no_test_takes_a_decision_type_from_decide():
    import ast
    import pathlib

    tests = pathlib.Path(__file__).parents[1]
    oracle = tests / "engine" / "golden" / "oracle"
    types = {"Ask", "End", "Step", "Wait"}
    found = []
    for path in sorted(tests.rglob("*.py")):
        if oracle in path.parents:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.module == "singlepane.engine.decide":
                found += [f"{path.name}: {a.name}" for a in node.names if a.name in types]
    assert found == []


def test_no_test_builds_an_old_workflow_from_the_shipped_settings():
    import ast
    from pathlib import Path

    tests = Path(__file__).resolve().parents[1]
    allowed = {tests / "engine" / "test_pr_review.py"}  # until task 32: a machine-layer override of `pr review`
    bad = []
    for path in sorted(tests.rglob("*.py")):
        if "oracle" in path.relative_to(tests).parts[:-1] or path in allowed:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "from_settings" \
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "Workflow":
                if not node.args or ast.unparse(node.args[0]) != "oracle.settings()":
                    bad.append(f"{path.relative_to(tests)}:{node.lineno}")
    assert not bad, bad
