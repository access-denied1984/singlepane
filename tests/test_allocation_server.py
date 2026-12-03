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
