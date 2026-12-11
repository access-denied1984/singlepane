"""The hub's routes: the runner listener's table (`HUB_ROUTES`, C5 join) and the owner's machine routes (C10).

A handler is `handler(server, query, headers, body) -> (status, json-able)`, as in `api.ROUTES`. On the runner listener
`api.route` has already checked `Authorization: Machine <token>` (join needs none) and put the machine's name in
`headers[":machine"]`. Importing this module registers the owner's routes in `api.ROUTES` and `api.NAMED_ROUTES`.
"""
import hashlib
import json
import os
import re
import secrets
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from .. import api, settings
from . import channel, clock, store

HUB_ROUTES = {}                 # (method, path) -> handler: all the runner listener serves
JOINING = threading.Lock()      # the check of a name and its row are one step
NAME = re.compile(settings.NAME_PATTERN)


def moment(server):
    return datetime.fromtimestamp(server.clock(), timezone.utc)


def asked(body):
    """The JSON object of a request body; None when it is not one."""
    try:
        found = json.loads(body or b"{}")
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def hub_url(server, headers):
    return server.loaded.value("hub.listen_url") or f"http://{headers.get('host') or f'127.0.0.1:{server.hub_port}'}"


def join(server, query, headers, body):
    """`POST /api/hub/join {code, machine}`: a machine trades a one-time code for its token. Only the token's hash is kept."""
    given = asked(body)
    name, code = (given or {}).get("machine"), (given or {}).get("code")
    if not isinstance(name, str) or not isinstance(code, str) or not code or not NAME.fullmatch(name):
        return 400, {"error": "expected {code, machine} with a machine name of lower-case letters, digits and hyphens"}
    if not store.use_code(server.state, code, moment(server)):
        return 403, {"error": "refused"}
    with JOINING:
        if name in store.machines(server.state):
            return 409, {"error": f"the name {name} is taken"}
        token = secrets_token()
        store.save_machine(server.state, store.Machine(name, hashed(token), store.now_text(), None))
    found = store.term(server.state)
    return 200, {"token": token, "hub_url": hub_url(server, headers), "term": None if found is None else list(found)}


def secrets_token():
    return secrets.token_urlsafe(32)


def hashed(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def poll(server, query, headers, body):
    """`POST /api/hub/poll` (C5): record the runner's snapshot and results, answer with its commands; held while there are none."""
    given = asked(body)
    machine = store.machines(server.state).get(headers[":machine"])
    if given is None or machine is None or given.get("machine", machine.name) != machine.name:
        return 400, {"error": "expected a poll body of the machine that sends it"}
    held = term_of(server.state)
    sent = given.get("term")
    if sent is not None and not (isinstance(sent, list) and len(sent) == 2 and type(sent[0]) is int and isinstance(sent[1], str)):
        return 400, {"error": "term is [number, name]"}
    if any(given.get(key) is not None and type(given[key]) is not int for key in ("slots_free", "slots_total")):
        return 400, {"error": "slots_free and slots_total are integers"}
    if sent is not None and held is not None and tuple(sent) > held[0]:
        return 409, {"term": list(held[0]), "hub_url": held[1]}
    now = moment(server)
    channel.record(server.state, server.loaded, machine, given.get("results"))
    row = channel.heartbeat(server.state, machine, given, now)
    until = clock.elapsed() + server.loaded.value("hub.poll_wait") if given.get("wait") is True else None
    return 200, channel.answer(server.state, server.loaded, row, given, now, until)


def term_of(state):
    row = channel.term_row(state)
    return None if row is None else ((row["number"], row["name"]), row.get("hub_url", ""))


def result(server, query, headers, body):
    """`POST /api/hub/result {id, outcome, detail}`: a command's result, recorded once."""
    given = asked(body)
    if given is None or not isinstance(given.get("id"), str) or not isinstance(given.get("outcome"), str):
        return 400, {"error": "expected {id, outcome, detail}"}
    name = headers[":machine"]
    if given["id"] not in {command.id for command in store.pending(server.state, name)} and store.result_of(server.state, given["id"]) is None:
        return 404, {"error": "no such command for this machine"}
    detail = given.get("detail") if isinstance(given.get("detail"), dict) else {}
    store.record_result(server.state, store.Result(given["id"], given["outcome"], detail, store.now_text()),
                        server.loaded.value("hub.result_keep"))
    return 200, {"ok": True}


def listed(server, machine, held, hub_name):
    loaded = server.loaded
    repositories = {}
    for repository in loaded.names("repositories"):
        allowed = loaded.value(f"repositories.{repository}.machines")
        allowed = [hub_name] if allowed is None else allowed
        wanted = loaded.value(f"repositories.{repository}.on")
        wanted = ([hub_name] if hub_name in allowed else []) if wanted is None else wanted
        repositories[repository] = {"may": machine.name in allowed, "on": machine.name in wanted}
    return {"name": machine.name, "hub": machine.hub, "online": channel.online(machine, server.loaded), "last_seen": machine.last_seen,
            "version": machine.version, "commit": machine.commit, "api_url": machine.api_url,
            "slots": {"free": machine.slots_free, "total": machine.slots_total},
            "leases": sorted(reference for reference, lease in held.items() if lease.machine == machine.name),
            "repositories": repositories, "providers": machine.capabilities.get("providers", {}),
            "local": machine.capabilities.get("local", {})}


def get_machines(server, query, headers, body):
    """`GET /api/machines`: the hub's own row and every joined machine."""
    held, hub_name = store.leases(server.state), settings.machine_name(server.loaded)
    return 200, [listed(server, machine, held, hub_name) for machine in sorted(store.machines(server.state).values(), key=lambda one: (not one.hub, one.name))]


def join_code(server, query, headers, body):
    """`POST /api/machines/join-code`: a one-time code and the command that uses it. Local listener only."""
    if headers.get(":listener") != api.LOCAL:
        return 404, {"error": "not found"}
    if server.hub_port is None:
        return 409, {"error": "this machine is not a hub: hub.port is 0"}
    ttl, now = server.loaded.value("hub.join_code_ttl"), moment(server)
    code = store.make_code(server.state, ttl, now)
    url = server.loaded.value("hub.listen_url") or f"http://127.0.0.1:{server.hub_port}"
    return 200, {"code": code, "expires": (now + timedelta(seconds=ttl)).isoformat(), "command": f"vataga machine join {url} {code}"}


def delete_machine(server, query, headers, body):
    """`DELETE /api/machines/{m}`: revoke a machine; its token stops working at once. The hub's own row stays."""
    name = headers[":name"]
    found = store.machines(server.state).get(name)
    if found is None:
        return 404, {"error": f"no machine {name}"}
    if found.hub:
        return 409, {"error": f"{name} is this hub's own row"}
    store.remove_machine(server.state, name)
    return 200, {"ok": True}


def ensure_self(loaded, state):
    """The hub's own row (`hub=True`) with a token in `hub.token_file` (0600), created when missing. Only the hash is stored;
    the token is for this machine when it later becomes a runner."""
    file = settings.path_of(loaded, "hub.token_file", loaded.files[settings.MACHINE])
    file.parent.mkdir(parents=True, exist_ok=True)
    token = file.read_text().strip() if file.is_file() else ""
    if not token:
        token = secrets_token()
        descriptor = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(token + "\n")
        os.chmod(file, 0o600)
    name, digest = settings.machine_name(loaded), hashed(token)
    from ..daemon import Checkout
    row = store.machines(state).get(name)
    commit, version = Checkout().head() or "", api.version()
    if row is None or not row.hub or (row.token_sha256, row.commit, row.version) != (digest, commit, version):
        store.save_machine(state, replace(row, token_sha256=digest, commit=commit, version=version, hub=True) if row else
                           store.Machine(name, digest, store.now_text(), None, hub=True, commit=commit, version=version))


HUB_ROUTES.update({("POST", "/api/hub/join"): join, ("POST", "/api/hub/poll"): poll, ("POST", "/api/hub/result"): result})
api.ROUTES.update({("GET", "/api/machines"): get_machines, ("POST", "/api/machines/join-code"): join_code,
                   ("DELETE", "/api/machines/{m}"): delete_machine})
api.NAMED_ROUTES.append((re.compile(r"/api/machines/([^/]+)"), "/api/machines/{m}"))
