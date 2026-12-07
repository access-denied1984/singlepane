"""The journal's end events (`data.pr` on a merge, one `ended` per task) and the weekly report (singlepane/engine/report.py)."""
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest

from singlepane.engine import api, report, run, store
from singlepane.engine.journal import Journal
from singlepane.engine.ports import Pr

from tests.engine.test_run import LOADED, NUMBER, SCRIPT, build, drive, engine_step, journal

TZ = timezone(timedelta(hours=1))


def merged_world(tmp_path):
    world, agent, engine = build(tmp_path, SCRIPT)
    drive(engine, 15)
    head = world.remote[world.branch]
    journal(tmp_path).append({"step": "owner yes on merge", "result": "yes", "head": head, "source": "owner"})
    return world, engine


def test_merge_records_pr(tmp_path):
    world, engine = merged_world(tmp_path)
    engine_step(engine)
    merge = [e for e in journal(tmp_path).read() if e.get("step") == "merge"][0]
    assert merge["result"] == "ok" and merge["data"] == {"pr": 12, "pr_url": "https://pr", "target": "main", "merged": "mc"}


def test_recovered_merge_records_pr(tmp_path):
    from tests.engine.test_run import Crash
    world, engine = merged_world(tmp_path)
    world.crash = "merge"
    with pytest.raises(Crash):
        engine_step(engine)
    world.crash = None
    engine_step(engine)
    merge = [e for e in journal(tmp_path).read() if e.get("step") == "merge"][0]
    assert merge["data"] == {"pr": 12, "pr_url": "https://pr", "target": "main", "merged": "mc"}


def test_end_is_journaled_once(tmp_path):
    world, engine = merged_world(tmp_path)
    drive(engine, 3)                        # merge, status done, close
    for _ in range(3):
        engine_step(engine)
    assert [e["ended"] for e in journal(tmp_path).read() if "ended" in e] == ["done"]


# ---- the report

def entry(at, **fields):
    return {"at": at, **fields}


def week(entries, **kw):
    kw.setdefault("pr_of", lambda ref: None)
    kw.setdefault("roles", ["worker", "reviewer"])
    return report.week(entries if isinstance(entries, dict) else {"a/b#1": entries}, kw.pop("week", "2026-W49"), TZ, **kw)


def test_report_week_boundary():
    entries = [entry("2026-12-06T22:30:00+00:00", step="merge", result="ok", data={"pr": 1, "pr_url": "u1"}),      # Sun 23:30 local
               entry("2026-12-06T23:10:00+00:00", step="merge", result="ok", data={"pr": 2, "pr_url": "u2"})]      # Mon 00:10 local
    assert [m["pr"] for m in week(entries)["merged"]] == ["u1"]
    assert [m["pr"] for m in week(entries, week="2026-W50")["merged"]] == ["u2"]


def test_report_week_and_range():
    found = week([])
    assert found["week"] == "2026-W49"
    assert found["from"] == "2026-11-30T00:00:00+01:00" and found["to"] == "2026-12-07T00:00:00+01:00"


def test_merged_field():
    entries = [entry("2026-12-02T10:00:00+00:00", step="merge", result="ok", data={"pr": 5, "pr_url": "https://x/5"}),
               entry("2026-12-02T11:00:00+00:00", step="merge", result="failed")]
    assert week(entries)["merged"] == [{"ref": "a/b#1", "pr": "https://x/5", "at": "2026-12-02T10:00:00+00:00"}]


def test_old_merge_pr_comes_from_resolver():
    entries = [entry("2026-12-02T10:00:00+00:00", step="merge", result="ok")]
    assert week(entries, pr_of=lambda ref: f"https://host/{ref}")["merged"][0]["pr"] == "https://host/a/b#1"


def test_unresolvable_pr_is_null():
    entries = [entry("2026-12-02T10:00:00+00:00", step="merge", result="ok")]
    assert week(entries)["merged"][0]["pr"] is None


def test_ended_field():
    entries = [entry("2026-12-02T10:00:00+00:00", ended="done"), entry("2026-11-20T10:00:00+00:00", ended="stopped by the owner")]
    assert week(entries)["ended"] == [{"ref": "a/b#1", "reason": "done", "at": "2026-12-02T10:00:00+00:00"}]


def test_rounds_count_handles_not_entries():
    at = "2026-12-02T10:00:00+00:00"
    entries = [entry(at, started="worker", handle="h1"), entry(at, started="worker", handle="h1"),
               entry(at, started="worker", handle="h2"), entry(at, started="reviewer", handle="h3"),
               entry(at, started="checks", handle="h4"), entry(at, started="merge")]
    assert week(entries)["rounds"] == {"worker": 2, "reviewer": 1}


def test_owner_answers_field():
    at = "2026-12-02T10:00:00+00:00"
    entries = [entry(at, step="x", result="yes", source="owner"), entry(at, step="y", answer="a", source="owner"),
               entry(at, step="z", result="ok", source="engine")]
    assert week(entries)["owner_answers"] == 2


def test_gave_up_field():
    at = "2026-12-02T10:00:00+00:00"
    found = week({"a/b#1": [entry(at, asked="worker: gave up", options={}), entry(at, asked="worker: gave up", options={})],
                  "a/b#2": [entry(at, asked="owner yes on merge", options={})]})
    assert found["gave_up"] == ["a/b#1"]


# ---- through the API

def api_server(tmp_path, stored=None):
    """A server whose daemon knows what it read (`stored`: {reference: Entry}); a host that fails is never asked."""
    def asked(*args):
        raise AssertionError("the report asked the host")
    engine = SimpleNamespace(repository="a/b", state=tmp_path, tracker=SimpleNamespace(task=asked), git=SimpleNamespace(branch=asked),
                             host=SimpleNamespace(pr_for_branch=asked))
    return SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {"a/b": engine}, state=tmp_path, facts=lambda: stored or {}), loaded=LOADED)


def test_old_journal_pr_from_the_store(tmp_path):
    Journal("a/b", 167, tmp_path).append({"step": "merge", "result": "ok", "head": "c"})
    server = api_server(tmp_path, {"a/b#167": store.Entry(None, Pr(9, "merged", "c", "main", "br-167", "https://gh/br-167"), 1.0)})
    status, found = api.ROUTES[("GET", "/api/report")](server, {}, {}, b"")
    assert status == 200 and found["merged"][0]["ref"] == "a/b#167" and found["merged"][0]["pr"] == "https://gh/br-167"


def test_api_unread_pr_is_null_and_the_host_is_not_asked(tmp_path):
    Journal("a/b", 167, tmp_path).append({"step": "merge", "result": "ok", "head": "c"})
    status, found = api.ROUTES[("GET", "/api/report")](api_server(tmp_path), {}, {}, b"")
    assert status == 200 and found["merged"][0]["pr"] is None


def test_api_bad_week(tmp_path):
    assert api.ROUTES[("GET", "/api/report")](api_server(tmp_path), {"week": "nope"}, {}, b"")[0] == 400
