"""Every reply an engine test receives from the HTTP API is checked against `vataga/engine/api.schema.json` (C5), however
it is asked for: a handler through `api.ROUTES` or by its name in the module, `api.health`, `api.open_session`, and
`api.public`, `api.dispatch` and `api.route` (with the listeners' own refusals). A route a test registers for itself, and
the event stream, have no schema and are not checked."""
import functools
import json

import jsonschema
import pytest

from vataga.engine import api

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
        @functools.wraps(handler)
        def wrapped(server, query, headers, body):
            status, answer = handler(server, query, headers, body)
            found.extend(problems(key, status, json.loads(json.dumps(answer))))
            return status, answer
        return wrapped

    installed = {}

    def own(key):
        """False when the test put a handler of its own in the route's place: that answer is the test's, not the API's."""
        return key not in installed or api.ROUTES.get(tuple(key.split(" ", 1))) is installed[key]

    for (method, path), handler in list(api.ROUTES.items()):
        key = f"{method} {path}"
        if key in covered:
            wrapper = installed[key] = checked(key, handler)
            monkeypatch.setitem(api.ROUTES, (method, path), wrapper)
            if getattr(api, handler.__name__, None) is handler:       # a route of another module is reached through the table only
                monkeypatch.setattr(api, handler.__name__, wrapper)

    def replying(function, key_of):
        """`function` returns (status, headers, body); `key_of` names the route its arguments ask for."""
        def wrapped(*args):
            status, out, content = function(*args)
            key = key_of(*args)
            if key in covered and own(key) and isinstance(content, bytes):
                found.extend(problems(key, status, json.loads(content)))
            return status, out, content
        return wrapped

    def asked(method, path):
        return f"{method} {next((template for pattern, template in api.NAMED_ROUTES if pattern.fullmatch(path)), path)}"

    for name, key_of in (("health", lambda server: "GET /health"),
                         ("open_session", lambda server, headers: "POST /api/session"),
                         ("public", lambda server, method, path, *rest: asked(method, path)),
                         ("dispatch", lambda server, method, path, *rest: asked(method, path)),
                         ("route", lambda listener, method, path, *rest: asked(method, path))):
        monkeypatch.setattr(api, name, replying(getattr(api, name), key_of))
    yield found
    assert not found, "\n".join(found)
