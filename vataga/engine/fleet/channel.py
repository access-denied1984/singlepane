"""The hub's side of the poll channel (C5): heartbeat, the answer to a poll, and who is online (C9)."""
import threading
from dataclasses import replace

from .. import settings
from . import clock, keys, replica, store

NOTIFY: dict[str, threading.Event] = {}     # a machine's poll waits on its event; `store.enqueue` sets it
SEEN: dict[str, float] = {}                 # machine -> elapsed() at the receipt of its latest poll
BOOT = clock.elapsed()                      # a machine never seen since this start counts as seen now: offline comes later
LOCK = threading.Lock()


def event(name):
    with LOCK:
        return NOTIFY.setdefault(name, threading.Event())


def notify(name):
    event(name).set()


def online(machine, loaded):
    if machine.hub:
        return True
    if machine.last_seen is None:
        return False
    window = loaded.value("hub.lease_ttl") + loaded.value("hub.poll_wait")
    return clock.elapsed() - SEEN.get(machine.name, BOOT) <= window


def heartbeat(state, machine, body, now) -> store.Machine:
    """Record a poll: the snapshot the runner reported, the time, and the renewal of the leases it lists."""
    at = now.isoformat()
    row = replace(machine, last_seen=at, poll_sent_at=body.get("sent_at") or None,
                  version=str(body.get("version") or ""), commit=str(body.get("commit") or ""),
                  api_url=str(body.get("api_url") or ""), listen_url=str(body.get("listen_url") or ""),
                  slots_free=int(body.get("slots_free") or 0), slots_total=int(body.get("slots_total") or 0),
                  capabilities=body.get("capabilities") if isinstance(body.get("capabilities"), dict) else {})
    store.save_machine(state, row)
    SEEN[machine.name] = clock.elapsed()
    listed = body.get("leases")
    if isinstance(listed, list):
        store.renew(state, machine.name, [one for one in listed if isinstance(one, str)], at)
    return row


def record(state, loaded, machine, results):
    """Store the results a runner reports, each once, for commands of this machine only."""
    keep = loaded.value("hub.result_keep")
    mine = {command.id for command in store.pending(state, machine.name)}
    for one in results if isinstance(results, list) else []:
        if isinstance(one, dict) and one.get("id") in mine and isinstance(one.get("outcome"), str):
            detail = one.get("detail") if isinstance(one.get("detail"), dict) else {}
            store.record_result(state, store.Result(one["id"], one["outcome"], detail, store.now_text()), keep)


def sent_keys(loaded):
    def build():
        found = {}
        for repository in loaded.names("repositories"):
            found[repository] = settings.load(repository, machine_file=loaded.files[settings.MACHINE],
                                              shipped=loaded.shipped)
        return keys.render(found or {"": loaded})
    return loaded.derived("fleet.keys", build)


def term_row(state):
    return store.read(store.folder(state), "term.json", None)


def answer(state, loaded, machine, body, now, held_until) -> dict:
    """The poll's answer. `held_until` is an `elapsed()` time, or None to answer at once: with no pending command the
    answer waits for one until then."""
    signal = event(machine.name)
    signal.clear()
    commands = store.pending(state, machine.name)
    while not commands and held_until is not None:
        left = held_until - clock.elapsed()
        if left <= 0 or not signal.wait(left):
            break
        signal.clear()
        commands = store.pending(state, machine.name)
    hubs = [one for one in store.machines(state).values() if one.hub]
    row = term_row(state)
    sent = sent_keys(loaded)
    return {"term": None if row is None else [row["number"], row["name"]],
            "hub_url": (row or {}).get("hub_url") or loaded.value("hub.listen_url"),
            "hub_commit": hubs[0].commit if hubs else "",
            "commands": [vars(command) for command in commands],
            "keys": sent, "keys_sha": keys.sha(sent),
            "tokens": sorted(one.token_sha256 for one in store.machines(state).values()),
            "acks": {"journal": replica.append(state, machine.name, body.get("journal")), "readings": None}, "ledger": {}}
