"""The tracker poll as an event source: each poll reads the watched cards, diffs them against the snapshot of the
previous poll and appends `card.changed`, `card.closed` and `card.deleted` events to the inbox (events.py).

A project's watched cards are the cards of its queued epics and the cards its runs hold. A card is read through the
tracker's `read_card(number)`: `Found(record)`, `NotFound` (the tracker said it does not exist and the repository read
right after) or `Unknown(reason)`. Only `NotFound` is an absence; an `Unknown` card keeps its old snapshot entry and
gives no event, so an outage or a refused read is never taken for a deletion.

Files under `<state dir>`:

- `card-snapshot.json`: `{v, cards: {<number>: record}}` of the last complete poll; no file is the first poll, which
  only learns the snapshot (every card would be new otherwise).
- `card-poll.json`: `{at}`, the time of the last complete poll, for `poll_every`.

The events of a poll are appended before the snapshot is replaced. An event's id is deterministic (events.event), so a
poll that died between the two finds the same diff again and appends nothing twice.

A card the snapshot knows but the listing of the epics no longer names is read by its number: a tracker lists the cards
that exist, so a deleted card leaves the listing and only that read can tell a deletion from a card taken out of the
epic. One lock per project (`locks/`) holds a whole poll (listing, reads, diff, appends, snapshot, mark), so the tick's
poll and the watch's forced poll never replace the snapshot with an older read.
"""
import json
from pathlib import Path

from . import events, kanban_run
from ..ports.tracker import Found, NotFound

SOURCE = "tracker-poll"
TRACKED = ("state", "state_reason", "status", "title_sha", "body_sha", "labels", "depends_on", "order", "updated")
HELD = {"RUN", "WAITING_OWNER", "DONE", "PAUSED"}       # the groups of kanban_run.PHASES whose card its run still holds


def snapshot_path(state_dir):
    return Path(state_dir) / "card-snapshot.json"


def load(state_dir):
    """`{number: record}` of the last poll, or None when there was none (or its file is unreadable)."""
    stored = events.load_json(snapshot_path(state_dir), None)
    if not (isinstance(stored, dict) and isinstance(stored.get("cards"), dict)):
        return None
    return {int(number): record for number, record in stored["cards"].items()}


def save(state_dir, cards):
    events.write_atomic(snapshot_path(state_dir), json.dumps(
        {"v": 1, "cards": {str(number): cards[number] for number in sorted(cards)}}, indent=1))


def watched(port, entries, runs):
    """`(epic cards, held cards)`: the numbers of the project's queued epics (`port.epic(name)`) and of the cards its
    runs hold until they are merged or stopped."""
    epic = {member.number for entry in entries if entry["kind"] == "epic" for member in port.epic(entry["name"])}
    held = {int(run["number"]) for run in runs
            if run.get("number") and kanban_run.PHASES.get(run.get("phase"), run.get("phase")) in HELD}
    return epic, held


def _event(project, kind, record, fields):
    data = {"number": record["number"], "fields": fields, "state": record["state"], "status": record["status"],
            "updated": record["updated"]}
    if kind == "card.closed":
        data["state_reason"] = record["state_reason"]
    return events.event(SOURCE, kind, project, f"card:{record['number']}", data)


def diff(project, old, number, result, is_new):
    """The event of one card between two polls, or None."""
    before = old.get(number)
    if isinstance(result, NotFound):
        if not before:
            return None
        # the last state seen is in the id: a card that was restored and deleted again is a new deletion
        return events.event(SOURCE, "card.deleted", project, f"card:{number}",
                            {"number": number, "updated": before.get("updated"), "title_sha": before.get("title_sha")})
    if not isinstance(result, Found):
        return None
    record = result.record
    if before is None:
        return _event(project, "card.changed", record, ["new"]) if is_new else None
    fields = [name for name in TRACKED if before.get(name) != record.get(name)]
    if not fields:
        return None
    closed = before["state"] == "open" and record["state"] == "closed"
    return _event(project, "card.closed" if closed else "card.changed", record, fields)


def poll(project, state_dir, read, epic, held):
    """One poll of the cards `epic | held` and of the cards the last snapshot knew that are no longer named, read with
    `read(number)`: appends the events of the diff, then replaces the snapshot. Returns the events appended (a repeated
    one is not appended again). A `read` that raises leaves the inbox and the snapshot as they were."""
    old = load(state_dir)
    watching = epic | held
    results = {number: read(number) for number in sorted(watching | set(old or ()))}
    cards = {number: result.record for number, result in results.items()
             if isinstance(result, Found) and number in watching}
    if old is not None:
        cards.update({number: old[number] for number, result in results.items()
                      if not isinstance(result, (Found, NotFound)) and number in old})     # unknown: not seen again yet
    appended = []
    if old is not None:
        for number, result in results.items():
            record = diff(project, old, number, result, number in epic) if number in watching or isinstance(
                result, NotFound) else None     # a card taken out of the watch is no change, only a deletion is told
            if record is not None and events.append(state_dir, record):
                appended.append(record)
    save(state_dir, cards)
    return appended


def due(state_dir, every, now):
    """Whether `every` seconds have passed since the last complete poll (a clock that went back counts as due)."""
    last = events.load_json(Path(state_dir) / "card-poll.json", {}).get("at")
    return not isinstance(last, (int, float)) or not 0 <= now - last < every


def mark(state_dir, now):
    events.write_atomic(Path(state_dir) / "card-poll.json", json.dumps({"at": now}))


def run(project, state_dir, read, port, entries, runs, *, every, now, force=False):
    """The poll of a project when `poll_every` has passed (or `force`: after a watch fire); the events appended, or
    None when it was not due. A poll that failed is due again at once."""
    with events.hold(state_dir, "card-poll"):
        if not force and not due(state_dir, every, now):
            return None
        epic, held = watched(port, entries, runs)
        appended = poll(project, state_dir, read, epic, held)
        mark(state_dir, now)
        return appended


def report_unsupported(state_dir, project, tracker, report):
    """A tracker whose client has no `read_card` or no planning port gives no card events: the owner is told once
    (a marker in the state dir), never by a silent skip."""
    marker = Path(state_dir) / "card-poll-unsupported"
    if marker.exists():
        return
    report(f"card poll of {project} is off: the {tracker!r} tracker client offers no read_card(number) "
           "(Found | NotFound | Unknown) or no planning_port, so no card.* event comes from it")
    events.write_atomic(marker, tracker)
