"""The staged schemes `mention`, `pr review` and `pr comments` as candidates against the old engine (task 18)."""
import tomllib

from singlepane.engine import scheme, scheme_check
from tests.engine.golden import candidate, compare, corpus
from tests.engine.golden.candidate import SCHEMES, SchemeCandidate, live

WORKFLOWS = ("mention", "pr review", "pr comments")


def test_the_staged_schemes_pass_scheme_check():
    for name in WORKFLOWS:
        table = tomllib.loads(SCHEMES[name].read_text(encoding="utf-8"))["workflows"][name]
        problems = scheme_check.check(scheme.parse(name, table), live())
        assert [p for p in problems if p.level == "error"] == []


def test_golden_mention_pr_review_and_pr_comments_have_no_differences():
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
