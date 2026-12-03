"""HTTP allocation server adapter."""

import json
import urllib.error
import urllib.request
from pathlib import Path

from ..ports import stand


def http_json(method, url, body=None, token=None, headers=None, timeout=30):
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {}),
               **(headers or {})}
    request = urllib.request.Request(url, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            status, text = answer.status, answer.read().decode()
    except urllib.error.HTTPError as error:
        status, text = error.code, error.read().decode()
    except (urllib.error.URLError, OSError) as error:
        raise stand.StandError("unreachable", f"{method} {url}: {error}") from error
    try:
        return status, (json.loads(text) if text.strip() else {})
    except ValueError:
        return status, {}


class AllocationServer:
    def __init__(self, options):
        self.options = options
        self.http = options.get("http", http_json)

    def call(self, method, path, body=None, headers=None):
        try:
            token = Path(self.options["token_file"]).read_text().strip() if self.options.get("token_file") else None
        except OSError as error:
            raise stand.StandError("refused", f"allocation token cannot be read: {error}") from error
        return self.http(method, self.options["url"].rstrip("/") + path, body, token, headers)

    def allocate(self, run, head, resources):
        policy, scope = self.options.get("policy"), self.options.get("scope")
        if not policy or not scope or not resources:
            raise stand.StandError("refused", "allocation_policy, allocation_scope and allocation_resources are required")
        stage = run["stage"]
        status, answer = self.call("POST", "/allocations", {
            "schemaVersion": 1, "purpose": f"check {run['ref']} {stage} {head[:9]}",
            "externalRef": {"namespace": "agent-harness", "key": f"{run['id']}:{stage}:{head}"},
            "policyId": policy, "requestedScope": scope, "initialResources": list(resources)},
            {"Idempotency-Key": run["idempotency_key"]})
        found = answer.get("allocation") if isinstance(answer, dict) else None
        if status not in (200, 201) or not isinstance(found, dict) or not found.get("id"):
            kind = "refused" if 400 <= status < 500 else "unknown"
            raise stand.StandError(kind, f"the server gave no allocation ({status}): {json.dumps(answer, ensure_ascii=False)[:300]}")
        lease_until = found.get("leaseUntil")
        return {"id": found["id"], "lease_until": lease_until if isinstance(lease_until, str) else None, "resources": answer.get("resources", []),
                "allocation": found}

    def extend(self, id):
        status, _ = self.call("POST", f"/allocations/{id}/heartbeat", {})
        if status >= 400:
            raise stand.StandError("refused" if status < 500 else "unknown", f"heartbeat refused ({status})")

    def lookup(self, id):
        """`(http status, the allocation's record or None)`: the read-back every answer of this adapter rests on."""
        status, answer = self.call("GET", f"/allocations/{id}")
        state = answer.get("allocation") if status == 200 and isinstance(answer, dict) else None
        return status, (state if isinstance(state, dict) and state.get("id") == id else None)

    def read(self, id):
        return self.lookup(id)[1]

    def status(self, id):
        try:
            code, state = self.lookup(id)
        except stand.StandError:
            return "unknown"
        if code in (404, 410):          # the server does not know it: nothing is left to release
            return "gone"
        if not state:
            return "unknown"
        if state.get("state") == "active":
            return "active"
        if state.get("state") in ("closed", "expired"):
            return "gone"
        return "unknown"

    def release(self, id):
        try:
            state = self.read(id)
            if state and state.get("state") == "active":
                status, _ = self.call("DELETE", f"/allocations/{id}")
                if not 200 <= status < 300:
                    return "unconfirmed"
                state = self.read(id)
        except stand.StandError:
            return "unconfirmed"
        if (state and state.get("state") == "closed" and state.get("pendingOperationIds") == []
                and state.get("cleanupBlockers") == []):
            return "released"
        if state and state.get("state") in ("closed", "expired", "cleanup_blocked") and state.get("cleanupBlockers"):
            return "blocked"
        return "unconfirmed"


@stand.register("allocation_server")
def build(options):
    return AllocationServer(options)
