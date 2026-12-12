"""The hub's poll channel and command queue (C5, C6, C9): `vataga/engine/fleet/channel.py`, `keys.py`, the poll routes."""
import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from vataga import shipped
from vataga.engine import api, settings
from vataga.engine.fleet import channel, clock, keys, store


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    monkeypatch.setattr(channel, "SEEN", {})
    return tmp_path


@pytest.fixture
def loaded(folder):
    (folder / "engine.toml").write_text(
        f'[machine]\nname = "alpha"\n[api]\ntoken_file = "{folder / "api.token"}"\n[hub]\nport = {free_port()}\npoll_wait = 1\n')
    return settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)


@pytest.fixture
def server(loaded, folder):
    found = api.Server(SimpleNamespace(state=folder / "state"), loaded, ports=(0, 0))
    found.start()
    yield found
    found.stop()


def joined(server, name="beta", token="tok-beta"):
    import hashlib
    store.save_machine(server.state, store.Machine(name, hashlib.sha256(token.encode()).hexdigest(), store.now_text(), None))
    return token


def hub(server, path, body, token):
    headers = {"authorization": f"Machine {token}"} if token else {}
    status, _, content = api.route("hub", "POST", path, {}, headers, json.dumps(body).encode())
    return status, json.loads(content)


def owner(server, path):
    headers = {"host": f"127.0.0.1:{server.local_port}", "authorization": f"Bearer {server.token}"}
    status, _, content = api.route("local", "GET", path, {}, headers, b"")
    return status, json.loads(content)


def test_poll_updates_snapshot_and_sent_at(server):
    token = joined(server)
    status, body = hub(server, "/api/hub/poll", {"machine": "beta", "sent_at": "2030-01-01T00:00:00+00:00", "version": "1.2",
                       "commit": "abc", "api_url": "https://b", "slots_free": 2, "slots_total": 3, "leases": ["owner/app#1"],
                       "capabilities": {"agents": ["claude"]}}, token)
    assert status == 200 and {"term", "hub_url", "hub_commit", "commands", "keys", "keys_sha", "tokens", "acks", "ledger"} <= set(body)
    row = store.machines(server.state)["beta"]
    assert (row.version, row.commit, row.api_url, row.slots_free, row.slots_total) == ("1.2", "abc", "https://b", 2, 3)
    assert row.poll_sent_at == "2030-01-01T00:00:00+00:00" and row.last_seen and row.capabilities == {"agents": ["claude"]}
    by = {r["name"]: r for r in owner(server, "/api/machines")[1]}
    assert by["beta"]["slots"] == {"free": 2, "total": 3} and by["beta"]["commit"] == "abc"


def test_poll_renews_listed_leases(server):
    token = joined(server)
    lease = store.grant(server.state, "owner/app#1", "beta", (1, "alpha"))
    hub(server, "/api/hub/poll", {"machine": "beta", "leases": ["owner/app#1"]}, token)
    assert store.leases(server.state)["owner/app#1"].renewed != lease.renewed


def test_poll_returns_pending_commands(server):
    token = joined(server)
    one = store.enqueue(server.state, "beta", "wake", {"reference": "owner/app#1"})
    store.enqueue(server.state, "gamma", "wake", {})
    status, body = hub(server, "/api/hub/poll", {"machine": "beta"}, token)
    assert status == 200 and [c["id"] for c in body["commands"]] == [one.id] and body["commands"][0]["kind"] == "wake"


def test_poll_held_until_command_or_wait(server):
    token = joined(server)
    began = time.monotonic()
    status, body = hub(server, "/api/hub/poll", {"machine": "beta", "wait": True}, token)
    assert status == 200 and body["commands"] == [] and time.monotonic() - began >= 0.9
    found = []
    thread = threading.Thread(target=lambda: found.append(hub(server, "/api/hub/poll", {"machine": "beta", "wait": True}, token)))
    thread.start()
    time.sleep(0.2)
    store.enqueue(server.state, "beta", "wake", {})
    thread.join(5)
    assert found and len(found[0][1]["commands"]) == 1 and time.monotonic() - began < 2.5


def test_result_recorded_once(server):
    token = joined(server)
    command = store.enqueue(server.state, "beta", "wake", {})
    first = hub(server, "/api/hub/result", {"id": command.id, "outcome": "ok", "detail": {"n": 1}}, token)
    again = hub(server, "/api/hub/result", {"id": command.id, "outcome": "refused", "detail": {}}, token)
    assert first == (200, {"ok": True}) and again[0] == 200
    assert store.result_of(server.state, command.id).outcome == "ok" and store.pending(server.state, "beta") == []
    assert hub(server, "/api/hub/result", {"id": "nope", "outcome": "ok"}, token)[0] == 404
    assert hub(server, "/api/hub/result", {"outcome": "ok"}, token)[0] == 400


def test_poll_unknown_token_401_refused(server):
    joined(server)
    assert hub(server, "/api/hub/poll", {"machine": "beta"}, "wrong") == (401, {"error": "refused"})
    assert hub(server, "/api/hub/poll", {"machine": "beta"}, None) == (401, {"error": "refused"})
    assert hub(server, "/api/hub/result", {"id": "x", "outcome": "ok"}, "wrong")[0] == 401


def test_results_in_poll_body_recorded(server):
    token = joined(server)
    command = store.enqueue(server.state, "beta", "wake", {})
    status, body = hub(server, "/api/hub/poll", {"machine": "beta", "results": [{"id": command.id, "outcome": "ok", "detail": {}}]}, token)
    assert status == 200 and body["commands"] == [] and store.result_of(server.state, command.id).outcome == "ok"


def test_poll_higher_term_409(server):
    token = joined(server)
    store.set_term(server.state, 3, "alpha", "http://h")
    assert hub(server, "/api/hub/poll", {"machine": "beta", "term": [4, "beta"]}, token) == (409, {"term": [3, "alpha"], "hub_url": "http://h"})
    assert hub(server, "/api/hub/poll", {"machine": "beta", "term": [3, "alpha"]}, token)[0] == 200


def test_poll_bad_body_400(server):
    token = joined(server)
    assert hub(server, "/api/hub/poll", {"machine": "gamma"}, token)[0] == 400


def test_machines_online_from_last_seen(server, monkeypatch):
    token = joined(server)
    now = [1000.0]
    monkeypatch.setattr(clock, "elapsed", lambda: now[0])
    assert not {r["name"]: r for r in owner(server, "/api/machines")[1]}["beta"]["online"]
    hub(server, "/api/hub/poll", {"machine": "beta"}, token)
    assert {r["name"]: r for r in owner(server, "/api/machines")[1]}["beta"]["online"]
    now[0] += 120 + 1 + server.loaded.value("hub.poll_wait") - 1      # ttl + wait is the limit
    assert {r["name"]: r for r in owner(server, "/api/machines")[1]}["beta"]["online"]
    now[0] += 2
    assert not {r["name"]: r for r in owner(server, "/api/machines")[1]}["beta"]["online"]



def test_answer_tokens_are_hashes(server):
    token = joined(server)
    status, body = hub(server, "/api/hub/poll", {"machine": "beta"}, token)
    assert token not in json.dumps(body) and store.machines(server.state)["beta"].token_sha256 in body["tokens"]


def test_keys_render_non_own_only(folder):
    (folder / "engine.toml").write_text('[machine]\nname = "alpha"\n[queue]\norder = ["a"]\n[hub]\nport = 5\n'
                                        '[repositories."owner/app"]\ndelivery = "pr"\n')
    loaded = settings.load("owner/app", machine_file=folder / "machine.toml", shipped=shipped.DIR)
    sent = keys.render({"owner/app": loaded})
    assert set(sent) == {"", "owner/app"}
    assert "queue.order" in sent[""] and "machine" not in sent[""] and "hub.port" not in sent[""]
    assert 'delivery = "pr"' in sent[""]
    assert "own" not in sent["owner/app"] and keys.sha(sent) == keys.sha(dict(sent)) != keys.sha({})


def test_keys_write_atomic_and_prunes(tmp_path):
    assert keys.write(tmp_path, {"": "queue.order = [\"a\"]\n", "owner/app": "x = 1\n", "owner/old": "y = 1\n"}) is True
    assert (tmp_path / "fleet.toml").read_text() == 'queue.order = ["a"]\n' and (tmp_path / "fleet" / "owner" / "app.toml").is_file()
    assert keys.write(tmp_path, {"": "queue.order = [\"a\"]\n", "owner/app": "x = 1\n", "owner/old": "y = 1\n"}) is False
    assert keys.write(tmp_path, {"": "", "owner/app": "x = 1\n"}) is True
    assert not (tmp_path / "fleet" / "owner" / "old.toml").exists() and (tmp_path / "fleet" / "owner" / "app.toml").is_file()
    assert keys.write(tmp_path, {"": ""}) is True
    assert not (tmp_path / "fleet").exists() or not list((tmp_path / "fleet").rglob("*"))
    assert not [p for p in tmp_path.rglob("*") if p.name.endswith(".tmp")]


def test_hub_commit_and_version_filled(server):
    token = joined(server)
    _, body = hub(server, "/api/hub/poll", {"machine": "beta"}, token)
    by = {r["name"]: r for r in owner(server, "/api/machines")[1]}
    assert body["hub_commit"] and by["alpha"]["commit"] == body["hub_commit"] and by["alpha"]["version"]


def test_poll_malformed_term_or_slots_400(server):
    token = joined(server)
    assert hub(server, "/api/hub/poll", {"machine": "beta", "term": ["a", 1]}, token)[0] == 400
    assert hub(server, "/api/hub/poll", {"machine": "beta", "slots_free": "x"}, token)[0] == 400


def test_poll_appends_journal_and_acknowledges(server):
    token = joined(server)
    batch = [{'repository': 'owner/app', 'name': '0', 'offset': 0, 'lines': ['{"asked":"help"}\n']}]
    status, body = hub(server, '/api/hub/poll', {'machine': 'beta', 'journal': batch}, token)
    assert status == 200 and body['acks']['journal'] == {'owner/app#0': 17}
    assert (server.state / 'fleet/replica/beta/journal/owner/app/0.jsonl').read_bytes() == b'{"asked":"help"}\n'
