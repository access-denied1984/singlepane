"""Tags instead of step names (25a): the registry, `flow.tagged`, and the readers that ask a tag where they asked a step name."""
from types import SimpleNamespace

from singlepane.engine import flow as flow_module
from singlepane.engine import run, scheme_check, tags, works_on
from singlepane.engine.decide import Workflow
from tests.engine.golden import oracle
from tests.engine.test_run import LOADED

UNTAGGED = SimpleNamespace(tags=lambda node: frozenset())
TASK = Workflow.from_settings(oracle.settings(), "task", run.STEPS)


def entry(step, result, **data):
    return {"step": step, "result": result, "data": data, "source": "engine"}


def test_the_registry_lists_the_tags_the_old_table_gives():
    used = {tag for table in tags.OLD_TAGS.values() for tag in table}
    assert used <= set(tags.TAGS)


def test_tagged_finds_entries_by_the_tag_of_their_node():
    entries = [entry("branch", "ok"), {"ended": "done"}, entry("push", "ok"), entry("push", "moved"), entry("worker", "ok"), entry("merge", "ok")]
    assert [e["step"] for e in flow_module.tagged(TASK, entries, "publishes")] == ["push", "push"]
    assert [e["result"] for e in flow_module.tagged(TASK, entries, "publishes", "ok")] == ["ok"]
    assert [e["step"] for e in flow_module.tagged(TASK, entries, "delivers", "ok")] == ["merge"]
    assert flow_module.tagged(TASK, entries, "nothing") == []


def test_the_push_publishes_tag_decides_the_expected_remote():
    ctx = SimpleNamespace(flow=TASK, host=SimpleNamespace(branch_head=lambda branch: "now"), branch="b", entries=[
        entry("push", "ok", commit="c1"), entry("worker", "ok", remote="r1"), entry("push", "moved"), entry("worker", "ok", remote="r2")])
    assert run.expected_remote(ctx) == "r1"
    ctx.entries = [entry("push", "ok"), entry("push", "moved")]
    assert run.expected_remote(ctx) == "now"
    ctx.flow = UNTAGGED            # no node carries the tag: the whole journal counts
    ctx.entries = [entry("worker", "ok", remote="r0"), entry("push", "ok"), entry("worker", "ok", remote="r9")]
    assert run.expected_remote(ctx) == "r0"


def test_journalled_target_reads_the_target_journal_tag():
    entries = [entry("branch", "ok", target="release"), entry("worker", "ok", target="other")]
    assert works_on.journalled_target(TASK, entries) == "release"
    assert works_on.journalled_target(UNTAGGED, entries) is None


def test_an_unlisted_tag_is_a_scheme_check_warning(monkeypatch):
    assert set(tags.TAGS) >= {"target_journal", "publishes", "head_made", "delivers", "final", "pr_summary", "pr_checks", "pr_review", "code_host"}
    assert scheme_check._tags() is tags.TAGS


# ---- the report and the PR body read tags (25b)

AT = "2026-12-02T10:00:00+00:00"


def weekly(by_ref, tags_of):
    from datetime import timedelta, timezone
    from singlepane.engine import report
    return report.week(by_ref, "2026-W49", timezone(timedelta(hours=1)), roles=["worker", "reviewer"], tags_of=tags_of)


def test_report_counts_merged_by_the_delivers_tag():
    local = {"at": AT, "step": "merge locally", "result": "ok"}
    renamed = {"at": AT, "step": "land it", "result": "ok"}
    tags = lambda node: frozenset({"delivers"}) if node in ("merge locally", "land it") else frozenset()
    found = weekly({"a/b#1": [local], "a/b#2": [renamed], "a/b#3": [{**local, "step": "merge"}]}, lambda ref: tags)
    assert [m["ref"] for m in found["merged"]] == ["a/b#1", "a/b#2"]
    shipped = lambda ref: run.flow_of_settings(LOADED, "task").tags
    assert [m["ref"] for m in weekly({"a/b#1": [{**local, "step": "merge"}]}, shipped)["merged"]] == ["a/b#1"]


def test_the_report_figures_are_unchanged_on_the_synthetic_task_journals():
    from tests.engine.golden import corpus
    by_ref = {f"a/b#{j.name}": [{**e, "at": AT} if e.get("at") == "<at>" else e for e in j.entries]
              for j in corpus.synthetic_journals() if j.workflow == "task"}
    found = weekly(by_ref, lambda ref: run.flow_of_settings(LOADED, "task").tags)
    assert [m["ref"] for m in found["merged"]] == [f"a/b#{n}" for n in (
        "checks-failed", "crash-merge-started", "epic-member-skips-statuses", "merge-behind", "owner-no", "push-moved", "review-no-go-twice",
        "reviewer-limit-accept", "reviewer-limit-more", "threads-hold-merge", "usual")]
    assert len(found["ended"]) == 16 and found["rounds"] == {"reviewer": 5, "worker": 7}
    assert found["owner_answers"] == 32 and found["gave_up"] == []


def test_pr_body_reads_by_tag():
    from singlepane.engine import pr_body
    task = SimpleNamespace(url="https://t/7", title="t")
    entries = [entry("build", "done", summary="added power()"), entry("verify", "passed", command="pytest", exit=0, tail="ok"),
               {**entry("critic", "go"), "head": "h"}, {**entry("verify", "passed", command="pytest", exit=0, tail="ok"), "head": "h"}]
    renamed = {"build": {"pr_summary"}, "verify": {"pr_checks"}, "critic": {"pr_review"}}
    flow = SimpleNamespace(tags=lambda node: frozenset(renamed.get(node, ())))
    body = pr_body.render("{summary}|{checks}|{review}", entries, "h", task, "", 20, "/w", "/h", flow)
    assert body == "added power()|`pytest`: passed (exit 0)\n```\nok\n```|go\n"
    same = [{**e, "step": {"build": "worker", "verify": "checks", "critic": "reviewer"}[e["step"]]} for e in entries]
    assert pr_body.render("{summary}|{checks}|{review}", same, "h", task, "", 20, "/w", "/h", TASK) == body
    assert pr_body.render("{summary}", same, "h", task, "", 20, "/w", "/h", UNTAGGED) == "none\n"


def tagged_flow(**by_node):
    return SimpleNamespace(tags=lambda node: frozenset(by_node.get(node, ())))


def test_epics_delivering_and_finished_read_the_tags(monkeypatch):
    from singlepane.engine import epics
    flow = tagged_flow(ship={"delivers", "final"})            # a node no registry knows by name
    assert epics.delivering(flow, entry("ship", "ok"))
    assert not epics.delivering(flow, entry("ship", "failed"))
    assert not epics.delivering(flow, entry("merge", "ok"))
    assert not epics.delivering(UNTAGGED, entry("ship", "ok"))
    monkeypatch.setattr(epics, "pair", lambda engine, epic: ("master", "epic"))
    monkeypatch.setattr(epics, "subject_id", lambda subject: 1)
    monkeypatch.setattr(epics.targets, "ref_of", lambda *args: "master")
    ctx = SimpleNamespace(flow=flow, entries=[{**entry("ship", "ok"), "head": "h"}], engine=SimpleNamespace(repository="r"), facts=SimpleNamespace(subject=1),
                          local=lambda: False, git=SimpleNamespace(contains=lambda head, ref, flag: head == "h"),
                          loaded=SimpleNamespace(repository_value=lambda repository, key: "origin"))
    assert epics.finished(ctx)
    ctx.flow = UNTAGGED
    assert not epics.finished(ctx)


def test_last_output_finds_a_codehost_node_by_its_kind(monkeypatch):
    from singlepane.engine import epics, inbox
    kinds = {"publish": "codehost", "worker": "role", "gate": "git"}
    flow = SimpleNamespace(node_kind=lambda node: kinds.get(node))
    monkeypatch.setattr(epics, "flow_of", lambda engine: flow)
    engine = SimpleNamespace(loaded=SimpleNamespace(names=lambda table: ["worker"]))
    entries = [entry("worker", "ok", replies=[]), entry("publish", "ok"), entry("gate", "ok")]
    assert inbox.last_output(engine, entries).splitlines() == ["worker: ok {\"replies\": []}", "publish: ok"]
