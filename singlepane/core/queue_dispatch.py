"""What `slot.free` and `queue.changed` do: start what the queue rule picks (core/queue_rule.py) while a slot is free.

A `Filler` holds the machine's free slots and each project's (`Facts`, a snapshot taken when the tick measured them).
`fill` reserves the entry `queue_rule.next` picks through the queue store (one dispatcher gets it), starts its run
with `launch(entry)` outside the store's lock, attaches the run to the reservation and ends it; the slot the start took
is taken off the facts, and the next pick follows until nothing may start. `launch` raises `LaunchFailed` when the run
could not start (the entry is `failed`, the slot stays free) and `AlreadyStarted` when its work has a run already (the
entry is `done`); any other error ends the entry `failed`, stops every later start of this filler and is raised.
"""
import dataclasses
import threading
import time

from . import queue_rule


RESERVATION_EXPIRY = 600     # seconds a reservation may hold a slot without ending: its dispatcher died between the two


def expire(store, now):
    """Frees the slots of reservations that never ended (`store.reconcile`: no run is looked for, a started run has its
    work marked busy by its own files, so the entry only goes back to the queue when the source lists it again)."""
    store.reconcile(now=now, run_exists=lambda token, run: False, expiry=RESERVATION_EXPIRY, max_retries=0)


class LaunchFailed(Exception):
    pass


class AlreadyStarted(Exception):
    pass


class Filler:
    def __init__(self, store, facts, launch, clock=time.time):
        self.store, self.facts, self.launch, self.clock = store, facts, launch, clock
        self.guard, self.halted = threading.Lock(), False

    def fill(self, project=None):
        """The entries started now, in order; with `project` only that project's (the others wait for their own event)."""
        started = []
        with self.guard:
            while not self.halted:
                entry = queue_rule.reserve_next(self.store, self.facts, now=self.clock(), project=project)
                if entry is None:
                    break
                token = entry["token"]
                try:
                    run = self.launch(entry)
                except AlreadyStarted:
                    self.store.finish(entry["id"], ok=True, token=token)
                    continue
                except LaunchFailed:
                    self.store.finish(entry["id"], ok=False, token=token)
                    continue
                except BaseException:
                    self.halted = True
                    self.store.finish(entry["id"], ok=False, token=token)
                    raise
                self.store.start(entry["id"], lambda _: run, token=token)
                self.store.finish(entry["id"], ok=True, token=token)
                self.facts = self.took(entry["project"])
                started.append(entry)
        return started

    def took(self, project):
        """The facts after one start of `project`: a slot of the machine and of the project is gone."""
        limit = self.facts.project_limits.get(project)
        limits = dict(self.facts.project_limits)
        if limit is not None:
            limits[project] = max(0, limit - 1)
        return dataclasses.replace(self.facts, machine_limit=max(0, self.facts.machine_limit - 1), project_limits=limits)
