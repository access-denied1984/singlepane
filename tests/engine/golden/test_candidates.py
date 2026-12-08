"""The staged schemes `mention`, `pr review`, `pr comments` (task 18), `task local` and `epic local` (task 20), `epic` (task 21) as candidates against the old engine; `task` (task 22) is staged only."""
import tomllib

from singlepane.engine import scheme, scheme_check
from tests.engine.golden import candidate, compare, corpus
from tests.engine.golden.candidate import SCHEMES, SchemeCandidate, live

WORKFLOWS = ("mention", "pr review", "pr comments", "task local", "epic local", "epic")      # compared with the old engine
STAGED = (*WORKFLOWS, "task")


def test_the_staged_schemes_pass_scheme_check():
    for name in STAGED:
        table = tomllib.loads(SCHEMES[name].read_text(encoding="utf-8"))["workflows"][name]
        problems = scheme_check.check(scheme.parse(name, table), live())
        assert [p for p in problems if p.level == "error"] == []


def test_golden_of_the_six_staged_schemes_have_no_differences():
    assert set(WORKFLOWS) <= set(compare.CANDIDATES)
    journals = [j for j in corpus.synthetic_journals() if j.workflow in WORKFLOWS]
    assert {j.workflow for j in journals} == set(WORKFLOWS)
    report = compare.run({name: compare.CANDIDATES[name] for name in WORKFLOWS}, journals)
    print(compare.summary(report))
    assert report.differences == []


def test_the_candidate_reports_a_planted_difference(tmp_path):
    text = SCHEMES["pr review"].read_text(encoding="utf-8")
    planted = text.replace('"post review: stale"]\nfrom = "post review"\nto = "pr reviewer"',
                           '"post review: stale"]\nfrom = "post review"\nto = "stopped"')
    assert planted != text
    copy = tmp_path / "pr review.toml"
    copy.write_text(planted, encoding="utf-8")
    journals = [j for j in corpus.synthetic_journals() if j.workflow == "pr review"]
    report = compare.run({"pr review": SchemeCandidate({"pr review": copy})}, journals)
    assert report.differences


def test_register_adds_the_candidate(tmp_path):
    candidate.register("pr review", SCHEMES["pr review"])
    assert isinstance(compare.CANDIDATES["pr review"], SchemeCandidate)


def test_the_first_node_listed_under_threads_is_a_role():
    table = tomllib.loads(SCHEMES["pr comments"].read_text(encoding="utf-8"))["workflows"]["pr comments"]
    listed = [id for id, node in table["nodes"].items() if "threads" in node.get("per", ())]
    assert listed[0] == "fixer"
    assert table["nodes"]["fixer"]["kind"] == "role"


def test_task_local_and_epic_local_are_staged_and_registered():
    for name in ("task local", "epic local"):
        assert SCHEMES[name].name == f"{name}.toml"
        assert isinstance(compare.CANDIDATES[name], SchemeCandidate)


def test_the_local_schemes_set_status_by_action_arguments():
    for name, status in (("task local", {"take task": "taken", "task status: done": "done"}),):
        nodes = tomllib.loads(SCHEMES[name].read_text(encoding="utf-8"))["workflows"][name]["nodes"]
        for node, value in status.items():
            assert nodes[node]["do"] == "set status"
            assert nodes[node]["args"] == {"status": value}
    epic = tomllib.loads(SCHEMES["epic local"].read_text(encoding="utf-8"))["workflows"]["epic local"]["nodes"]
    assert epic["tasks status: done"]["do"] == epic["close tasks"]["do"] == "members"
    assert (epic["tasks status: done"]["args"], epic["close tasks"]["args"]) == ({"what": "done"}, {"what": "closed"})


def test_task_is_staged_and_not_compared_with_the_old_engine():
    assert SCHEMES["task"].name == "task.toml"
    candidate.register_staged()
    assert "task" not in compare.CANDIDATES


def after_gates(loaded, gate):
    """The first node behind `gate` that is not a gate itself."""
    node = gate.id
    while loaded.nodes[node].kind == "wait":
        node = loaded.edges_from(node)[0].to
    return node


def test_a_gate_before_a_delivering_step_is_interruptible_only_for_checks_and_checkout():
    """D3: the merge gate holds the run (a question or an interrupt waits behind it); only the checkout gate lets an interrupt through."""
    seen = 0
    for name in STAGED:
        loaded = scheme.parse(name, tomllib.loads(SCHEMES[name].read_text(encoding="utf-8"))["workflows"][name])
        for gate in (n for n in loaded.nodes.values() if n.kind == "wait"):
            if "delivers" in loaded.nodes[after_gates(loaded, gate)].tags:
                seen += 1
                assert gate.interruptible == ("checkout_busy" in gate.until), f"{name}: {gate.id}"
    assert seen == 6


def test_epic_pushes_per_commit_and_opens_a_pull_request_behind_a_gate():
    nodes = tomllib.loads(SCHEMES["epic"].read_text(encoding="utf-8"))["workflows"]["epic"]["nodes"]
    assert nodes["push"]["per"] == ["commit"]
    assert (nodes["open PR gate"]["kind"], nodes["open PR gate"]["until"]) == ("wait", "!members_not_ready")
    assert nodes["open PR"]["do"] == "open PR"
    assert nodes["merge"]["tags"] == ["delivers", "final"]
    assert "merge locally" not in nodes and "checkout gate" not in nodes


def test_epic_routes_push_checks_and_merge_back_to_the_merge_of_the_base():
    edges = tomllib.loads(SCHEMES["epic"].read_text(encoding="utf-8"))["workflows"]["epic"]["edges"]
    for source, result in (("push", "moved"), ("push", "changed"), ("checks", "changed"), ("merge", "behind"), ("merge", "changed")):
        edge = edges[f"{source}: {result}"]
        assert (edge["from"], edge["to"], edge["when"]) == (source, "merge base", f"result == '{result}'")
