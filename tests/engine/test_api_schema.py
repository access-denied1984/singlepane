"""The API schema (C5): it covers every JSON route and event kind, every object in it is closed, and real answers fit it."""
from vataga import shipped
import json
import re
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from vataga.engine import api, chat, daemon, events, machine_file, settings, watch
from vataga.engine.journal import Journal
from tests.engine.conftest import problems, schema, validator
from tests.engine.test_inbox import CUSTOM, at_worker_question

ENGINE = Path(api.__file__).parent


def test_every_json_route_has_schema():
    expected = {f"{method} {path}" for method, path in api.ROUTES if path != "/api/events"} | {"GET /health", "POST /api/session"}
    assert set(schema()["routes"]) == expected
    for key, statuses in schema()["routes"].items():
        assert any(status.startswith("2") for status in statuses), key


def test_every_event_kind_has_schema():
    appended = {kind for file in ENGINE.rglob("*.py") for kind in re.findall(r'\.append\("([a-z_]+)", \{', file.read_text())}
    assert {"journal", "queue", "chat", "settings", "webhook"} <= appended
    assert set(schema()["events"]) == appended | {events.RESET}


def nodes(found):
    if isinstance(found, dict):
        yield found
        found = list(found.values())
    if isinstance(found, list):
        for one in found:
            yield from nodes(one)


def test_schemas_closed():
    assert set(schema()) == {"routes", "events", "$defs"}
    for node in nodes(schema()):
        kinds = node.get("type", [])
        if "object" in ([kinds] if isinstance(kinds, str) else kinds) or "properties" in node or "patternProperties" in node:
            assert node.get("additionalProperties") is False, node
    for section in ("routes", "events"):
        for name, found in schema()[section].items():
            for one in (found.values() if section == "routes" else [found]):
                jsonschema.Draft202012Validator.check_schema({**one, "$defs": schema()["$defs"]})


@pytest.fixture
def loaded(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[api]\ntoken_file = "{tmp_path / "api.token"}"\n')
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


@pytest.fixture
def server(loaded, tmp_path):
    engine = SimpleNamespace(loaded=loaded, state=tmp_path, repository="a/b")
    found = api.Server(SimpleNamespace(engines=lambda: {"a/b": engine}, state=tmp_path, facts=dict), loaded, ports=(0, 0))
    found.start()
    yield found
    found.stop()


def ask(server, path, method="GET", token=True, query=None):
    headers = {"host": f"127.0.0.1:{server.local_port}", **({"authorization": f"Bearer {server.token}"} if token else {})}
    status, _, body = api.route("local", method, path, query or {}, headers, b"")
    return status, json.loads(body)


def test_answers_validate(server, tmp_path, api_contract):
    server.daemon.machine_file = tmp_path / "machine.toml"
    status, found = ask(server, "/api/settings")
    assert status == 200 and set(found) == {"version", "sections"}
    for section in ("web", "providers", "roles"):
        status, found = ask(server, "/api/settings", query={"section": section})
        assert status == 200 and found["section"] == section
    assert ask(server, "/health")[0] == 200
    assert ask(server, "/api/look")[0] == 200
    assert ask(server, "/api/look", token=False)[0] == 401
    assert ask(server, "/api/roles/worker/instruction", "PUT", token=False)[0] == 401
    assert api.ROUTES[("GET", "/api/task")](server, {"ref": "bad"}, {}, b"")[0] == 400
    assert api_contract == []


def test_renamed_field_fails(server, api_contract, monkeypatch):
    status, found = ask(server, "/api/look")
    assert status == 200 and problems("GET /api/look", 200, found) == []
    renamed = {("colours" if key == "theme" else key): value for key, value in found.items()}
    assert problems("GET /api/look", 200, renamed)
    monkeypatch.setattr(api, "look", lambda *args: renamed)
    assert ask(server, "/api/look")[0] == 200
    assert api_contract and all("GET /api/look 200" in one for one in api_contract)
    api_contract.clear()


def test_direct_calls_are_checked(server, api_contract, monkeypatch):
    """Tests also call the module's functions themselves, past `ROUTES` and `route`."""
    with monkeypatch.context() as patched:
        patched.setattr(api, "look", lambda *args: {"colours": {}})
        api.get_look(server, {}, {}, b"")
    assert api_contract and all("GET /api/look 200" in one for one in api_contract)
    api_contract.clear()
    with monkeypatch.context() as patched:
        patched.setattr(api, "version", lambda: 5)
        api.health(server)
    assert api_contract and all("GET /health 200" in one for one in api_contract)
    api_contract.clear()
    real = api.reply
    monkeypatch.setattr(api, "reply", lambda status, body, headers=None: real(status, {**body, "extra": 1}))
    for function, key in ((api.public, "GET /api/look 401"), (api.dispatch, "GET /api/look 200")):
        function(server, "GET", "/api/look", {}, {}, b"")
        assert api_contract and all(key in one for one in api_contract)
        api_contract.clear()


def test_settings_shapes_are_closed(server, tmp_path, api_contract):
    """The list of sections, one section and the whole view are three answers; a mix of them is none."""
    server.daemon.machine_file = tmp_path / "machine.toml"
    index = ask(server, "/api/settings")[1]
    web, providers, roles = (ask(server, "/api/settings", query={"section": name})[1] for name in ("web", "providers", "roles"))
    full = api.settings_view.view(server.daemon.machine_file, None, "local")
    for found in (index, web, providers, roles, full):
        assert problems("GET /api/settings", 200, found) == []
    without = lambda found, key: {name: value for name, value in found.items() if name != key}
    for wrong in ({**index, "editable": True}, {**web, "providers": []}, without(providers, "providers"), {**providers, "roles": []},
                  without(roles, "roles"), without(roles, "providers"), without(full, "providers"), without(full, "roles")):
        assert problems("GET /api/settings", 200, wrong), sorted(wrong)
    for found in (index, web):
        assert problems("PUT /api/settings", 200, found)
    assert problems("PUT /api/settings", 200, full) == []


def test_an_unlisted_status_fails():
    assert problems("GET /api/look", 418, {"error": "x"}) == ["GET /api/look 418: no schema"]


def test_chat_answers_validate(server, tmp_path, api_contract):
    engine = server.daemon.engines()["a/b"]
    ref = api.api_json.parse_ref(engine.loaded, "a/b#3")
    chat.record(engine, ref, chat.outbox(engine, ref), {"id": "m1", "text": "hello", "state": chat.QUEUED})
    status, found = api.ROUTES[("GET", "/api/chat")](server, {"ref": "a/b#3", "id": "m1"}, {}, b"")
    assert status == 200 and found["text"] == "hello"
    assert api.ROUTES[("GET", "/api/chat")](server, {"ref": "a/b#3", "id": "none"}, {}, b"")[0] == 404
    assert api_contract == []


def test_epic_rows_validate():
    row = daemon.Row(reference="a/b#5", title="t", step="queued", state="queued", since="", last_output="", pr="none", number=5)
    for epic, position in ((None, None), ({"ref": "a/b#e-1", "read": False}, None),
                           ({"ref": "a/b#e-1", "title": "E", "done": 1, "all": 2, "read": True}, 1)):
        found = api.api_json.task(daemon.replace(row, epic=epic, position=position))
        assert problems("GET /api/tasks", 200, [found]) == []


def event_problems(event):
    return [error.message for error in validator("events", event["kind"]).iter_errors(event)]


def test_events_validate(loaded, tmp_path):
    """Each kind as its producer writes it, read back from the log."""
    engine = SimpleNamespace(loaded=loaded, state=tmp_path, repository="a/b")
    ref = api.api_json.parse_ref(loaded, "a/b#3")
    log = events.Log(tmp_path, 100)
    watcher = watch.Watcher(tmp_path)
    watcher.publish(log)
    Journal("a/b", "3", tmp_path).append({"step": "worker", "result": "done"})
    watcher.publish(log)
    chat.record(engine, ref, chat.outbox(engine, ref), {"id": "m1", "text": "hello", "state": chat.SENDING})
    daemon.Daemon.record_wake(SimpleNamespace(event_log=log), "a/b", None, "push", None, "poll")
    machine = tmp_path / "machine.toml"
    host = SimpleNamespace(loaded=loaded, events=log, daemon=SimpleNamespace(
        machine_file=machine, state=tmp_path, engines=dict, facts=dict, reload=lambda force=False: None))
    assert api.put_queue(host, {}, {}, b'{"parallel": 2}')[0] == 200
    api.commit(host, {}, machine_file.read(settings.engine_file(machine))[1], {}, [], lambda text: text)
    found = log.after(0)
    assert {one["kind"] for one in found} == set(schema()["events"]) - {events.RESET}
    for one in found:
        assert event_problems(one) == [], one
    frame = next(events.stream(log, 999, keepalive=1, interval=0, clock=lambda: 0, closing=lambda: False)).decode()
    assert f"event: {events.RESET}\ndata: {{}}\n" in frame
    assert list(validator("events", events.RESET).iter_errors({})) == []


def test_inbox_item_with_reason_and_custom_choices_validates(tmp_path, api_contract):
    engine = at_worker_question(tmp_path, CUSTOM)[2]
    host = SimpleNamespace(daemon=SimpleNamespace(state=engine.state, engines=lambda: {engine.repository: engine}, facts=dict))
    status, found = api.get_inbox(host, {}, {}, b"")
    assert status == 200 and len(found) == 1 and found[0]["reason"]
    custom = found[0]["choices"][0]
    assert set(custom) == {"key", "label", "detail", "recommended", "action", "text"} and custom["key"] == "c:0"
    assert api_contract == []
    plain = {"key": "e:stop", "label": "stop", "recommended": False}
    for choice in ({**custom, "extra": 1}, {key: value for key, value in custom.items() if key != "action"},
                   {**plain, "action": "retry"}, {**plain, "key": "c:1"}):
        assert problems("GET /api/inbox", 200, [{**found[0], "choices": [choice]}]), choice
    assert problems("GET /api/inbox", 200, [{key: value for key, value in found[0].items() if key != "reason"}])
    assert problems("GET /api/inbox", 200, [{**found[0], "reason": None}]) == []


def test_inbox_item_needs_epic_and_position(tmp_path):
    engine = at_worker_question(tmp_path, CUSTOM)[2]
    host = SimpleNamespace(daemon=SimpleNamespace(state=engine.state, engines=lambda: {engine.repository: engine}, facts=dict))
    found = api.get_inbox(host, {}, {}, b"")[1][0]
    assert {"epic", "position"} <= set(found)
    for key in ("epic", "position"):
        assert problems("GET /api/inbox", 200, [{k: v for k, v in found.items() if k != key}]), key
    assert problems("GET /api/inbox", 200, [{**found, "epic": {"ref": "a/b#e-1", "read": False}, "position": 2}]) == []
    assert problems("GET /api/inbox", 200, [{**found, "position": "2"}])


def test_queue_page_view_validates(server, api_contract):
    status, page = api.ROUTES[("GET", "/api/queue")](server, {"view": "page"}, {}, b"")
    assert status == 200 and "tasks" not in page
    assert api_contract == []
    status, full = api.ROUTES[("GET", "/api/queue")](server, {}, {}, b"")
    assert "tasks" in full
    assert problems("GET /api/queue", 200, full) == []
    assert problems("GET /api/queue", 200, {**page, "extra": 1})
    assert problems("GET /api/queue", 200, {**full, "extra": 1})
    assert problems("PUT /api/queue", 200, page)
    assert problems("PUT /api/queue", 200, {key: value for key, value in full.items() if key != "mode"})
