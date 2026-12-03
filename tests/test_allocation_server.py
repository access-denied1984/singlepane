"""Allocation server stand contract."""

import pytest

from singlepane.ports import stand


OPTIONS = {"url": "https://stand.invalid", "policy": "policy", "scope": {"actions": []}}
RUN = {"id": "run", "ref": "TASK-1", "stage": "before", "idempotency_key": "key-1"}


def test_create_reuses_key_and_preserves_optional_lease():
    calls = []

    def http(method, url, body=None, token=None, headers=None):
        calls.append((method, url, body, headers))
        return 201, {"allocation": {"id": "a-1", "leaseUntil": "tomorrow"}, "resources": ["world"]}

    adapter = stand.build("allocation_server", {**OPTIONS, "http": http})
    lease = adapter.allocate(RUN, "abc", ["world"])
    assert lease["id"] == "a-1"
    assert lease["lease_until"] == "tomorrow"
    assert lease["resources"] == ["world"]
    assert calls[0][3]["Idempotency-Key"] == "key-1"
    assert calls[0][2]["initialResources"] == ["world"]


def test_create_without_lease_until():
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (200, {"allocation": {"id": "a"}})})
    assert adapter.allocate(RUN, "head", ["x"])["lease_until"] is None


def test_create_rejects_non_string_lease_until():
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (200, {"allocation": {"id": "a", "leaseUntil": 123}})})
    assert adapter.allocate(RUN, "head", ["x"])["lease_until"] is None


def test_release_requires_confirmed_closed_readback():
    state = {"id": "a", "state": "active", "pendingOperationIds": [], "cleanupBlockers": []}
    calls = []

    def http(method, *args):
        calls.append(method)
        if method == "DELETE":
            state["state"] = "closing"
            return 202, {}
        return 200, {"allocation": dict(state)}

    adapter = stand.build("allocation_server", {**OPTIONS, "http": http})
    assert adapter.release("a") == "unconfirmed"
    state["state"] = "closed"
    assert adapter.release("a") == "released"
    assert calls == ["GET", "DELETE", "GET", "GET"]


@pytest.mark.parametrize("status", [401, 403, 404, 410, 500])
def test_release_never_confirms_absent_readback(status):
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (status, {})})
    assert adapter.release("a") == "unconfirmed"


def test_status_and_heartbeat():
    def http(method, url, *args):
        if method == "GET":
            return 200, {"allocation": {"id": "a", "state": "active"}}
        return 200, {}
    adapter = stand.build("allocation_server", {**OPTIONS, "http": http})
    assert adapter.status("a") == "active"
    assert adapter.extend("a") is None


def test_release_does_not_repeat_an_accepted_delete_and_is_idempotent_once_closed():
    state = {"id": "a", "state": "active", "pendingOperationIds": [], "cleanupBlockers": []}
    calls = []

    def http(method, *args):
        calls.append(method)
        if method == "DELETE":
            state.update(state="closing", pendingOperationIds=["remove-1"])
            return 202, {"allocation": dict(state)}
        return 200, {"allocation": dict(state)}

    adapter = stand.build("allocation_server", {**OPTIONS, "http": http})
    assert adapter.release("a") == "unconfirmed"
    state.update(state="closed", pendingOperationIds=[])
    assert adapter.release("a") == "released"
    assert adapter.release("a") == "released"
    assert calls == ["GET", "DELETE", "GET", "GET", "GET"]


@pytest.mark.parametrize("blocker", ["cleanup_blocked", "expired", "closed"])
def test_release_with_named_cleanup_blockers_is_blocked(blocker):
    state = {"id": "a", "state": blocker, "pendingOperationIds": [], "cleanupBlockers": ["x"]}
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (200, {"allocation": state})})
    assert adapter.release("a") == "blocked"


def test_release_of_an_expired_allocation_without_blockers_is_unconfirmed():
    state = {"id": "a", "state": "expired", "pendingOperationIds": [], "cleanupBlockers": []}
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (200, {"allocation": state})})
    assert adapter.release("a") == "unconfirmed"


@pytest.mark.parametrize("status", [404, 410])
def test_status_of_an_allocation_the_server_does_not_know_is_gone(status):
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (status, {})})
    assert adapter.status("a") == "gone"


@pytest.mark.parametrize("status", [401, 403, 500])
def test_status_without_an_authoritative_answer_is_unknown(status):
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (status, {})})
    assert adapter.status("a") == "unknown"


def test_status_of_a_transport_failure_is_unknown():
    def http(*args):
        raise stand.StandError("unreachable", "down")
    assert stand.build("allocation_server", {**OPTIONS, "http": http}).status("a") == "unknown"


def test_status_of_a_closing_allocation_is_unknown_not_gone():
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (200, {"allocation": {"id": "a", "state": "closing"}})})
    assert adapter.status("a") == "unknown"


@pytest.mark.parametrize("status,kind", [(400, "refused"), (409, "refused"), (500, "unknown"), (502, "unknown")])
def test_extend_failures_are_typed(status, kind):
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (status, {})})
    with pytest.raises(stand.StandError) as error:
        adapter.extend("a")
    assert error.value.kind == kind


@pytest.mark.parametrize("status,kind", [(409, "refused"), (400, "refused"), (500, "unknown")])
def test_allocate_failures_are_typed_and_quote_the_answer(status, kind):
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: (status, {"error": "no free stand"})})
    with pytest.raises(stand.StandError) as error:
        adapter.allocate(RUN, "head", ["x"])
    assert (error.value.kind, "no free stand" in str(error.value)) == (kind, True)


@pytest.mark.parametrize("options", [{"policy": None}, {"scope": None}])
def test_allocate_without_policy_or_scope_asks_nothing(options):
    calls = []
    adapter = stand.build("allocation_server", {**OPTIONS, **options, "http": lambda *a: calls.append(a)})
    with pytest.raises(stand.StandError) as error:
        adapter.allocate(RUN, "head", ["x"])
    assert (error.value.kind, calls) == ("refused", [])
    assert "allocation_" in str(error.value)


def test_allocate_without_resources_asks_nothing():
    adapter = stand.build("allocation_server", {**OPTIONS, "http": lambda *a: pytest.fail("asked")})
    with pytest.raises(stand.StandError):
        adapter.allocate(RUN, "head", [])


def test_the_token_file_is_sent_as_a_bearer_token(tmp_path):
    token = tmp_path / "token"
    token.write_text("s3cret\n")
    seen = []
    adapter = stand.build("allocation_server", {**OPTIONS, "token_file": str(token),
                                                "http": lambda m, u, b, t, h: seen.append(t) or (200, {})})
    adapter.extend("a")
    assert seen == ["s3cret"]


def test_an_unreadable_token_file_is_a_refusal(tmp_path):
    adapter = stand.build("allocation_server", {**OPTIONS, "token_file": str(tmp_path / "missing")})
    with pytest.raises(stand.StandError) as error:
        adapter.extend("a")
    assert error.value.kind == "refused"


class Local:
    """`http_json` against a real local server: what a refusal, an empty answer and a dead server look like."""

    def __init__(self):
        import http.server
        import threading
        seen = self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, code, body=b""):
                seen.append((self.command, self.path, self.headers.get("Authorization"), self.rfile.read(
                    int(self.headers.get("Content-Length") or 0))))
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                self.reply(201, b'{"id": "a-7"}') if self.path == "/allocations" else self.reply(404)

            def do_DELETE(self):
                self.reply(204)

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_a_call_carries_the_token_and_the_body_and_a_refusal_is_a_status():
    import json
    from singlepane.adapters import allocation_server
    local = Local()
    try:
        assert allocation_server.http_json("POST", f"{local.url}/allocations", {"sha": "x"}, "tok") == (201, {"id": "a-7"})
        assert local.seen[0][2] == "Bearer tok"
        assert json.loads(local.seen[0][3]) == {"sha": "x"}
        assert allocation_server.http_json("POST", f"{local.url}/allocations/a-7/heartbeat") == (404, {})
        assert allocation_server.http_json("DELETE", f"{local.url}/allocations/a-7") == (204, {})
    finally:
        local.close()


def test_a_server_that_is_not_there_is_an_unreachable_error():
    from singlepane.adapters import allocation_server
    local = Local()
    url = local.url
    local.close()
    with pytest.raises(stand.StandError) as error:
        allocation_server.http_json("POST", f"{url}/allocations", {}, timeout=2)
    assert error.value.kind == "unreachable"
