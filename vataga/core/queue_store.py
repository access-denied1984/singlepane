"""The work queue store: typed entries of any registered kind in one machine file (`queue.json` beside the machine
config, not git), and the atomic reservation of a slot for an entry.

An entry is `{id, kind, project, ref, payload, state, added_at, attempts, run, reserved_at, token}`; `state` is one of STATES.
A reservation is an entry in `running`: it holds a slot from `reserve` until `finish`, and `run` is set by `start` once
the run exists. `reserve` gives the reservation a `token`: the dispatcher names the run it creates by that token, `start`
creates the run (calling `launch(token)` under the lock) and `finish` ends it, both only with the matching token: a
dispatcher whose reservation was released (and maybe taken by another), or that passes none, is refused and creates no
run. `reconcile` releases a reservation only when no run exists under its token. Every change happens under the machine queue lock (`queue.lock`, an exclusive `flock`), so two
dispatchers that see one free slot cannot both take it, and the same entry id is stored once.

An intent (`card_intent`, `epic_intent`) is the owner's own wish, not startable work: it is a card or an epic the plan
expands into startable entries of the kinds `card` and `epic`. `sync` never touches an intent, `set_intents` replaces
the owner's list as a whole and `drop_intent` takes one out; an intent kind is in no project's `[queue] kinds`, so the
queue rule never picks one.

A new kind of work is one entry of KINDS; the store never branches on a kind. The slot limits come from the caller
(the work mode's `max_active` for the machine, the project's own for a project); runs the store does not track yet are
passed as `outside` / `project_outside`.
"""
import fcntl
import json
import os
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

STATES = ("queued", "ignored", "running", "done", "failed")
REACTION = "reaction"       # `payload.origin` of an entry the action `enqueue` of a reaction added


class QueueError(Exception):
    pass


def _number(ref):
    return isinstance(ref, int) and not isinstance(ref, bool)


@dataclass(frozen=True)
class Kind:
    valid_ref: Callable[[object], bool]
    intent: bool = False        # the owner's wish the plan expands, never startable and never swept by `sync`


def _matches(pattern):
    return lambda ref: isinstance(ref, str) and re.fullmatch(pattern, ref) is not None


KINDS = {
    "card": Kind(_number),                                   # a card number
    "epic": Kind(lambda ref: isinstance(ref, str) and bool(ref.strip())),   # an epic name
    "pr_fix": Kind(_number),                                 # a pull request number
    "card_intent": Kind(_number, intent=True),               # the owner's `card N`
    "epic_intent": Kind(lambda ref: isinstance(ref, str) and bool(ref.strip()), intent=True),   # the owner's `epic NAME`
    "comment_reply": Kind(_matches(r"[0-9]+(@[0-9a-f]{40})?#r?[0-9]+")),     # `<PR number>@<full head SHA>#<comment id>` (a plain issue has no head: `<number>#<comment id>`), `r` before the id of a review comment
    "colleague_review": Kind(_matches(r"[0-9]+@[0-9a-f]{40}")),   # `<PR number>@<full head SHA>`: one entry per head
}


def _is_intent(entry):
    kind = KINDS.get(entry["kind"])
    return kind is not None and kind.intent


def path_of(machine_path):
    return Path(machine_path).expanduser().parent / "queue.json"


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.lock_path = self.path.with_name("queue.lock")

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self):
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as error:
            raise QueueError(f"{self.path} cannot be read: {error}") from None
        if not isinstance(data, list):
            raise QueueError(f"{self.path} is not a list of entries")
        return data

    def _write(self, entries):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2))
        tmp.replace(self.path)

    def _change(self, change):
        """Runs `change(entries)` under the lock and stores the entries when it returns without raising."""
        with self.locked():
            entries = self._read()
            result = change(entries)
            self._write(entries)
            return result

    def entries(self):
        with self.locked():
            return self._read()

    @staticmethod
    def _find(entries, entry_id):
        for entry in entries:
            if entry["id"] == entry_id:
                return entry
        raise QueueError(f"no queue entry {entry_id!r}")

    def add(self, kind, project, ref, payload=None, *, now):
        """The new entry, or None when an entry with the same id is already stored (in any state)."""
        if kind not in KINDS:
            raise QueueError(f"unknown kind {kind!r}; registered: {', '.join(KINDS)}")
        if not isinstance(project, str) or not project:
            raise QueueError("an entry needs a project")
        if not KINDS[kind].valid_ref(ref):
            raise QueueError(f"{ref!r} is not a reference of kind {kind}")
        entry = {"id": f"{kind}:{project}:{ref}", "kind": kind, "project": project, "ref": ref,
                 "payload": payload or {}, "state": "queued", "added_at": now, "attempts": 0, "run": None,
                 "reserved_at": None, "token": None}

        def change(entries):
            if any(e["id"] == entry["id"] for e in entries):
                return None
            entries.append(entry)
            return entry
        return self._change(change)

    def sync(self, project, kinds, wanted, *, now):
        """Makes the entries of `project` of the given `kinds` those a source lists now. `wanted` is
        `[(kind, ref, payload)]` in the source's order. A queued, done or failed entry the source does not list leaves,
        a done or failed one is forgotten even when it is listed (the source says the work is open again), a queued one
        that stays keeps its `added_at`; a queued entry a reaction added (`origin` REACTION) that is not a card is not the
        source's and stays as it is, but the source listing it takes it over (its payload replaces the reaction's); a reservation, an ignored entry and every other
        project's entries are not touched. The queued entries of the project follow the source's order after the
        others. Returns the entries that are queued for the project: the reaction's first, then the source's."""
        kinds = tuple(kind for kind in kinds if kind in KINDS and not KINDS[kind].intent)

        def change(entries):
            wanted_ids, kept = {}, {}
            for kind, ref, payload in wanted:
                if kind not in KINDS or KINDS[kind].intent or not KINDS[kind].valid_ref(ref):
                    raise QueueError(f"{ref!r} is not a reference of kind {kind}")
                wanted_ids[f"{kind}:{project}:{ref}"] = (kind, ref, payload)
            # an entry a reaction queued (`payload.origin`) stays until it starts or is dropped, unless the source lists it
            # too (then the source's entry wins: its payload replaces the reaction's) or it is a card (a card is startable
            # only as the planner reads it, so only the source keeps one)
            own = lambda e: e["project"] == project and e["kind"] in kinds
            reacted = lambda e: (e["state"] == "queued" and e["kind"] != "card" and e["id"] not in wanted_ids
                                 and (e.get("payload") or {}).get("origin") == REACTION)
            managed = lambda e: own(e) and not reacted(e)
            old = {e["id"]: e for e in entries if managed(e) and e["state"] == "queued"}
            others = [e for e in entries if not (managed(e) and e["state"] in ("queued", "done", "failed"))]
            held = {e["id"] for e in others if own(e)}
            queued = []
            for entry_id, (kind, ref, payload) in wanted_ids.items():
                if entry_id in held:
                    continue
                entry = old.get(entry_id)
                if entry is None:
                    entry = {"id": entry_id, "kind": kind, "project": project, "ref": ref, "payload": payload or {},
                             "state": "queued", "added_at": now, "attempts": 0, "run": None, "reserved_at": None,
                             "token": None}
                else:
                    entry["payload"] = payload or {}
                queued.append(entry)
            reaction = [e for e in others if own(e) and reacted(e)]
            entries[:] = others + queued
            return [dict(e) for e in reaction + queued]
        return self._change(change)

    def intents(self):
        """The owner's intents, in the owner's order."""
        return [e for e in self.entries() if _is_intent(e)]

    @staticmethod
    def _intent_order(wanted):
        order = []
        for kind, project, ref, *payload in wanted:
            if kind not in KINDS or not KINDS[kind].intent or not isinstance(project, str) or not project \
                    or not KINDS[kind].valid_ref(ref):
                raise QueueError(f"{ref!r} is not an intent of kind {kind} in project {project!r}")
            order.append((f"{kind}:{project}:{ref}", kind, project, ref, payload[0] if payload else None))
        if len({key for key, *_ in order}) != len(order):
            raise QueueError("an intent is listed twice")
        return order

    @staticmethod
    def _replace_intents(entries, order, now):
        """Rewrites the intents of `entries` to `order`; returns `(before, written)`, the intents as they were and as
        this write left them."""
        held = {e["id"]: e for e in entries if _is_intent(e)}
        before = [dict(e) for e in held.values()]
        intents = []
        for key, kind, project, ref, payload in order:
            entry = held.get(key)
            if entry is None:
                entry = {"id": key, "kind": kind, "project": project, "ref": ref, "payload": payload or {},
                         "state": "queued", "added_at": now, "attempts": 0, "run": None, "reserved_at": None,
                         "token": None}
            elif payload is not None and entry.get("payload") != payload:
                entry = {**entry, "payload": payload}
            intents.append(entry)
        entries[:] = [e for e in entries if not _is_intent(e)] + intents
        return before, [dict(e) for e in intents]

    def set_intents(self, wanted, *, now):
        """Makes the owner's intents exactly `wanted`, `[(kind, project, ref)]` of intent kinds in the owner's order; a
        fourth element is the intent's payload (`origin` REACTION for a card a reaction asked for). An intent that stays
        keeps its entry; the other entries are not touched. Returns the intents."""
        return self.swap_intents(wanted, now=now)[1]

    def swap_intents(self, wanted, *, now):
        """`set_intents` that returns `(before, written)`: the intents as they were and as this write left them, both
        taken under the one lock of the write, the pair `restore_intents` takes back."""
        order = self._intent_order(wanted)
        return self._change(lambda entries: self._replace_intents(entries, order, now))

    def edit_intents(self, edit, *, now):
        """`set_intents` of what `edit(intents)` returns, `intents` being the owner's intents as they stand under the
        lock: a change that depends on the queue is not interleaved with another process's. Returns the intents."""
        def change(entries):
            wanted = edit([dict(e) for e in entries if _is_intent(e)])
            return self._replace_intents(entries, self._intent_order(wanted), now)[1]
        return self._change(change)

    def restore_intents(self, before, written):
        """Takes back one write of the intents: `before` is what `intents()` returned ahead of it, `written` what it
        left. The intents the write added go, the ones it dropped return in their place and order; an intent added
        since by someone else, and every other entry, stays."""
        gone = {e["id"] for e in written} - {e["id"] for e in before}
        wanted = {e["id"] for e in before}
        written_by_id = {e["id"]: e for e in written}

        def change(entries):
            held = {e["id"]: e for e in entries if _is_intent(e)}
            def back(prior):
                current = held.get(prior["id"])
                if current is None:
                    return dict(prior)
                # the write may have changed the payload of a kept intent: give it back unless someone changed it since
                if current.get("payload") == written_by_id.get(prior["id"], {}).get("payload"):
                    return {**current, "payload": prior.get("payload")}
                return current
            restored = [back(e) for e in before]
            added_since = [e for e in entries if _is_intent(e) and e["id"] not in gone and e["id"] not in wanted]
            entries[:] = [e for e in entries if not _is_intent(e)] + restored + added_since
        return self._change(change)

    def import_intents(self, wanted, legacy, *, now):
        """Moves the queue an earlier migration left as startable `card`/`epic` entries into intents, once: when the store
        holds no intent yet, `wanted` (`[(kind, project, ref)]` of intent kinds, in order) becomes the intents and the
        queued entries whose id is in `legacy` go. Returns False, changing nothing, when an intent exists."""
        order = [(f"{kind}:{project}:{ref}", kind, project, ref) for kind, project, ref in wanted]
        for _, kind, project, ref in order:
            if kind not in KINDS or not KINDS[kind].intent or not isinstance(project, str) or not project \
                    or not KINDS[kind].valid_ref(ref):
                raise QueueError(f"{ref!r} is not an intent of kind {kind} in project {project!r}")

        def change(entries):
            if any(_is_intent(e) for e in entries):
                return False
            entries[:] = [e for e in entries if not (e["id"] in legacy and e["state"] == "queued")] + [
                {"id": key, "kind": kind, "project": project, "ref": ref, "payload": {}, "state": "queued",
                 "added_at": now, "attempts": 0, "run": None, "reserved_at": None, "token": None}
                for key, kind, project, ref in order]
            return True
        return self._change(change)

    def drop_intent(self, entry_id):
        """Takes one intent out; False when the store holds none by that id."""
        def change(entries):
            kept = [e for e in entries if not (e["id"] == entry_id and _is_intent(e))]
            found = len(kept) != len(entries)
            entries[:] = kept
            return found
        return self._change(change)

    def adopt(self, wanted, ignored=(), *, now):
        """Takes the owner's own list into the store, once. `wanted` is `[(kind, project, ref)]` in the owner's order,
        `ignored` the `(kind, project, ref)` the owner never wants started. An entry the store holds keeps its fields;
        a missing one is added as queued; a queued or failed one that `ignored` names becomes ignored (a reservation,
        a done and an ignored entry keep their state). The adopted entries follow the entries the list does not name,
        in the owner's order, the ignored ones last. Returns the adopted entries."""
        def entry_id(kind, project, ref):
            if kind not in KINDS or not isinstance(project, str) or not project or not KINDS[kind].valid_ref(ref):
                raise QueueError(f"{ref!r} is not a reference of kind {kind} in project {project!r}")
            return f"{kind}:{project}:{ref}"

        order = [(entry_id(*item), item) for item in wanted]
        order += [(entry_id(*item), item) for item in ignored if entry_id(*item) not in {i for i, _ in order}]
        mute = {entry_id(*item) for item in ignored}

        def change(entries):
            held = {e["id"]: e for e in entries}
            adopted = []
            for key, (kind, project, ref) in order:
                entry = held.get(key) or {"id": key, "kind": kind, "project": project, "ref": ref, "payload": {},
                                          "state": "queued", "added_at": now, "attempts": 0, "run": None,
                                          "reserved_at": None, "token": None}
                if key in mute and entry["state"] in ("queued", "failed"):
                    entry["state"] = "ignored"
                adopted.append(entry)
            named = {e["id"] for e in adopted}
            entries[:] = [e for e in entries if e["id"] not in named] + adopted
            return [dict(e) for e in adopted]
        return self._change(change)

    def _move(self, entry_id, allowed, state):
        def change(entries):
            entry = self._find(entries, entry_id)
            if entry["state"] not in allowed:
                raise QueueError(f"{entry_id} is {entry['state']}, not {' or '.join(allowed)}")
            entry["state"] = state
            return dict(entry)
        return self._change(change)

    def drop(self, entry_id):
        """Takes a queued, ignored or failed entry out of the store: the entry, or None when there is none to take. A
        reservation is a running dispatcher's and a done entry is history: both stay."""
        def change(entries):
            found = next((e for e in entries if e["id"] == entry_id), None)
            if found is None or found["state"] in ("running", "done"):
                return None
            entries.remove(found)
            return dict(found)
        return self._change(change)

    def ignore(self, entry_id):
        return self._move(entry_id, ("queued", "failed"), "ignored")

    def unignore(self, entry_id):
        return self._move(entry_id, ("ignored",), "queued")

    def retry(self, entry_id):
        return self._move(entry_id, ("failed",), "queued")

    def reserve(self, entry_id, *, now, machine_limit, project_limit, outside=0, project_outside=0):
        """Takes a slot for a queued entry; None when it is not queued or a limit is reached. The machine limit counts
        every reserved or running entry plus `outside`; the project limit those of the entry's project plus
        `project_outside` (None: only the machine limit applies)."""
        def change(entries):
            entry = self._find(entries, entry_id)
            if entry["state"] != "queued":
                return None
            taken = [e for e in entries if e["state"] == "running"]
            if len(taken) + outside >= machine_limit:
                return None
            if project_limit is not None and \
                    sum(e["project"] == entry["project"] for e in taken) + project_outside >= project_limit:
                return None
            entry.update(state="running", attempts=entry["attempts"] + 1, reserved_at=now, run=None, token=uuid.uuid4().hex)
            return dict(entry)
        return self._change(change)

    @staticmethod
    def _held(entry, token):
        if entry["state"] != "running":
            raise QueueError(f"{entry['id']} holds no reservation")
        if token is None or entry["token"] != token:
            raise QueueError(f"{entry['id']} is reserved by another dispatcher")

    def start(self, entry_id, launch, *, token):
        """Creates the run and attaches it to the reservation `token` names. `launch(token)` makes the run (named by
        the token) and returns its id; it is called under the queue lock only after the reservation is checked, so a
        repeated start with the same token returns the attached run without launching again, and a
        dispatcher whose reservation was released or re-taken, or that passes no token, creates no run."""
        def change(entries):
            entry = self._find(entries, entry_id)
            self._held(entry, token)
            if entry["run"] is None:
                entry["run"] = launch(token)
            return dict(entry)
        return self._change(change)

    def finish(self, entry_id, *, ok, token):
        def change(entries):
            entry = self._find(entries, entry_id)
            self._held(entry, token)
            entry["state"] = "done" if ok else "failed"
            return dict(entry)
        return self._change(change)

    def reconcile(self, *, now, run_exists, expiry, max_retries):
        """`run_exists(token, run)` tells whether a run exists for a reservation: by `run` once attached, else by the
        reservation `token` the run was named with. Releases the reservations without one once `expiry` seconds have
        passed (the start did not count as an attempt) and requeues failed entries that have retries left; `attempts - 1` retries are used."""
        def change(entries):
            for entry in entries:
                if entry["state"] == "running":
                    if not run_exists(entry["token"], entry["run"]) and now - entry["reserved_at"] > expiry:
                        entry.update(state="queued", attempts=entry["attempts"] - 1, reserved_at=None, run=None, token=None)
                elif entry["state"] == "failed" and entry["attempts"] <= max_retries:
                    entry["state"] = "queued"
        return self._change(change)
