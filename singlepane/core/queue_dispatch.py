"""What `slot.free` and `queue.changed` do: start what the queue rule picks (core/queue_rule.py) while a slot is free.

A `Filler` holds the machine's free slots and each project's (`Facts`, a snapshot taken when the tick measured them).
`fill` reserves the entry `queue_rule.next` picks through the queue store (one dispatcher gets it), starts its run
with `launch(entry)` outside the store's lock, attaches the run to the reservation and ends it; the slot the start took
is taken off the facts (not that of a `SLOTLESS` kind), and the next pick follows until nothing may start. `launch` raises `LaunchFailed` when the run
could not start (the entry is `failed`, the slot stays free) and `AlreadyStarted` when its work has a run already (the
entry is `done`); any other error ends the entry `failed`, stops every later start of this filler and is raised.
"""
import contextlib
import dataclasses
import threading
import time

from . import handover, queue_rule


SLOTLESS = frozenset({"comment_reply"})     # the kinds whose start runs no agent: the pin is made at once, the slot stays free
RESERVATION_EXPIRY = 600     # seconds a reservation may hold a slot without ending: its dispatcher died between the two


def expire(store, now):
    """Frees the slots of reservations that never ended (`store.reconcile`: no run is looked for, a started run has its
    work marked busy by its own files, so the entry only goes back to the queue when the source lists it again)."""
    store.reconcile(now=now, run_exists=lambda token, run: False, expiry=RESERVATION_EXPIRY, max_retries=0)


class Holders:
    """The project locks of one dispatch. A handler of the dispatch takes its project's lock through `holding`, which
    registers it in the same step: from the moment the handler began to try the lock until it settled (it owns the lock or
    another process does) the project is `pending`, so a start never sees a lock the dispatch's own handler holds before
    the handler is registered. The handler of a project that holds its lock is idle unless it is the one filling (the
    filler's guard lets one fill at a time), so a start of that project is safe under that lock.

    `protect(project)` guards a start: the lock a handler of this dispatch holds (it is kept until the start ends), or the
    project's lock taken without waiting; false when another process holds it. Nothing waits for a lock: a `pending`
    project is waited for only until its handler's non-blocking attempt settles."""
    def __init__(self, take):
        self.take = take
        self.pending, self.inside, self.starting = set(), set(), {}
        self.changed = threading.Condition()

    @contextlib.contextmanager
    def holding(self, project):
        """The project's lock for its handler, never waited for; yields whether it is owned."""
        with self.changed:
            self.pending.add(project)
        try:
            with self.take(project) as owned:
                with self.changed:
                    self.pending.discard(project)
                    if owned:
                        self.inside.add(project)
                    self.changed.notify_all()
                try:
                    yield owned
                finally:
                    if owned:
                        with self.changed:     # the lock stays until the starts guarded by it ended
                            self.changed.wait_for(lambda: not self.starting.get(project))
                            self.inside.discard(project)
        finally:
            with self.changed:
                self.pending.discard(project)
                self.changed.notify_all()

    @contextlib.contextmanager
    def protect(self, project):
        with contextlib.ExitStack() as stack:
            with self.changed:     # the check of the handlers and the take of the lock are one step: no handler registers between
                self.changed.wait_for(lambda: project not in self.pending)
                guarded = project in self.inside
                if guarded:
                    self.starting[project] = self.starting.get(project, 0) + 1
                    owned = True
                else:
                    owned = stack.enter_context(self.take(project))     # never waits, so the condition is held only briefly
            if guarded:
                stack.callback(self.finished, project)
            yield owned

    def finished(self, project):
        with self.changed:
            self.starting[project] -= 1
            self.changed.notify_all()


class LaunchFailed(Exception):
    pass


class AlreadyStarted(Exception):
    pass


class Filler:
    def __init__(self, store, facts, launch, clock=time.time, protect=None):
        self.store, self.facts, self.launch, self.clock = store, facts, launch, clock
        self.protect = protect or (lambda project: contextlib.nullcontext(True))     # holds a project's lock for a start
        self.guard, self.halted = threading.Lock(), False

    def fill(self, skip=()):
        """The entries started now, in order; the projects in `skip` are left out, and so is a project `protect` refuses, and a
        project the engine serves (core/handover.py): its entries stay queued, the engine picks its work."""
        started = []
        with self.guard:
            skip = set(skip) | {project for project in {e["project"] for e in self.store.entries()} if handover.handed_over(project)}
            while not self.halted:
                with contextlib.ExitStack() as held:     # the pick's project is protected from its reservation to the end of its start
                    entry = queue_rule.reserve_next(self.store, self.facts, now=self.clock(), skip=skip,
                                                    protect=lambda project: held.enter_context(self.protect(project)))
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
                    if entry["kind"] not in SLOTLESS:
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
