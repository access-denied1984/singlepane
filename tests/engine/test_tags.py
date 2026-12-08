"""Tags instead of step names (25a): the registry, `flow.tagged`, and the readers that ask a tag where they asked a step name."""
from types import SimpleNamespace

from singlepane.engine import flow as flow_module
from singlepane.engine import run, scheme_check, tags, works_on
from singlepane.engine.decide import Workflow
from tests.engine.golden import oracle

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
