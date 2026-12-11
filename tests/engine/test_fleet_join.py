"""The hub's runner listener (C5 join), the owner's machine routes (C10) and `vataga machine join`."""
from vataga import shipped
import json
import socket
import stat
import threading
import tomllib
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from vataga import cli
from vataga.engine import api, settings
from vataga.engine.fleet import routes, store


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    return tmp_path


@pytest.fixture
def loaded(folder):
    (folder / "engine.toml").write_text(
        f'[machine]\nname = "alpha"\n[api]\ntoken_file = "{folder / "api.token"}"\n[hub]\nport = {free_port()}\n')
    return settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)


@pytest.fixture
def server(loaded, folder):
    found = api.Server(SimpleNamespace(state=folder / "state"), loaded, ports=(0, 0))
    found.start()
    yield found
    found.stop()


def hub(server, method, path, body=None, headers=None):
    data = b"" if body is None else json.dumps(body).encode()
    status, _, content = api.route("hub", method, path, {}, headers or {}, data)
    return status, json.loads(content)


def owner(server, method, path, body=None, listener="local"):
    port = server.local_port if listener == "local" else server.public_port
    headers = {"host": f"127.0.0.1:{port}", "authorization": f"Bearer {server.token}"}
    status, _, content = api.route(listener, method, path, {}, headers, b"" if body is None else json.dumps(body).encode())
    return status, json.loads(content)


def code(server):
    return store.make_code(server.state, 600, datetime.now(timezone.utc))


def join(server, name="beta", given=None):
    return hub(server, "POST", "/api/hub/join", {"code": given or code(server), "machine": name})


def test_join_gives_token_stores_hash(server):
    status, body = join(server)
    assert status == 200 and set(body) == {"token", "hub_url", "term"}
    row = store.machines(server.state)["beta"]
    assert row.token_sha256 != body["token"] and not row.hub
    assert store.by_token(server.state, body["token"]).name == "beta"
    assert body["token"] not in (server.state / "fleet" / "machines.json").read_text()


def test_join_code_reused_403(server):
    one = code(server)
    assert join(server, given=one)[0] == 200
    assert join(server, "gamma", given=one)[0] == 403


def test_join_expired_403(server):
    old = store.make_code(server.state, 60, datetime.now(timezone.utc) - timedelta(seconds=120))
    assert join(server, given=old)[0] == 403
    assert "beta" not in store.machines(server.state)


def test_join_name_taken_409(server):
    assert join(server)[0] == 200
    assert join(server)[0] == 409
    assert join(server, "alpha")[0] == 409      # the hub's own row


def test_join_bad_body_400(server):
    assert hub(server, "POST", "/api/hub/join", {"code": "x"})[0] == 400
    assert hub(server, "POST", "/api/hub/join", {"code": "x", "machine": "Bad Name"})[0] == 400
    assert api.route("hub", "POST", "/api/hub/join", {}, {}, b"[")[0] == 400


def test_hub_listener_refuses_local_token(server, monkeypatch):
    monkeypatch.setitem(routes.HUB_ROUTES, ("POST", "/api/hub/poll"), lambda s, q, headers, body: (200, {}))
    assert hub(server, "GET", "/api/machines", headers={"authorization": f"Bearer {server.token}"})[0] == 404
    assert hub(server, "POST", "/api/hub/poll", {}, headers={"authorization": f"Bearer {server.token}"})[0] == 401
    assert hub(server, "POST", "/api/hub/poll", {}, headers={"authorization": f"Machine {server.token}"})[0] == 401
    assert hub(server, "POST", "/api/hub/poll", {})[0] == 401


def test_hub_listener_serves_only_hub_routes(server, monkeypatch):
    token = join(server)[1]["token"]
    monkeypatch.setitem(routes.HUB_ROUTES, ("POST", "/api/hub/poll"), lambda s, q, headers, body: (200, {"who": headers[":machine"]}))
    assert hub(server, "POST", "/api/hub/poll", {}, headers={"authorization": f"Machine {token}"}) == (200, {"who": "beta"})
    assert hub(server, "GET", "/api/tasks", headers={"authorization": f"Machine {token}"})[0] == 404


@pytest.mark.parametrize("listener", ["local", "public"])
def test_local_listener_404_for_hub_routes(server, listener):
    port = server.local_port if listener == "local" else server.public_port
    headers = {"host": f"127.0.0.1:{port}", "authorization": f"Bearer {server.token}"}
    for method, path in (("POST", "/api/hub/join"), ("POST", "/api/hub/poll"), ("GET", "/api/hub/x")):
        assert api.route(listener, method, path, {}, headers, b"{}")[0] == 404
    assert api.route("public", "POST", "/api/hub/promote", {}, headers, b"{}")[0] == 404


def test_promote_is_not_hidden_on_local(server, monkeypatch):
    monkeypatch.setitem(api.ROUTES, ("POST", "/api/hub/promote"), lambda s, q, h, b: (200, {"term": 1}))
    assert owner(server, "POST", "/api/hub/promote", {}) == (200, {"term": 1})


def test_join_code_local_only(server):
    status, body = owner(server, "POST", "/api/machines/join-code", {})
    assert status == 200 and set(body) == {"code", "expires", "command"}
    assert body["code"] in body["command"] and body["command"].startswith("vataga machine join ")
    assert store.use_code(server.state, body["code"], datetime.now(timezone.utc))
    assert owner(server, "POST", "/api/machines/join-code", {}, listener="public")[0] in (401, 403, 404)
    assert routes.join_code(server, {}, {":listener": "public"}, b"{}")[0] == 404


def test_revoke_then_by_token_none(server):
    token = join(server)[1]["token"]
    assert owner(server, "DELETE", "/api/machines/beta") == (200, {"ok": True})
    assert store.by_token(server.state, token) is None
    assert owner(server, "DELETE", "/api/machines/beta")[0] == 404


def test_delete_hub_row_409(server):
    status, body = owner(server, "DELETE", "/api/machines/alpha")
    assert status == 409 and "alpha" in store.machines(server.state)


def test_machines_lists_hub_and_joined(server):
    join(server)
    status, rows = owner(server, "GET", "/api/machines")
    assert status == 200
    by = {row["name"]: row for row in rows}
    assert set(by) == {"alpha", "beta"} and by["alpha"]["hub"] and by["alpha"]["online"]
    assert not by["beta"]["hub"] and not by["beta"]["online"] and by["beta"]["last_seen"] is None
    assert by["beta"]["slots"] == {"free": 0, "total": 0} and by["beta"]["leases"] == []
    assert "token_sha256" not in json.dumps(rows)


def test_machine_online_by_last_seen(server):
    join(server)
    row = store.machines(server.state)["beta"]
    store.save_machine(server.state, store.Machine(**{**row.__dict__, "last_seen": store.now_text()}))
    store.grant(server.state, "owner/app#1", "beta", (1, "alpha"))
    by = {r["name"]: r for r in owner(server, "GET", "/api/machines")[1]}
    assert by["beta"]["online"] and by["beta"]["leases"] == ["owner/app#1"]


def test_roles_named_route_unchanged(server, monkeypatch):
    assert api.NAMED_ROUTES[0][1] == "/api/roles/{name}/instruction"
    monkeypatch.setitem(api.ROUTES, ("GET", "/api/roles/{name}/instruction"), lambda s, q, headers, body: (200, {"name": headers[":name"]}))
    assert owner(server, "GET", "/api/roles/a%20b/instruction") == (200, {"name": "a b"})
    assert owner(server, "GET", "/api/roles/a/other")[0] == 404


def test_no_hub_listener_by_default(folder):
    (folder / "engine.toml").write_text(f'[api]\ntoken_file = "{folder / "api.token"}"\n')
    plain = settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)
    found = api.Server(SimpleNamespace(state=folder / "state"), plain, ports=(0, 0))
    found.start()
    try:
        assert set(found.listeners) == {"local", "public"}
        assert not (folder / "state" / "fleet").exists()
    finally:
        found.stop()


def test_hub_self_token_created_once(server, loaded, folder):
    file = folder / "hub-token"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    token = file.read_text().strip()
    row = store.machines(server.state)["alpha"]
    assert row.hub and store.by_token(server.state, token).name == "alpha"
    assert token not in (server.state / "fleet" / "machines.json").read_text()
    routes.ensure_self(loaded, server.state)
    assert file.read_text().strip() == token and store.machines(server.state)["alpha"] == row


def test_http_join_over_the_listener(server):
    body = json.dumps({"code": code(server), "machine": "beta"}).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{server.hub_port}/api/hub/join", data=body, method="POST")
    with urllib.request.urlopen(request) as answer:
        assert json.loads(answer.read())["token"]


# the CLI

class FakeHub(BaseHTTPRequestHandler):
    seen = []
    status = 200

    def do_POST(self):
        FakeHub.seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        out = json.dumps({"token": "tok-1", "hub_url": "x", "term": None} if FakeHub.status == 200 else {"error": "bad code"}).encode()
        self.send_response(FakeHub.status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_hub():
    FakeHub.seen, FakeHub.status = [], 200
    found = HTTPServer(("127.0.0.1", 0), FakeHub)
    threading.Thread(target=found.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{found.server_address[1]}"
    found.shutdown()
    found.server_close()


def machine_args(folder, *rest):
    return ["--config", str(folder / "machine.toml"), "machine", *rest]


def test_cli_join_writes_token_0600_and_keys(folder, fake_hub):
    text = "# mine\n[api]\nport = 9000\n"
    (folder / "engine.toml").write_text(text)
    assert cli.main(machine_args(folder, "join", fake_hub, "abc", "--name", "beta")) == 0
    assert FakeHub.seen == [("/api/hub/join", {"code": "abc", "machine": "beta"})]
    file = folder / "hub-token"
    assert file.read_text().strip() == "tok-1" and stat.S_IMODE(file.stat().st_mode) == 0o600
    data = tomllib.loads((folder / "engine.toml").read_text())
    assert data == {"api": {"port": 9000}, "hub": {"url": fake_hub}, "machine": {"name": "beta"}}
    assert (folder / "engine.toml").read_text().startswith(text)


def test_cli_join_refuses_existing_token(folder, fake_hub, capsys):
    (folder / "hub-token").write_text("old\n")
    assert cli.main(machine_args(folder, "join", fake_hub, "abc", "--name", "beta")) != 0
    assert FakeHub.seen == [] and (folder / "hub-token").read_text() == "old\n"
    assert "hub-token" in capsys.readouterr().err
    assert not (folder / "engine.toml").exists()


def test_cli_join_refused_by_hub_changes_nothing(folder, fake_hub, capsys):
    FakeHub.status = 403
    assert cli.main(machine_args(folder, "join", fake_hub, "abc", "--name", "beta")) != 0
    assert not (folder / "hub-token").exists() and not (folder / "engine.toml").exists()
    assert "bad code" in capsys.readouterr().err


def test_cli_join_refuses_bad_url_before_asking(folder, fake_hub, capsys):
    assert cli.main(machine_args(folder, "join", "ftp://x", "abc", "--name", "beta")) != 0
    assert FakeHub.seen == []
