"""The lease store of port `stand`: what every caller of a stand needs, so none carries its own copy.

A lease is kept on the run attempt that holds it (`holder["lease"]`, a dict the caller keeps in the run's state):

    {idempotency_key, state: requested | allocated | released | unconfirmed, lease_id?, lease_until?, head}

plus `offer` (what the stand handed out, for the caller's brief), `release` (the stand's last answer to a release that
was not confirmed) and `routed` (the owner was told about the lease). The key and `requested` are saved before the
request goes out and the answer after it, so a restart in between repeats the request under the same key and the stand
hands back the lease it made. `release` is `released` only on the stand's read-back; anything else stays recorded as
`unconfirmed`, is never counted as done, and is routed once to the project's `stand.on_unknown`.

`route` has `open(lease, kind, evidence)` and `close(lease, evidence)` (core/stand_route.py): `kind` is `status` for
a lease whose status the stand cannot tell and `release` for a release it does not confirm.
"""
from . import stand
from .stand import StandError

ALLOCATE_TRIES = 3      # one allocate and its repeats under the same key while its outcome stays unknown

REQUESTED, ALLOCATED, RELEASED, UNCONFIRMED = "requested", "allocated", "released", "unconfirmed"


class LeaseUnknown(StandError):
    """The stand cannot say whether the stored lease is alive: it is routed to the owner and neither reused nor replaced."""

    def __init__(self, message):
        super().__init__("unknown", message)


class ReleaseOpen(StandError):
    """The stand did not confirm a release (`outcome`: `unconfirmed` or `blocked`): the lease stays recorded."""

    def __init__(self, outcome, message):
        super().__init__("unknown", message)
        self.outcome = outcome


def evidence(lease):
    shown = lease.get("lease_id") or "not answered"
    return (f"lease {shown}, key {lease['idempotency_key']}, head {lease['head'][:9]}, state {lease['state']}"
            f"{', release ' + lease['release'] if lease.get('release') else ''}"
            f"{', lease until ' + lease['lease_until'] if lease.get('lease_until') else ''}")


class Leases:
    def __init__(self, adapter, save, route, tries=ALLOCATE_TRIES):
        self.adapter, self.save, self.route, self.tries = adapter, save, route, tries

    def acquire(self, holder, run, head, resources, key):
        """The offer the stand gives for `key`, or None when it hands nothing out. The lease is `requested` on disk
        before the request; a refusal is final (no lease is left), an outcome that stays unknown leaves it `requested`
        for `recover`. Raises `StandError`."""
        holder["lease"] = {"idempotency_key": key, "state": REQUESTED, "head": head}
        self.save()
        return self.request(holder, run, head, resources)

    def request(self, holder, run, head, resources):
        lease = holder["lease"]
        run = {**run, "idempotency_key": lease["idempotency_key"]}
        offer = None
        for left in range(self.tries - 1, -1, -1):
            try:
                offer = self.adapter.allocate(run, head, resources)
                break
            except StandError as error:
                if error.kind == "refused":
                    holder.pop("lease")
                    self.save()
                    raise
                if not left:
                    raise
        if offer is None:
            holder.pop("lease")
            self.save()
            return None
        lease.update(state=lease["state"] if lease["state"] == UNCONFIRMED else ALLOCATED,    # a release in progress stays one
                     lease_id=offer["id"], lease_until=offer.get("lease_until"),
                     offer={"allocation": offer.get("allocation") or {"id": offer["id"]},
                            "resources": offer.get("resources", [])})
        self.save()
        return offer

    def recover(self, holder, run, head, resources):
        """What a stored lease means after a restart: `("reuse", offer)` for a lease the stand still has (a request
        that was not answered is repeated under its key), `("new", None)` for one that is gone and released (the
        caller takes a new key) or that does not exist. A lease whose status the stand cannot tell raises
        `LeaseUnknown` after it is routed; a gone one whose release is not confirmed raises `ReleaseOpen`."""
        lease = holder.get("lease")
        if lease is None or lease["state"] == RELEASED:
            return "new", None
        unconfirmed = lease["state"] == UNCONFIRMED
        if "lease_id" not in lease:                     # the answer was never recorded: the key finds the lease
            offer = self.request(holder, run, head, resources)
            if not unconfirmed:
                return "reuse", offer
            if "lease" not in holder:
                return "new", None
        if unconfirmed:                                 # a release the stand did not confirm is repeated, not trusted
            outcome = self.release(holder)
            if outcome != RELEASED:
                raise ReleaseOpen(outcome, f"lease {lease['lease_id']} is not released yet ({outcome})")
            return "new", None
        try:
            state = self.adapter.status(lease["lease_id"])
        except StandError:
            state = "unknown"
        if state == "active":
            return "reuse", {"id": lease["lease_id"], "lease_until": lease.get("lease_until"), **lease.get("offer", {})}
        if state == "gone":
            outcome = self.release(holder)
            if outcome != RELEASED:
                raise ReleaseOpen(outcome, f"lease {lease['lease_id']} is gone but its release is not confirmed ({outcome})")
            return "new", None
        self.tell(lease, "status")
        raise LeaseUnknown(f"lease {lease['lease_id']} of the check of {head[:9]} cannot be confirmed after a restart "
                           f"({state}): it is neither used again nor replaced until the stand answers")

    def release(self, holder, run=None, resources=()):
        """`released` once the stand reads the release back, else `unconfirmed` (settling, unreadable) or `blocked`
        (cleanup blockers); the lease is recorded as `unconfirmed` and routed once. A lease still `requested` is
        first found by repeating its request (`run` and `resources` as the caller made it)."""
        lease = holder.get("lease")
        if lease is None or lease["state"] == RELEASED:
            return RELEASED
        try:
            if "lease_id" not in lease:                 # the answer was never recorded: the key finds the lease
                if run is None:
                    raise StandError("unknown", "the request of the lease cannot be repeated")
                if lease["state"] != UNCONFIRMED:       # the intent to release is saved before the id is found
                    lease["state"] = UNCONFIRMED
                    self.save()
                self.request(holder, run, lease["head"], list(resources))
                if "lease" not in holder:               # the stand has nothing under the key
                    return RELEASED
            outcome = self.adapter.release(lease["lease_id"])
        except StandError as error:
            if error.kind == "refused" and "lease" not in holder:
                return RELEASED
            outcome = UNCONFIRMED
        if outcome == RELEASED:
            lease["state"] = RELEASED
            lease.pop("release", None)
            self.save()
            if lease.get("routed"):
                self.route.close(lease, evidence(lease))
            return RELEASED
        lease.update(state=UNCONFIRMED, release=outcome)
        self.save()
        self.tell(lease, "release")
        return outcome

    def tell(self, lease, kind):
        """The owner hears of a lease once."""
        if lease.get("routed"):
            return
        self.route.open(lease, kind, evidence(lease))     # idempotent by item id: a stop before the save repeats it
        lease["routed"] = True
        self.save()
