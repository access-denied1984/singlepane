"""The engine's HTTP API server: two listeners, the bearer token, the static page, the Host/Origin checks."""
import json
import stat
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from singlepane.engine import api, settings


@pytest.fixture
def loaded(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[api]\ntoken_file = "{tmp_path / "state" / "api.token"}"\n')
    return settings.load(None, machine_file=tmp_path / "machine.toml")


@pytest.fixture
def server(loaded):
    found = api.Server(SimpleNamespace(), loaded, ports=(0, 0))
    found.start()
    yield found
    found.stop()


@pytest.fixture
def test_route(monkeypatch):
    monkeypatch.setitem(api.ROUTES, ("GET", "/api/test"), lambda server, query, headers, body: (200, {"seen": True}))


def ask(port, path, headers=None, method="GET", data=None):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {}, method=method, data=data)
    try:
        with urllib.request.urlopen(request) as answer:
            return answer.status, answer.read(), dict(answer.headers)
    except urllib.error.HTTPError as error:
        return error.code, error.read(), dict(error.headers)


def call(server, listener, path="/api/test", headers=None, query=None, method="GET"):
    port = server.local_port if listener == "local" else server.public_port
    return api.route(listener, method, path, query or {}, {"host": f"127.0.0.1:{port}", **(headers or {})}, b"")


def test_local_requires_bearer(server, loaded, test_route):
    token = api.token(loaded)
    assert call(server, "local")[0] == 401
    assert call(server, "local", headers={"authorization": "Bearer wrong"})[0] == 401
    status, _, body = call(server, "local", headers={"authorization": f"Bearer {token}"})
    assert status == 200 and json.loads(body) == {"seen": True}
    assert call(server, "local", query={"auth": token})[0] == 200


def test_public_refuses_bearer(server, loaded, test_route):
    assert call(server, "public", headers={"authorization": f"Bearer {api.token(loaded)}"})[0] == 403


def test_static_index_served_without_auth(server):
    status, body, headers = ask(server.local_port, "/")
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    assert ask(server.local_port, "/../engine/api.py")[0] == 404


def test_token_file_is_0600(loaded):
    first = api.token(loaded)
    file = settings.Path(loaded.value("api.token_file")).expanduser()
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert api.token(loaded) == first and first


def test_server_on_free_ports(server):
    assert server.local_port != server.public_port
    for port in (server.local_port, server.public_port):
        status, body, _ = ask(port, "/health")
        assert status == 200 and json.loads(body)["ok"] is True


def test_unknown_path_404(server, loaded):
    status, _, _ = call(server, "local", "/api/nothing", headers={"authorization": f"Bearer {api.token(loaded)}"})
    assert status == 404


def test_foreign_host_421(server):
    assert ask(server.local_port, "/health", {"Host": "evil.example"})[0] == 421
    assert ask(server.local_port, "/health", {"Host": f"localhost:{server.local_port}"})[0] == 200


def test_foreign_origin_403(server):
    assert ask(server.local_port, "/health", {"Origin": "https://evil.example"})[0] == 403
    assert ask(server.local_port, "/health", {"Origin": f"http://127.0.0.1:{server.local_port}"})[0] == 200


def test_ports_come_from_the_settings(loaded):
    assert (loaded.value("api.port"), loaded.value("api.public_port")) == (8765, 8766)


def test_the_two_ports_must_differ(tmp_path):
    (tmp_path / "engine.toml").write_text("[api]\nport = 9000\npublic_port = 9000\n")
    with pytest.raises(settings.SettingsError, match="api.public_port"):
        settings.load(None, machine_file=tmp_path / "machine.toml")


def test_bearer_over_socket(server, loaded, test_route):
    token = api.token(loaded)
    assert ask(server.local_port, "/api/test")[0] == 401
    assert ask(server.local_port, "/api/test", {"Authorization": f"Bearer {token}"})[0] == 200
    assert ask(server.local_port, f"/api/test?auth={token}")[0] == 200
