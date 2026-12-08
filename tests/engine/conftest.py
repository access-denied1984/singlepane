"""Every reply an engine test receives from the HTTP API is checked against `singlepane/engine/api.schema.json` (C5): the
handlers of `api.ROUTES` (tests call them directly) and `api.route` (the server's requests, `/health`, `/api/session` and
the listener's own refusals). A route a test registers for itself, and the event stream, have no schema and are not checked."""
import functools
import json

import jsonschema
import pytest

from singlepane.engine import api

SCHEMA_FILE = api.WEB.parent / "engine" / "api.schema.json"


@functools.cache
def schema():
    return json.loads(SCHEMA_FILE.read_text())


@functools.cache
def validator(section, name, status=None):
    found = schema()[section][name]
    if status is not None:
        found = found[status]
    return jsonschema.Draft202012Validator({**found, "$defs": schema()["$defs"]})


def problems(key, status, body):
    """What is wrong with the answer `status` with `body` (as it goes over the wire) of the route `key`; [] when nothing is."""
    if str(status) not in schema()["routes"].get(key, {}):
        return [f"{key} {status}: no schema"]
    return [f"{key} {status} at {error.json_path}: {error.message[:300]}"
            for error in validator("routes", key, str(status)).iter_errors(body)]


@pytest.fixture(autouse=True)
def api_contract(monkeypatch):
    """Yields the violations found so far; the test fails at its end when any is left. They are collected, not raised: a raise
    in the server's thread would only turn into a 500."""
    found = []
    covered = {f"{method} {path}" for method, path in api.ROUTES if path != "/api/events"} | {"GET /health", "POST /api/session"}

    def checked(key, handler):
        def wrapped(server, query, headers, body):
            status, answer = handler(server, query, headers, body)
            found.extend(problems(key, status, json.loads(json.dumps(answer))))
            return status, answer
        return wrapped

    for (method, path), handler in list(api.ROUTES.items()):
        if f"{method} {path}" in covered:
            monkeypatch.setitem(api.ROUTES, (method, path), checked(f"{method} {path}", handler))
    real = api.route

    def route(listener, method, path, query, headers, body):
        status, out, content = real(listener, method, path, query, headers, body)
        key = f"{method} {'/api/roles/{name}/instruction' if api.NAMED.fullmatch(path) else path}"
        if key in covered:
            found.extend(problems(key, status, json.loads(content)))
        return status, out, content

    monkeypatch.setattr(api, "route", route)
    yield found
    assert not found, "\n".join(found)
