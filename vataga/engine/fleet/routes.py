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
from datetime import datetime, timedelta, timezone

from .. import api, settings
from . import store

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


def online(server, machine):
    if machine.hub:
        return True
    if machine.last_seen is None:
        return False
    window = server.loaded.value("hub.lease_ttl") + server.loaded.value("hub.poll_wait")
    return moment(server) - datetime.fromisoformat(machine.last_seen) <= timedelta(seconds=window)


def listed(server, machine, held, hub_name):
    loaded = server.loaded
    repositories = {}
    for repository in loaded.names("repositories"):
        allowed = loaded.value(f"repositories.{repository}.machines")
        allowed = [hub_name] if allowed is None else allowed
        wanted = loaded.value(f"repositories.{repository}.on")
        wanted = ([hub_name] if hub_name in allowed else []) if wanted is None else wanted
        repositories[repository] = {"may": machine.name in allowed, "on": machine.name in wanted}
    return {"name": machine.name, "hub": machine.hub, "online": online(server, machine), "last_seen": machine.last_seen,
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
    row = store.machines(state).get(name)
    if row is None or not row.hub or row.token_sha256 != digest:
        store.save_machine(state, store.Machine(name, digest, row.joined_at if row else store.now_text(), row.last_seen if row else None, hub=True))


HUB_ROUTES[("POST", "/api/hub/join")] = join
api.ROUTES.update({("GET", "/api/machines"): get_machines, ("POST", "/api/machines/join-code"): join_code,
                   ("DELETE", "/api/machines/{m}"): delete_machine})
api.NAMED_ROUTES.append((re.compile(r"/api/machines/([^/]+)"), "/api/machines/{m}"))
