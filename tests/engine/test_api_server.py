"""The engine's HTTP API server: two listeners, the bearer token, the static page, the Host/Origin checks."""
from vataga import shipped
import json
import stat
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from vataga.engine import api, settings


@pytest.fixture
def loaded(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[api]\ntoken_file = "{tmp_path / "state" / "api.token"}"\n')
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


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
        settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def test_bearer_over_socket(server, loaded, test_route):
    token = api.token(loaded)
    assert ask(server.local_port, "/api/test")[0] == 401
    assert ask(server.local_port, "/api/test", {"Authorization": f"Bearer {token}"})[0] == 200
    assert ask(server.local_port, f"/api/test?auth={token}")[0] == 200


# ---- the public listener: sessions from Mini App initData, CORS for web.origin only

ORIGIN = "https://page.example"


@pytest.fixture
def public(tmp_path, monkeypatch):
    from vataga.engine import events
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "bot.token").write_text("123:TEST\n")
    (tmp_path / "engine.toml").write_text(
        f'[api]\ntoken_file = "{tmp_path / "state" / "api.token"}"\nsession_ttl = 60\nkeepalive = 1\nwatch_interval = 1\n'
        f'[telegram]\ntoken_file = "{tmp_path / "bot.token"}"\nowners = [42]\nmax_age = 1000\n[web]\norigin = "{ORIGIN}"\n')
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    found = api.Server(SimpleNamespace(machine_file=tmp_path / "machine.toml"), loaded, ports=(0, 0), log=events.Log(tmp_path / "events", 100))
    found.start()
    found.now = 1_800_000_000
    found.clock = lambda: found.now
    yield found
    found.stop()


def init(server, user=42, age=0, token="123:TEST"):
    from tests.engine.test_telegram_auth import sign
    return sign(token=token, user=user, auth_date=server.now - age)


def open_session(server, **kw):
    status, body, _ = ask(server.public_port, "/api/session", {"X-Telegram-Init-Data": init(server, **kw)}, method="POST", data=b"")
    return status, (json.loads(body) if status == 200 else None)


def get(server, path, session, headers=None):
    return ask(server.public_port, path, {"Authorization": f"Session {session}", **(headers or {})})


def test_public_without_credentials_is_401(public, test_route):
    assert ask(public.public_port, "/api/test")[0] == 401
    assert ask(public.public_port, "/api/session", method="POST", data=b"")[0] == 401


def test_public_refuses_a_bearer_token(public, test_route):
    token = api.token(public.loaded)
    assert ask(public.public_port, "/api/test", {"Authorization": f"Bearer {token}"})[0] == 403
    assert ask(public.public_port, f"/api/test?auth={token}")[0] == 403


def test_a_non_owner_gets_no_session(public, test_route):
    assert open_session(public, user=7)[0] == 403


def test_wrong_hash_and_old_init_data_get_no_session(public):
    assert open_session(public, token="123:OTHER")[0] == 403
    assert open_session(public, age=1001)[0] == 403
    assert ask(public.public_port, "/api/session", {"X-Telegram-Init-Data": "junk"}, method="POST", data=b"")[0] == 403


def test_an_owner_session_reads(public, test_route):
    status, found = open_session(public)
    assert status == 200 and found["expires"] == public.now + 60
    assert get(public, "/api/test", found["session"])[0] == 200
    assert ask(public.public_port, f"/api/test?auth={found['session']}")[0] == 200
    assert get(public, "/api/test", "made-up")[0] == 401


def test_an_expired_session_is_401(public, test_route):
    _, found = open_session(public)
    public.now += 61
    assert get(public, "/api/test", found["session"])[0] == 401
    assert open_session(public, age=0)[0] == 200


def test_a_restart_forgets_sessions(public, test_route):
    _, found = open_session(public)
    public.sessions = api.Sessions(public.clock)
    assert get(public, "/api/test", found["session"])[0] == 401


def test_public_without_a_bot_token_gets_no_session(public, tmp_path):
    (tmp_path / "bot.token").unlink()
    assert open_session(public)[0] == 403


CORS = ("Access-Control-Allow-Origin", "Access-Control-Allow-Methods", "Access-Control-Allow-Headers", "Access-Control-Max-Age", "Vary")


def test_preflight_headers_are_exactly_c2(public):
    status, body, headers = ask(public.public_port, "/api/tasks", {"Origin": ORIGIN, "Access-Control-Request-Method": "POST"}, method="OPTIONS")
    assert status == 204 and body == b""
    assert {key: headers.get(key) for key in CORS} == {
        "Access-Control-Allow-Origin": ORIGIN, "Vary": "Origin", "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE",
        "Access-Control-Allow-Headers": "Authorization, X-Telegram-Init-Data, Content-Type", "Access-Control-Max-Age": "600"}


def test_preflight_from_another_origin_is_403_without_cors(public):
    for origin in ({"Origin": "https://evil.example"}, {}):
        status, _, headers = ask(public.public_port, "/api/tasks", origin, method="OPTIONS")
        assert status == 403 and not any(key in headers for key in CORS[:4])


def test_every_response_carries_cors_for_the_origin_only(public, test_route):
    _, found = open_session(public)
    for path, headers in (("/health", {}), ("/api/test", {}), ("/api/test", {"Authorization": "Session nope"}),
                          ("/api/test", {"Authorization": f"Session {found['session']}"})):
        _, _, got = ask(public.public_port, path, {"Origin": ORIGIN, **headers})
        assert got["Access-Control-Allow-Origin"] == ORIGIN and got["Vary"] == "Origin"
        assert "Access-Control-Allow-Methods" not in got
        _, _, other = ask(public.public_port, path, {"Origin": "https://evil.example", **headers})
        assert not any(key in other for key in CORS[:4])


def test_cross_origin_flow(public):
    """A real server, real requests as the page makes them: preflight, session, a read, a write, an SSE reconnect."""
    port = public.public_port
    ROUTES = api.ROUTES
    ROUTES[("GET", "/api/read")] = lambda server, query, headers, body: (200, {"read": True})
    ROUTES[("POST", "/api/write")] = lambda server, query, headers, body: (200, {"wrote": json.loads(body)})
    try:
        page = {"Origin": ORIGIN}
        for method, path in (("POST", "/api/session"), ("GET", "/api/read"), ("POST", "/api/write")):
            status, _, headers = ask(port, path, {**page, "Access-Control-Request-Method": method}, method="OPTIONS")
            assert status == 204 and headers["Access-Control-Allow-Origin"] == ORIGIN
        status, body, headers = ask(port, "/api/session", {**page, "X-Telegram-Init-Data": init(public)}, method="POST", data=b"")
        session = json.loads(body)["session"]
        assert status == 200 and headers["Access-Control-Allow-Origin"] == ORIGIN
        status, body, headers = ask(port, "/api/read", {**page, "Authorization": f"Session {session}"})
        assert (status, json.loads(body), headers["Access-Control-Allow-Origin"]) == (200, {"read": True}, ORIGIN)
        status, body, headers = ask(port, "/api/write", {**page, "Authorization": f"Session {session}", "Content-Type": "application/json"},
                                    method="POST", data=b'{"a": 1}')
        assert (status, json.loads(body)) == (200, {"wrote": {"a": 1}}) and headers["Access-Control-Allow-Origin"] == ORIGIN
        # the session expires; the page posts its initData again and the stream reconnects with the new one and Last-Event-ID
        public.events.append("queue", {"queue": {"mode": "always"}})
        public.now += 61
        assert ask(port, "/api/read", {**page, "Authorization": f"Session {session}"})[0] == 401
        assert ask(port, f"/api/events?auth={session}", page)[0] == 401
        renewed = json.loads(ask(port, "/api/session", {**page, "X-Telegram-Init-Data": init(public)}, method="POST", data=b"")[1])["session"]
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/events?auth={renewed}", headers={**page, "Last-Event-ID": "0"})
        with urllib.request.urlopen(request, timeout=10) as stream:
            assert stream.headers["Access-Control-Allow-Origin"] == ORIGIN
            assert stream.headers["Content-Type"] == "text/event-stream"
            lines = [stream.readline() for _ in range(3)]
        assert lines[0] == b"id: 1\n" and lines[1] == b"event: queue\n"
        # another origin: the same calls work for the server but the browser would get no CORS headers
        status, _, headers = ask(port, "/api/read", {"Origin": "https://evil.example", "Authorization": f"Session {renewed}"})
        assert not any(key in headers for key in CORS[:4])
    finally:
        del ROUTES[("GET", "/api/read")], ROUTES[("POST", "/api/write")]


def test_settings_are_served_on_the_public_listener_with_a_session(public):
    _, found = open_session(public)
    status, body, _ = get(public, "/api/settings?section=queue", found["session"])
    answer = json.loads(body)
    assert status == 200 and answer["listener"] == "public" and answer["editable"] is True
    assert ask(public.public_port, "/api/settings")[0] == 401
