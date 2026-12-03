"""The allocation server as the real API answers it (contract/src/allocations.ts, allocations.controller.ts): the strict
create body, the answer `{allocation: {id, ...}, resources}`, a heartbeat of `{}`, DELETE of the id and the read-back. A
fake of the wire: the adapter tests and the scenario tests of the step `qa` share it."""
import json
import re

from singlepane.ports import stand

POLICY = "11111111-1111-4111-8111-111111111111"
WORLD = "22222222-2222-4222-8222-222222222222"
SCOPE = {"resourceSelectors": [{"kind": "world", "ids": [WORLD]}], "actions": ["game.read", "game.operate"]}
RESOURCES = [{"requestKey": "world", "type": "world", "source": {"kind": "template", "version": 1, "selector": "grant-default"},
              "spec": {"name": "check-world"}}]
CREATE_KEYS = {"schemaVersion", "purpose", "externalRef", "policyId", "requestedScope", "initialResources"}
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
REQUEST_KEY = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
KINDS = {"world", "game", "server", "service", "workspace", "gateway", "farm", "template", "artifact"}
ACTIONS = {"game.read", "game.operate", "results.read", "events.read"}


def create_refusal(headers, body):
    """`(status, code)` the real `POST /allocations` gives, or None when it accepts: the `Idempotency-Key` check of
    allocations.service.create, then `createAllocationSchema` (contract/src/allocations.ts, strict) with the
    resource registry of contract/src/resource-requests.ts (`world`/`template` takes a `grant-default` or a
    `templateId` source and a copy spec: a required slug `name`), then the selector a pool cannot satisfy."""
    key = (headers or {}).get("Idempotency-Key")
    if not key or not key.strip() or len(key) > 200:
        return 400, "idempotency_key_required"
    bad = (400, "invalid_allocation")
    if not isinstance(body, dict) or not body.keys() <= CREATE_KEYS or not {"schemaVersion", "purpose", "policyId", "requestedScope"} <= body.keys():
        return bad
    if body["schemaVersion"] != 1 or not isinstance(body["purpose"], str) or not 1 <= len(body["purpose"]) <= 200:
        return bad
    ref = body.get("externalRef", {"namespace": "x", "key": "x"})
    if not isinstance(ref, dict) or not ref.keys() <= {"namespace", "key", "url"} or not all(
            isinstance(ref.get(k), str) and 1 <= len(ref[k]) <= 200 for k in ("namespace", "key")):
        return bad
    if not isinstance(body["policyId"], str) or not UUID.match(body["policyId"]):
        return bad
    scope = body["requestedScope"]
    if not isinstance(scope, dict) or set(scope) != {"resourceSelectors", "actions"} or not isinstance(scope["actions"], list) \
            or not set(scope["actions"]) <= ACTIONS or len(set(scope["actions"])) != len(scope["actions"]):
        return bad
    for selector in scope["resourceSelectors"]:
        if not isinstance(selector, dict) or not selector.keys() <= {"kind", "ids", "poolId"} or selector.get("kind") not in KINDS \
                or ("ids" not in selector and "poolId" not in selector):
            return bad
        if "ids" in selector and (not isinstance(selector["ids"], list) or not selector["ids"]
                                  or not all(isinstance(i, str) and UUID.match(i) for i in selector["ids"])):
            return bad
        if "poolId" in selector and not (isinstance(selector["poolId"], str) and UUID.match(selector["poolId"])):
            return bad
    requests = body.get("initialResources", [])
    if not isinstance(requests, list) or len(requests) > 100:
        return bad
    for request in requests:
        if not isinstance(request, dict) or not request.keys() <= {"requestKey", "type", "source", "spec", "placement", "dependsOn", "references"} \
                or not isinstance(request.get("requestKey"), str) or not REQUEST_KEY.match(request["requestKey"]):
            return bad
        source, spec = request.get("source"), request.get("spec")
        if request.get("type") != "world" or not isinstance(source, dict) or source.get("kind") != "template" or source.get("version") != 1:
            return bad                                   # only world/template is registered here
        if source.keys() not in ({"kind", "version", "selector"}, {"kind", "version", "templateId"}) \
                or source.get("selector", "grant-default") != "grant-default" or not UUID.match(source.get("templateId", WORLD)):
            return bad
        if not isinstance(spec, dict) or not spec.keys() <= {"name", "worldName", "realm", "snapshotOf"} \
                or not isinstance(spec.get("name"), str) or not 1 <= len(spec["name"]) <= 64 or not SLUG.match(spec["name"]):
            return bad
    if len({r["requestKey"] for r in requests}) != len(requests):
        return bad
    if any("poolId" in s for s in scope["resourceSelectors"]):
        return 409, "capability_unavailable"
    return None


def accepted(body, count):
    """`resources`: one `ContainerMutationAccepted` per `initialResources`, in order (allocations.service.create)."""
    return [{"requestKey": r["requestKey"], "containerId": f"c-{r['requestKey']}", "operationId": f"op-{count}-{i}",
             "state": "waiting_executor"} for i, r in enumerate(body.get("initialResources") or [])]


class Server:
    """The real allocation API of acme (contract/src/allocations.ts, allocations.controller.ts): the strict create body
    (`schemaVersion`, `purpose`, `policyId`, `requestedScope`, `externalRef`), the answer `{allocation: {id, ...},
    resources}`, a heartbeat that takes `{}` and nothing else, DELETE of the id. `down` makes a DELETE fail."""

    def __init__(self):
        self.calls, self.headers, self.alive, self.count, self.delete_status = [], [], set(), 0, 200
        self.closed = set()                         # what a DELETE has closed: the read-back says `closed` for it
        self.keys, self.down = {}, False            # Idempotency-Key -> (digest, id), like the server's allocation rows

    def __call__(self, method, url, body=None, token=None, headers=None):
        self.calls.append((method, url.split("//", 1)[1].split("/", 1)[1], body, token))
        self.headers.append(dict(headers or {}))
        if self.down:
            raise stand.StandError("unreachable", f"{method} {url}: connection refused")
        path = url.rsplit("/allocations", 1)[1]
        if method == "POST" and path == "":
            refusal = create_refusal(headers, body)
            if refusal:
                return refusal[0], {"code": refusal[1]}
            key, digest = headers["Idempotency-Key"], json.dumps(body, sort_keys=True)
            if key in self.keys:                    # a repeat of the key: the earlier Allocation, open or not
                prior, known = self.keys[key]
                return (200, {"allocation": {"id": known, "state": "active"}, "resources": accepted(body, 0)}) if prior == digest \
                    else (409, {"code": "idempotency_conflict"})
            self.count += 1
            self.alive.add(f"a-{self.count}")
            self.keys[key] = (digest, f"a-{self.count}")
            return 201, {"allocation": {"id": f"a-{self.count}", "state": "active"}, "resources": accepted(body, self.count)}
        alloc = path.split("/")[1]
        if method == "GET":
            if alloc in self.alive or alloc in self.closed:
                return 200, {"allocation": {"id": alloc, "state": "active" if alloc in self.alive else "closed",
                                            "pendingOperationIds": [], "cleanupBlockers": []}}
            return 404, {}
        if method == "POST":
            if body != {}:
                return 400, {"code": "invalid_allocation_heartbeat"}
            return (200, {}) if alloc in self.alive else (404, {})
        if self.delete_status >= 400:
            return self.delete_status, {}
        if alloc in self.alive:
            self.alive.discard(alloc)
            self.closed.add(alloc)
        return 200, {}

    def expire(self):
        """The server ran the lease out: it reads back `closed` with its cleanup done, as after a DELETE."""
        self.closed |= self.alive
        self.alive.clear()

    def verbs(self):
        return [(m, p) for m, p, *_ in self.calls]
