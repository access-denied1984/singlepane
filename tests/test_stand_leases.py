"""The lease store of port `stand`: a lease is kept on the run attempt that holds it, written before the request and
after the answer, found again after a restart by any caller, and released on every end."""
import copy
import json

import pytest

from singlepane.ports import stand, stand_leases

HEAD = "a" * 40
RUN = {"id": "run-1", "ref": "T-1", "stage": "before"}
KEY = "harness:run-1:before:" + HEAD + ":0"


class Crash(Exception):
    pass


class Adapter:
    """A stand that hands one lease out per idempotency key, like the real server; `calls` is what it was asked."""

    def __init__(self, status="active", release="released", seen=None):
        self.seen_holder = None
        self.calls, self.by_key, self.state, self.release_answer = [], {}, status, release
        self.seen = seen

    def allocate(self, run, head, resources):
        self.calls.append(("allocate", run["idempotency_key"]))
        if self.seen is not None:
            self.seen.append(copy.deepcopy(self.seen_holder["lease"]))
        found = self.by_key.setdefault(run["idempotency_key"], f"s-{len(self.by_key) + 1}")
        return {"id": found, "lease_until": "2026-12-04T00:00:00Z", "resources": ["r"], "allocation": {"id": found}}

    def extend(self, id):
        self.calls.append(("extend", id))

    def release(self, id):
        self.calls.append(("release", id))
        if isinstance(self.release_answer, Exception):
            raise self.release_answer
        return self.release_answer

    def status(self, id):
        self.calls.append(("status", id))
        if isinstance(self.state, Exception):
            raise self.state
        return self.state

    def allocations(self):
        return [call for call in self.calls if call[0] == "allocate"]


class Route:
    def __init__(self):
        self.opened, self.closed = [], []

    def open(self, lease, kind, evidence):
        self.opened.append((kind, copy.deepcopy(lease), evidence))

    def close(self, lease, evidence):
        self.closed.append((copy.deepcopy(lease), evidence))


class Disk:
    """`save` keeps a JSON snapshot of the holder: what a restart reads back."""

    def __init__(self, holder, fail_on=None):
        self.holder, self.snapshots, self.fail_on = holder, [], fail_on

    def __call__(self):
        if self.fail_on and len(self.snapshots) + 1 == self.fail_on:
            raise Crash("the process died")
        self.snapshots.append(json.dumps(self.holder))

    def restart(self):
        return json.loads(self.snapshots[-1])


def leases(adapter, holder, route=None, **kw):
    disk = kw.pop("disk", None) or Disk(holder)
    return stand_leases.Leases(adapter, disk, route or Route(), **kw), disk


def test_the_key_and_requested_are_written_before_the_request_and_the_answer_after_it():
    holder, seen = {}, []
    adapter = Adapter(seen=seen)
    adapter.seen_holder = holder
    store, disk = leases(adapter, holder)
    offer = store.acquire(holder, RUN, HEAD, ["x"], KEY)
    assert seen == [{"idempotency_key": KEY, "state": "requested", "head": HEAD}]
    assert holder["lease"] == {"idempotency_key": KEY, "state": "allocated", "head": HEAD, "lease_id": "s-1",
                               "lease_until": "2026-12-04T00:00:00Z",
                               "offer": {"allocation": {"id": "s-1"}, "resources": ["r"]}}
    assert offer["id"] == "s-1"
    assert json.loads(disk.snapshots[0])["lease"]["state"] == "requested"


def test_a_crash_between_the_request_and_recording_its_answer_yields_one_allocation_after_a_restart():
    holder = {}
    adapter = Adapter()
    store, disk = leases(adapter, holder, disk=Disk(holder, fail_on=2))     # the second write is the answer
    with pytest.raises(Crash):
        store.acquire(holder, RUN, HEAD, ["x"], KEY)
    restarted = disk.restart()
    assert restarted["lease"]["state"] == "requested"
    again, _ = leases(adapter, restarted)
    action, offer = again.recover(restarted, RUN, HEAD, ["x"])
    assert (action, offer["id"]) == ("reuse", "s-1")
    assert adapter.allocations() == [("allocate", KEY), ("allocate", KEY)]       # the same key twice ...
    assert len(adapter.by_key) == 1                                              # ... one lease on the stand
    assert restarted["lease"]["state"] == "allocated"


def test_an_unknown_outcome_is_repeated_under_the_same_key_and_stays_requested_when_it_does_not_clear():
    class Flaky(Adapter):
        def allocate(self, run, head, resources):
            super().allocate(run, head, resources)
            raise stand.StandError("unknown", "502")
    adapter, holder = Flaky(), {}
    store, _ = leases(adapter, holder)
    with pytest.raises(stand.StandError) as error:
        store.acquire(holder, RUN, HEAD, ["x"], KEY)
    assert error.value.kind == "unknown"
    assert adapter.allocations() == [("allocate", KEY)] * stand_leases.ALLOCATE_TRIES
    assert holder["lease"]["state"] == "requested"


def test_a_refusal_is_final_and_leaves_no_lease():
    class Refusing(Adapter):
        def allocate(self, run, head, resources):
            raise stand.StandError("refused", "no free stand")
    holder = {}
    store, _ = leases(Refusing(), holder)
    with pytest.raises(stand.StandError):
        store.acquire(holder, RUN, HEAD, ["x"], KEY)
    assert "lease" not in holder


def test_a_stand_that_hands_nothing_out_leaves_no_lease():
    holder = {}
    adapter = stand.build("none", {})
    store, _ = leases(adapter, holder)
    assert store.acquire(holder, RUN, HEAD, [], KEY) is None
    assert "lease" not in holder


@pytest.mark.parametrize("state", ["active"])
def test_an_active_lease_is_reused_after_a_restart(state):
    holder, adapter = {}, Adapter(status=state)
    store, _ = leases(adapter, holder)
    store.acquire(holder, RUN, HEAD, ["x"], KEY)
    adapter.calls.clear()
    action, offer = store.recover(holder, RUN, HEAD, ["x"])
    assert (action, offer["id"], offer["resources"]) == ("reuse", "s-1", ["r"])
    assert adapter.calls == [("status", "s-1")]


def test_a_gone_lease_is_released_and_replaced_by_a_new_key():
    holder, adapter = {}, Adapter(status="gone")
    store, _ = leases(adapter, holder)
    store.acquire(holder, RUN, HEAD, ["x"], KEY)
    action, offer = store.recover(holder, RUN, HEAD, ["x"])
    assert (action, offer) == ("new", None)
    assert holder["lease"]["state"] == "released"
    assert ("release", "s-1") in adapter.calls


def test_a_gone_lease_whose_release_is_not_confirmed_is_not_replaced():
    holder, adapter, route = {}, Adapter(status="gone", release="unconfirmed"), Route()
    store, _ = leases(adapter, holder, route)
    store.acquire(holder, RUN, HEAD, ["x"], KEY)
    with pytest.raises(stand_leases.ReleaseOpen) as error:
        store.recover(holder, RUN, HEAD, ["x"])
    assert error.value.outcome == "unconfirmed"
    assert holder["lease"]["state"] == "unconfirmed"


@pytest.mark.parametrize("status", ["unknown", stand.StandError("unreachable", "reset")])
def test_an_unknown_status_is_routed_and_the_lease_is_neither_reused_nor_replaced(status):
    holder, adapter, route = {}, Adapter(status=status), Route()
    store, _ = leases(adapter, holder, route)
    store.acquire(holder, RUN, HEAD, ["x"], KEY)
    adapter.calls.clear()
    with pytest.raises(stand_leases.LeaseUnknown):
        store.recover(holder, RUN, HEAD, ["x"])
    (kind, lease, evidence), = route.opened
    assert kind == "status"
    assert (lease["lease_id"], lease["idempotency_key"]) == ("s-1", KEY)
    assert "s-1" in evidence and KEY in evidence and HEAD[:9] in evidence
    assert holder["lease"]["state"] == "allocated"
    assert adapter.allocations() == []


def test_a_second_caller_recovers_a_stored_lease_it_did_not_make():
    holder, adapter = {}, Adapter()
    first, _ = leases(adapter, holder)
    first.acquire(holder, RUN, HEAD, ["x"], KEY)
    stored = json.loads(json.dumps(holder))
    fake_role = Adapter()                    # another caller of the port, another process
    second, _ = leases(fake_role, stored)
    action, offer = second.recover(stored, RUN, HEAD, ["x"])
    assert (action, offer["id"]) == ("reuse", "s-1")
    assert fake_role.calls == [("status", "s-1")]


def test_a_holder_without_a_lease_has_nothing_to_recover():
    store, _ = leases(Adapter(), {})
    assert store.recover({}, RUN, HEAD, ["x"]) == ("new", None)


def test_a_confirmed_release_is_recorded_and_not_repeated():
    holder, adapter = {}, Adapter()
    store, _ = leases(adapter, holder)
    store.acquire(holder, RUN, HEAD, ["x"], KEY)
    assert store.release(holder) == "released"
    assert holder["lease"]["state"] == "released"
    adapter.calls.clear()
    assert store.release(holder) == "released"
    assert adapter.calls == []


@pytest.mark.parametrize("answer", ["unconfirmed", "blocked", stand.StandError("unreachable", "reset")])
def test_an_unconfirmed_release_stays_recorded_is_never_done_and_is_routed_once(answer):
    holder, adapter, route = {}, Adapter(release=answer), Route()
    store, _ = leases(adapter, holder, route)
    store.acquire(holder, RUN, HEAD, ["x"], KEY)
    assert store.release(holder) == ("blocked" if answer == "blocked" else "unconfirmed")
    assert store.release(holder) == ("blocked" if answer == "blocked" else "unconfirmed")
    assert holder["lease"]["state"] == "unconfirmed"
    assert [kind for kind, *_ in route.opened] == ["release"]            # the owner is asked once
    assert route.opened[0][1]["lease_id"] == "s-1"
    adapter.release_answer = "released"
    assert store.release(holder) == "released"
    assert holder["lease"]["state"] == "released"
    assert len(route.closed) == 1                                        # the item closes when the stand confirms


def test_a_lease_still_requested_is_found_by_its_key_and_released():
    holder, adapter = {}, Adapter()
    store, disk = leases(adapter, holder, disk=Disk(holder, fail_on=2))
    with pytest.raises(Crash):
        store.acquire(holder, RUN, HEAD, ["x"], KEY)
    restarted = disk.restart()
    again, _ = leases(adapter, restarted)
    assert again.release(restarted, RUN, ["x"]) == "released"
    assert ("release", "s-1") in adapter.calls
    assert len(adapter.by_key) == 1


class Down(Adapter):
    """A stand whose allocate (and so a repeated request) does not answer while `up` is False."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.up = False

    def allocate(self, run, head, resources):
        if not self.up:
            self.calls.append(("allocate", run["idempotency_key"]))
            raise stand.StandError("unreachable", "reset")
        return super().allocate(run, head, resources)


def lost_answer(adapter):
    """The stand made the lease and the process died before the answer was recorded."""
    holder = {}
    store, disk = leases(adapter, holder, disk=Disk(holder, fail_on=2))
    adapter.up = True
    with pytest.raises(Crash):
        store.acquire(holder, RUN, HEAD, ["x"], KEY)
    adapter.up = False
    return disk.restart()


def test_a_release_that_cannot_find_the_lease_stays_repeatable_and_finds_it_when_the_stand_answers():
    adapter = Down()
    restarted = lost_answer(adapter)
    route = Route()
    store, _ = leases(adapter, restarted, route)
    assert store.release(restarted, RUN, ["x"]) == "unconfirmed"
    assert "lease_id" not in restarted["lease"] and restarted["lease"]["state"] == "unconfirmed"
    assert store.release(restarted, RUN, ["x"]) == "unconfirmed"          # no KeyError on the second try
    assert [kind for kind, *_ in route.opened] == ["release"]
    adapter.up = True
    assert store.release(restarted, RUN, ["x"]) == "released"
    assert ("release", "s-1") in adapter.calls
    assert len(adapter.by_key) == 1 and len(route.closed) == 1


def test_a_recover_after_a_release_that_could_not_find_the_lease_repeats_the_request_under_its_key():
    adapter = Down()
    restarted = lost_answer(adapter)
    store, _ = leases(adapter, restarted)
    store.release(restarted, RUN, ["x"])
    with pytest.raises(stand.StandError):
        store.recover(restarted, RUN, HEAD, ["x"])                         # still down: not a KeyError
    adapter.up = True
    assert store.recover(restarted, RUN, HEAD, ["x"]) == ("new", None)
    assert restarted["lease"]["state"] == "released"
    assert len(adapter.by_key) == 1


def test_the_owner_is_told_again_when_the_item_was_not_written_the_first_time():
    holder, adapter = {}, Adapter(release="unconfirmed")

    class Failing(Route):
        failed = False

        def open(self, lease, kind, evidence):
            if not self.failed:
                self.failed = True
                raise Crash("the process died before the item was written")
            super().open(lease, kind, evidence)
    route = Failing()
    store, disk = leases(adapter, holder, route)
    store.acquire(holder, RUN, HEAD, ["x"], KEY)
    with pytest.raises(Crash):
        store.release(holder)
    restarted = disk.restart()
    assert not restarted["lease"].get("routed")
    again, _ = leases(adapter, restarted, route)
    assert again.release(restarted) == "unconfirmed"
    assert [kind for kind, *_ in route.opened] == ["release"]
    assert restarted["lease"]["routed"]


def test_a_restart_between_saving_the_found_id_and_the_release_still_releases_the_lease():
    adapter = Down()
    restarted = lost_answer(adapter)
    store, _ = leases(adapter, restarted)
    store.release(restarted, RUN, ["x"])
    adapter.up = True
    disk = Disk(restarted)
    before_release = []
    original = adapter.release

    def release(id):
        before_release.append(json.loads(disk.snapshots[-1]))      # what a restart reads just before the release
        raise Crash("the process died before the release")
    adapter.release = release
    store, _ = leases(adapter, restarted, disk=disk)
    with pytest.raises(Crash):
        store.recover(restarted, RUN, HEAD, ["x"])
    stored = before_release[0]
    assert stored["lease"]["lease_id"] == "s-1" and stored["lease"]["state"] == "unconfirmed"
    adapter.release = original
    again, _ = leases(adapter, stored)
    assert again.recover(stored, RUN, HEAD, ["x"]) == ("new", None)
    assert ("release", "s-1") in adapter.calls and stored["lease"]["state"] == "released"


def test_a_requested_lease_is_marked_for_release_before_its_id_is_found():
    adapter = Down()
    restarted = lost_answer(adapter)
    adapter.up = True
    disk = Disk(restarted)
    store, _ = leases(adapter, restarted, disk=disk)
    adapter.release = lambda id: (_ for _ in ()).throw(Crash("died"))
    with pytest.raises(Crash):
        store.release(restarted, RUN, ["x"])
    assert json.loads(disk.snapshots[-1])["lease"]["state"] == "unconfirmed"
