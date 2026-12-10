"""The read endpoints and serializers of the HTTP API: /api/tasks, /api/task, /api/inbox, /api/queue."""
from vataga import shipped
import json
from types import SimpleNamespace

import pytest

from vataga.engine import api, api_json, daemon, inbox, run, settings
from vataga.engine.refs import Ref
from vataga.engine.inbox import Item, Option, Question
from vataga.engine.journal import Journal


def row(**changes):
    return daemon.Row(**{"reference": "a/b#5", "title": "t", "step": "worker", "state": "waiting", "since": "2026-12-01 10:00",
                         "last_output": "worker: done", "pr": "https://x/pr/1", **changes})


def test_tasks_maps_none_pr_to_null():
    found = api_json.task(row(pr="none", since=""))
    assert found["pr"] is None and found["since"] is None
    assert found["ref"] == "a/b#5" and found["last_output"] == "worker: done"


LOADED = settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR)


def test_ref_with_slash_round_trips():
    assert api_json.parse_ref(LOADED, "a%2Fb%2363") == Ref("a/b", "task", "63")
    assert api_json.parse_ref(LOADED, "a/b#63").text() == "a/b#63"
    with pytest.raises(ValueError):
        api_json.parse_ref(LOADED, "nonsense")


def engine_of(tmp_path, monkeypatch, state="closed"):
    task = SimpleNamespace(state=state, title="done thing")
    facts = SimpleNamespace(task=task, title=task.title, closed=state == "closed")
    monkeypatch.setattr(run, "read", lambda engine, ref, entries=None: facts)       # what the registry entry reads is not under test here
    return SimpleNamespace(repository="a/b", state=tmp_path, loaded=LOADED, workflow=None, tracker=SimpleNamespace(task=lambda n: task),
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


# ---- GET /api/settings

def settings_server(tmp_path, monkeypatch, machine=""):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(machine)
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    return SimpleNamespace(daemon=SimpleNamespace(machine_file=tmp_path / "machine.toml"), loaded=loaded)


def test_get_settings_serves_the_view_and_the_listener_is_the_one_route_sets(tmp_path, monkeypatch):
    server = settings_server(tmp_path, monkeypatch, '[agents.claude.env]\nTOKEN = "abc123"\n')
    status, found = api.ROUTES[("GET", "/api/settings")](server, {"section": "agents"}, {":listener": "public"}, b"")
    assert status == 200 and found["listener"] == "public" and "abc123" not in json.dumps(found)
    assert api.ROUTES[("GET", "/api/settings")](server, {"section": "agents"}, {}, b"")[1]["listener"] == "local"


def test_get_settings_unknown_repository_404(tmp_path, monkeypatch):
    server = settings_server(tmp_path, monkeypatch)
    assert api.ROUTES[("GET", "/api/settings")](server, {"repository": "no/such"}, {}, b"")[0] == 404


def test_get_settings_answers_an_unexpected_error_without_its_text(tmp_path, monkeypatch):
    from vataga.engine import settings_view
    server = settings_server(tmp_path, monkeypatch, '[agents.claude.env]\nTOKEN = "abc123"\n')
    monkeypatch.setattr(settings_view, "view", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom abc123")))
    assert api.ROUTES[("GET", "/api/settings")](server, {"section": "agents"}, {}, b"") == (500, {"error": "internal error"})


def test_route_overwrites_the_listener_header_and_dispatch_decodes_a_name(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setitem(api.ROUTES, ("GET", "/api/roles/{name}/instruction"), lambda server, query, headers, body: (seen.update(headers) or 200, {}))
    server = SimpleNamespace()
    api.dispatch(server, "GET", "/api/roles/a%2Fb/instruction", {}, {":name": "evil"}, b"")
    assert seen[":name"] == "a/b"
    monkeypatch.setattr(api, "ACTIVE", SimpleNamespace(local_port=1, loaded=None, token="t"))
    monkeypatch.setitem(api.ROUTES, ("GET", "/api/test"), lambda server, query, headers, body: (200, {"l": headers[":listener"]}))
    status, _, content = api.route("local", "GET", "/api/test", {}, {"host": "127.0.0.1:1", "authorization": "Bearer t", ":listener": "public"}, b"")
    assert json.loads(content) == {"l": "local"}


def providers_server(tmp_path, monkeypatch, readings=()):
    server = settings_server(tmp_path, monkeypatch)
    server.daemon.state = tmp_path / "state"
    server.daemon.state.mkdir(exist_ok=True)
    (server.daemon.state / "providers.jsonl").write_text("".join(json.dumps(r) + "\n" for r in readings))
    from vataga.engine import settings_view
    from vataga.accounts.usage import Window, Windows
    idle = Windows(Window(1, None), Window(1, None))
    monkeypatch.setattr(settings_view.providers, "READERS", {"claude": lambda *a, **k: idle, "codex": lambda *a, **k: idle})
    return server


def reading(at, provider="claude"):
    return {"at": at.isoformat(), "provider": provider, "five_hour": 11, "week": 22, "five_hour_resets": None, "week_resets": None}


def test_providers_api(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    latest = reading(now - timedelta(seconds=10))
    server = providers_server(tmp_path, monkeypatch, [reading(now - timedelta(days=1)), latest])
    status, found = api.ROUTES[("GET", "/api/providers")](server, {}, {}, b"")
    by = {p["name"]: p for p in found}
    assert status == 200 and set(by["claude"]) == {"name", "kind", "state", "reason", "reopens", "reading"}
    assert by["claude"]["reading"] == {"at": latest["at"], "five_hour": 11, "week": 22,
                                      "five_hour_resets": None, "week_resets": None, "stale": False}
    assert by["codex"]["reading"] is None
    old = providers_server(tmp_path, monkeypatch, [reading(now - timedelta(hours=1))])
    assert {p["name"]: p for p in api.ROUTES[("GET", "/api/providers")](old, {}, {}, b"")[1]}["claude"]["reading"]["stale"] is True


def test_item_json_carries_question_and_recommended():
    found = Item("a/b#5", "5", "t", "worker", ["done"], None, "", "abc")
    shown = api_json.item(found, "a/b#5@7")
    assert shown["question"] is None and shown["recommended"] is None
    asked = inbox.question_of(LOADED, {"question": "Who?", "options": [{"id": "x", "label": "Me", "recommended": True}, {"id": "y", "label": "You", "detail": "d"}]})
    shown = api_json.item(Item("a/b#5", "5", "t", "worker", ["done"], None, "", "abc", question=asked, recommended="x"), "a/b#5@7")
    assert shown["recommended"] == "x"
    assert shown["question"] == {"text": "Who?", "done": [], "not_done": [], "options": [
        {"id": "x", "label": "Me", "detail": "", "recommended": True}, {"id": "y", "label": "You", "detail": "d", "recommended": False}]}


def structured_item(**changes):
    options = (Option("worker-runs", "The worker runs it", "on this box", True), Option("stop", "Nobody does it"))
    return Item("a/b#5", "5", "t", "worker", ["done", "retry", "stop"], None, "", "abc",
                question=Question("Who runs it?", (), (), options), recommended="worker-runs", **changes)


def test_choices_order():
    found = api_json.item(structured_item(), "a/b#5@3")
    assert [c["key"] for c in found["choices"]] == ["a:worker-runs", "a:stop", "e:done", "e:retry", "e:stop"]
    assert found["choices"][1] == {"key": "a:stop", "label": "Nobody does it", "recommended": False}
    assert found["choices"][2] == {"key": "e:done", "label": "done", "recommended": False}
    assert found["choices"][0]["recommended"] is True and found["kind"] == "question"


def test_an_engine_option_is_recommended_by_the_settings_ask():
    asked = Item("a/b#5", "5", "t", "reviewer: round limit", ["one more round", "stop"], None, "", "abc", recommended="one more round")
    assert [(c["key"], c["recommended"]) for c in api_json.item(asked, "a/b#5@3")["choices"]] == [("e:one more round", True), ("e:stop", False)]


# ---- POST /api/task/stop

def stop_server(tmp_path, entries):
    engine = SimpleNamespace(repository="a/b", state=tmp_path, loaded=LOADED, workflow=None)
    journal = Journal("a/b", "3", tmp_path)
    for entry in entries:
        journal.append(entry)
    kicked = []
    server = SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {"a/b": engine}, state=tmp_path, facts=dict,
                                                    kick=SimpleNamespace(set=lambda: kicked.append(1))), loaded=LOADED)
    return server, journal


def post_stop(server, ref="a/b#3"):
    return api.ROUTES[("POST", "/api/task/stop")](server, {}, {}, json.dumps({"ref": ref}).encode())


RUNNING_ROUND = [{"started": "worker", "handle": "h1", "runs": "agent", "source": "engine"}]


def test_stop_records_one_stopping_entry_and_wakes_the_daemon(tmp_path):
    server, journal = stop_server(tmp_path, RUNNING_ROUND)
    assert post_stop(server) == (200, {"ok": True})
    assert journal.read()[-1]["stopping"] == [{"step": "worker", "handle": "h1"}] and journal.read()[-1]["source"] == "owner"


def test_stop_twice_is_409(tmp_path):
    server, _ = stop_server(tmp_path, RUNNING_ROUND)
    assert post_stop(server)[0] == 200
    assert post_stop(server)[0] == 409


def test_stop_ended_is_409(tmp_path):
    server, _ = stop_server(tmp_path, [*RUNNING_ROUND, {"step": "worker", "result": "done"}, {"ended": "done", "again": ""}])
    assert post_stop(server)[0] == 409


def test_stop_without_running_agent(tmp_path):
    server, journal = stop_server(tmp_path, [{"step": "worker", "result": "done"}])
    assert post_stop(server)[0] == 200
    assert journal.read()[-1]["action"] == "stop" and journal.read()[-1]["aborted"] == []


def test_stop_bad_body_is_400_and_unknown_repository_404(tmp_path):
    server, _ = stop_server(tmp_path, RUNNING_ROUND)
    assert api.ROUTES[("POST", "/api/task/stop")](server, {}, {}, b"{}")[0] == 400
    assert post_stop(server, "nope#3")[0] == 404
