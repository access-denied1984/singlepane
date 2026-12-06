"""The read endpoints and serializers of the HTTP API: /api/tasks, /api/task, /api/inbox, /api/queue."""
import json
from types import SimpleNamespace

import pytest

from singlepane.engine import api, api_json, daemon, inbox, run, settings
from singlepane.engine.refs import Ref
from singlepane.engine.inbox import Item
from singlepane.engine.journal import Journal


def row(**changes):
    return daemon.Row(**{"reference": "a/b#5", "title": "t", "step": "worker", "state": "waiting", "since": "2026-12-01 10:00",
                         "last_output": "worker: done", "pr": "https://x/pr/1", **changes})


def test_tasks_maps_none_pr_to_null():
    found = api_json.task(row(pr="none", since=""))
    assert found["pr"] is None and found["since"] is None
    assert found["ref"] == "a/b#5" and found["last_output"] == "worker: done"


LOADED = settings.load(None, machine_file="/nonexistent/machine.toml")


def test_ref_with_slash_round_trips():
    assert api_json.parse_ref(LOADED, "a%2Fb%2363") == Ref("a/b", "task", "63")
    assert api_json.parse_ref(LOADED, "a/b#63").text() == "a/b#63"
    with pytest.raises(ValueError):
        api_json.parse_ref(LOADED, "nonsense")


def engine_of(tmp_path, monkeypatch, state="closed"):
    task = SimpleNamespace(state=state, title="done thing")
    facts = SimpleNamespace(task=task, title=task.title, closed=state == "closed")
    monkeypatch.setattr(run, "read", lambda engine, ref, entries=None: facts)       # what the registry entry reads is not under test here
    return SimpleNamespace(repository="a/b", state=tmp_path, loaded=LOADED, tracker=SimpleNamespace(task=lambda n: task),
                           host=SimpleNamespace(pr_for_branch=lambda b: None), git=SimpleNamespace(branch=lambda t: "br"))


def test_detail_of_a_closed_task(tmp_path, monkeypatch):
    engine = engine_of(tmp_path, monkeypatch)
    journal = Journal("a/b", "3", tmp_path)
    for entry in ({"step": "worker", "result": "done"}, {"step": "reviewer", "result": "go"}, {"step": "merge", "result": "merged"}):
        journal.append(entry)
    found = api_json.detail(engine, Ref("a/b", "task", "3", ""), journal.read())
    assert found["closed"] is True and found["step"] is None and found["pr"] is None and found["ref"] == "a/b#3"
    assert [e["index"] for e in found["history"]] == [0, 1, 2] and found["history"][1]["result"] == "go"


def test_inbox_items_carry_qid():
    entries = [{"step": "worker", "result": "done"}] + [{"step": "x", "result": "y"}] * 5 + [{"asked": "owner yes on merge", "options": {}}, ]
    assert inbox.qid_of("a/b#5", entries) == "a/b#5@6"
    assert inbox.qid_of("a/b#5", entries + [{"step": "owner yes on merge", "result": "yes"}]) is None
    found = api_json.item(Item("a/b#5", "5", "t", "owner yes on merge", ["yes"], None, "", "abc"), "a/b#5@7")
    assert found["qid"] == "a/b#5@7" and found["pr"] is None and found["output"] is None and found["head"] == "abc"


def test_queue_lists_the_rows_in_order():
    loaded = SimpleNamespace(value={"queue.mode": "always", "queue.parallel": 2}.get)
    found = api_json.queue(loaded, [row(), row(reference="a/b#6")])
    assert found["order"] == ["a/b#5", "a/b#6"] and found["mode"] == "always" and len(found["tasks"]) == 2


def test_unknown_repository_404(tmp_path):
    server = SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {}, state=tmp_path, facts=dict), loaded=None)
    status, body = api.ROUTES[("GET", "/api/task")](server, {"ref": "nope#1"}, {}, b"")
    assert status == 404
    assert api.ROUTES[("GET", "/api/task")](server, {"ref": "bad"}, {}, b"")[0] == 400


def test_routes_are_registered_and_json_serializable(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "task_rows", lambda loaded, engines, state, facts: [row(pr="none")])
    loaded = SimpleNamespace(value={"queue.mode": "always", "queue.parallel": 2}.get)
    server = SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {}, state=tmp_path, facts=dict), loaded=loaded)
    status, found = api.ROUTES[("GET", "/api/tasks")](server, {}, {}, b"")
    assert status == 200 and json.dumps(found) and found[0]["pr"] is None
    assert api.ROUTES[("GET", "/api/queue")](server, {}, {}, b"")[1]["order"] == ["a/b#5"]
    assert api.ROUTES[("GET", "/api/inbox")](server, {}, {}, b"") == (200, [])


def test_a_task_reference_answers_with_its_workflow_id_and_number(tmp_path, monkeypatch):
    engine = engine_of(tmp_path, monkeypatch)
    Journal("a/b", "12", tmp_path).append({"step": "worker", "result": "done"})
    server = SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {"a/b": engine}, state=tmp_path, facts=dict), loaded=LOADED)
    status, body = api.ROUTES[("GET", "/api/task")](server, {"ref": "a%2Fb%2312"}, {}, b"")
    assert status == 200
    assert (body["ref"], body["id"], body["workflow"], body["number"]) == ("a/b#12", "12", "task", 12)
    assert api.ROUTES[("GET", "/api/task")](server, {"ref": "a%2Fb%23y-1"}, {}, b"")[0] == 400
