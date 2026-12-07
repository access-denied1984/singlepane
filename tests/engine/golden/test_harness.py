"""The golden harness itself: corpus, matrix, comparator, summary."""
import json
from dataclasses import replace

import pytest

from singlepane.engine.ports import Facts, Task
from tests.engine.golden import cases, compare, corpus, matrix, oracle
from tests.engine.golden.compare import Outcome, Report, difference, run, summary
from tests.engine.golden.corpus import Journal, prefixes, real_journals, synthetic_journals
from tests.engine.golden.matrix import CAP, VARIES, profiles


def write(path, entries, tail=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries) + tail)


def test_prefixes_cover_every_length():
    journal = Journal("synthetic", "task", "s", [{"step": "a"}, {"step": "b"}, {"step": "c"}])
    found = list(prefixes(journal))
    assert [len(p) for p in found] == [0, 1, 2, 3]
    assert found[2] == journal.entries[:2]


def test_real_journals_are_empty_when_the_directory_is_absent(tmp_path):
    assert real_journals(tmp_path / "nothing") == []


def test_real_journals_skip_a_journal_with_a_scheme_record(tmp_path):
    write(tmp_path / "journal" / "o" / "r" / "5.jsonl", [{"step": "take task", "result": "ok"}], tail='{"step": "tor')
    write(tmp_path / "journal" / "o" / "r" / "6.jsonl", [{"step": "take task", "result": "ok"}, {"scheme": "abc"}])
    write(tmp_path / "journal" / "o" / "r" / "0.jsonl", [{"note": "x"}])
    found = real_journals(tmp_path)
    assert [(j.source, j.workflow, j.name) for j in found] == [("real", "task", "5")]
    assert found[0].entries == [{"step": "take task", "result": "ok"}]      # the torn tail is dropped


def test_synthetic_journals_are_listed_per_workflow(tmp_path):
    write(tmp_path / "task local" / "b.jsonl", [{"step": "x"}])
    write(tmp_path / "task local" / "a.jsonl", [])
    write(tmp_path / "epic" / "c.jsonl", [{"step": "y"}])
    found = synthetic_journals(tmp_path)
    assert [(j.source, j.workflow, j.name) for j in found] == [
        ("synthetic", "epic", "c"), ("synthetic", "task local", "a"), ("synthetic", "task local", "b")]
    assert found[0].entries == [{"step": "y"}]


def test_the_shipped_synthetic_directory_exists():
    assert corpus.JOURNALS.is_dir()


def test_the_calm_profile_is_first_and_the_profiles_are_deterministic():
    entries = [{"step": "worker", "head": "h7", "commit": "c7"}, {"step": "push", "head": None}]
    found = profiles(entries, "task")
    assert found[0] == Facts(task=Task(1, "a task", "open", None), head="h7", base="master", pr=None, checks="none",
                             closed=False, commit="c7")
    assert found == profiles(entries, "task")
    assert len(set(found)) == len(found)
    assert replace(found[0], closed=True) in found
    assert replace(found[0], head="h7-moved") in found
    assert profiles([], "task")[0].head == "h1" and profiles([], "task")[0].commit == "c1"


def test_every_profile_of_a_workflow_deviates_only_in_its_varies():
    calm = profiles([], "mention")
    assert VARIES["mention"] == ("closed",)
    assert len(calm) == 2 and calm[1].closed
    local = profiles([], "task local")
    assert not any(f.pr is not None or f.checks != "none" for f in local)
    assert any(f.pr == 7 for f in profiles([], "task"))
    assert any(f.checks == "failed" for f in profiles([], "task"))


def test_the_cap_cuts_the_list():
    full = profiles([], "task", cap=10_000)
    assert len(full) > 20
    assert profiles([], "task", cap=5) == full[:5]
    assert len(profiles([], "task")) <= CAP


class Always:
    def __init__(self, outcome):
        self.outcome = outcome

    def decide(self, workflow, facts, entries):
        return self.outcome


class Oracle:
    def decide(self, workflow, facts, entries):
        return compare.from_old(oracle.decide(oracle.workflow(workflow), facts, entries))


HAND = Journal("synthetic", "task", "hand", cases.EARLY + [cases.e("reviewer", "go", "h1")])


def test_a_candidate_that_differs_is_reported():
    report = run({"task": Always(Outcome("end", "", (), "x"))}, [HAND])
    assert report.differences
    line = report.differences[0]
    assert "synthetic task/hand" in line and "prefix 0" in line and "profile 0" in line
    assert "old Outcome(kind='step'" in line and "new Outcome(kind='end', node='', options=(), reason='x')" in line


def test_the_oracle_against_itself_has_no_differences():
    report = run({"task": Oracle()}, [HAND])
    assert report.differences == []
    assert report.prefixes == len(HAND.entries) + 1
    assert report.profiles >= report.prefixes


def test_run_ignores_a_journal_of_an_unregistered_workflow():
    report = run({"task": Oracle()}, [Journal("synthetic", "epic", "e", [])])
    assert report.profiles == 0 and report.workflows == 0


def test_summary_line_format():
    assert summary(Report(real=69, synthetic=0, workflows=0, prefixes=5, profiles=0, differences=[])) == \
        "golden: real journals 69, synthetic journals 0 over 0 workflows, prefixes 5, differences 0"
    assert summary(Report(real=1, synthetic=4, workflows=2, prefixes=9, profiles=3, differences=["a", "b"])) == \
        "golden: real journals 1, synthetic journals 4 over 2 workflows, prefixes 9, differences 2"
    assert summary(run({}, [HAND])).endswith("over 0 workflows, prefixes 7, differences 0")


def test_workflows_count_those_with_synthetic_and_no_real_journals():
    journals = [Journal("synthetic", "epic", "e", []), Journal("synthetic", "task", "t", []), Journal("real", "task", "1", [])]
    report = run({"epic": Oracle(), "task": Oracle()}, journals)
    assert (report.real, report.synthetic, report.workflows) == (1, 2, 1)


S = lambda node: Outcome("step", node, (), "")
W = lambda text: Outcome("wait", text, (), "")
A = lambda node, *options: Outcome("ask", node, options, "")
E = lambda reason: Outcome("end", "", (), reason)


def test_the_rules_n1_to_n4():
    assert difference(S("worker"), S("worker")) is None                      # N1: identity
    assert difference(S("worker"), S("checks")) is not None                  # a different Step node
    assert difference(E("done"), E("done")) is None
    assert difference(E("done"), E("stop")) is not None                      # a different End reason
    assert difference(W("owner yes on merge"), A("owner yes on merge")) is None      # N2
    assert difference(W("owner yes on merge"), A("checks")) is not None
    assert difference(A("reviewer"), A("reviewer", "yes", "no")) is None     # N2: a plain ask's keys
    assert difference(A("reviewer: round limit", "accept", "stop"), A("reviewer: round limit", "stop", "accept")) is None
    assert difference(A("reviewer: round limit", "accept", "stop"), A("reviewer: round limit", "accept")) is not None
    assert difference(W("checks: checks_pending"), W("anything else")) is None   # N3
    assert difference(W("checks: checks_pending"), S("checks")) is not None
    assert difference(S("worker"), W("worker")) is not None
    assert difference(S("worker"), A("worker")) is not None


def test_n4_takes_the_first_decision_of_a_one_token_journal():
    assert compare.outcome_of([S("worker")]) == S("worker")
    assert compare.outcome_of([S("worker"), S("push")]) == S("worker")
