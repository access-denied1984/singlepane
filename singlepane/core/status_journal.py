"""The journal of a run's tracker status writes, and the human changes it tells apart from them.

The tracker holds one status per card and anybody may change it while a run works. A run keeps, in its own file:

- `intent_at_claim`: the status the card had when the run claimed it (what a run that ends without a merge gives
  back); a run of before the journal has none;
- `status_write`: `{pending_status, previous_status, event}`, stored before each write and cleared after it; one that is
  still there was interrupted, and the next write decides what happened by reading the tracker: `pending_status`
  means the write landed (confirm it), `previous_status` that it did not (clear it and recompute), anything else is a
  human change;
- `last_written_status`: what the run wrote last and the tracker is expected to show;
- `history`: `[{at, event, before, after, by}]`, every decision, `by` being `singlepane`, `human` or `unknown`. An
  event name with a suffix is a decision about the write of that event: `:confirmed`, `:lost`, `:human`, `:race`.

A human change is read from the tracker as a difference from the status the run expects, and recorded. What it does is
the project's rows of `card.changed` (core/reactions.py; defaults/workflow.toml): by default a move to the intent
(`ready`, `idea`, To Do) or a close asks the owner "stop run X?" (`owner_item(stop_run)`: an item `status:<status>:<n>`,
one per change) and holds the run's status writes (`status(hold)`) until the item is closed or the card is moved again:
the run never stops itself. A move to another execution status is recorded (`status(recompute)`) and the status of the
next event is written back over it. A run that ends without a merge gives the card its status of the claim back by the
row of `reconcile.subject` (`status(restore_intent)`); a run that is not a card's own (a sync or a fix of an open PR)
does not end its card and owes it neither the restore nor the question about a missing intent.

Known limit K1 (docs/events.md): the tracker has no conditional write, so a change by a human between our read and
our write is overwritten and not seen afterwards. Only a change that lands after our write and before the read-back
shows in the history, as `unknown`; the next event finds the card differing from `last_written_status`.
"""
import json
from dataclasses import dataclass
from typing import Any, Optional

from . import alarms, items, language, reactions
from .language import say

INTENT = ("ready", "idea", "to do", "todo")         # the statuses of a card nobody works on yet, as the owner left it
MERGED = "merged"
HUMAN, SINGLEPANE, UNKNOWN = "human", "singlepane", "unknown"
UNREAD = object()                                   # the tracker could not tell the status of the card just now
NOREAD = object()                                   # the tracker has no way to tell the status of a card at all
ABSENT = object()                                   # no status was read yet (as an argument)
WRITTEN, UNCHANGED, HELD, DEFERRED, SKIPPED = "written", "unchanged", "held", "deferred", "skipped"


def read(tracker, number):
    """The status the tracker shows now (None when the card has none), `UNREAD` when it cannot be read now and
    `NOREAD` when the tracker has no status read."""
    reader = getattr(tracker, "status", None)
    if reader is None:
        return NOREAD
    try:
        return reader(number)
    except Exception:
        return UNREAD


def closed(tracker, number):
    reader = getattr(tracker, "issue", None)
    try:
        return bool(reader) and (reader(number) or {}).get("state") == "closed"
    except Exception:
        return False


def deleted(tracker, number):
    """Whether the tracker confirmed the card does not exist (`read_card` says `NotFound`: the repository read right
    after); a read that says nothing, or a tracker with no such read, is not a confirmation."""
    from ..ports.tracker import NotFound
    reader = getattr(tracker, "read_card", None)
    try:
        return reader is not None and isinstance(reader(number), NotFound)
    except Exception:
        return False


def is_intent(project, status):
    names = {str(name).casefold() for name in INTENT}
    names |= {str(config_event(project, event)).casefold() for event in ("takeable", "idea")
              if config_event(project, event)}
    return status is not None and str(status).casefold() in names


def config_event(project, event):
    from ..settings import config
    return config.status_event(project.statuses, event)


def card_number(s):
    from . import kanban_run
    return kanban_run.card_number(s)


def save(state_dir, s, **fields):
    from . import kanban_run
    kanban_run.write(state_dir, s, **fields)


def record(state_dir, s, event, before, after, by, **fields):
    """Appends one decision to the run's history, in the same write as `fields`."""
    from . import kanban_run
    entry = {"at": kanban_run.stamp(), "event": event, "before": before, "after": after, "by": by}
    save(state_dir, s, history=[*(s.get("history") or []), entry], **fields)


def claim(state_dir, s, tracker, status=ABSENT):
    """Stores the status the card has now (or `status`, read before the card was taken) as the run's intent; the first
    claim of a run is the only one."""
    if "intent_at_claim" in s:
        return
    if status is ABSENT:
        status = read(tracker, card_number(s))
    if status is not UNREAD and status is not NOREAD:
        save(state_dir, s, intent_at_claim=status)


def claim_file(state_dir, run_id):
    from . import kanban_run
    return kanban_run.runs_dir(state_dir) / f"{run_id}.claim.json"


def claim_marker(state_dir, run_id):
    try:
        return json.loads(claim_file(state_dir, run_id).read_text())
    except (OSError, ValueError):
        return None


def drop_claim_marker(state_dir, run_id):
    try:
        claim_file(state_dir, run_id).unlink()
    except OSError:
        pass


def before_claim(project, state_dir, run_id, tracker, number):
    """What a local delivery's start does before the executor's claim (the claim writes the card's status, and the run
    does not exist yet): returns the status the card had before any claim of this run, and stores the marker
    `{pending_status, previous_status, event}` in `runs/<id>.claim.json`. A marker left by a stopped start is judged by
    the tracker as any interrupted write: `pending_status` -> the claim landed (confirmed, the run takes it over),
    `previous_status` -> it did not (cleared, made again), another status -> a human change (the marker is dropped and
    the card is read as it is). Returns the intent, and a function that stores the marker just before `port.claim`."""
    current = read(tracker, number)
    marker = claim_marker(state_dir, run_id)
    if marker and current is not UNREAD and current is not NOREAD and not marker.get("resolved"):
        if current == marker.get("pending_status"):
            marker = {**marker, "resolved": "confirmed"}
        elif current == marker.get("previous_status"):
            marker = {**marker, "resolved": "lost"}
        else:
            marker = None
            drop_claim_marker(state_dir, run_id)
        if marker:
            write_json(claim_file(state_dir, run_id), marker)
    if marker and marker.get("resolved"):
        return marker["previous_status"], (lambda: None)
    pending = config_event(project, "working") or config_event(project, "started")

    def store():
        if pending and current is not UNREAD and current is not NOREAD:
            write_json(claim_file(state_dir, run_id), {"pending_status": pending, "previous_status": current,
                                                       "event": "claimed"})

    return current, store


def write_json(path, data):
    import os
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data))
    os.replace(temporary, path)


def claimed(state_dir, s, tracker, intent):
    """The run of a card the delivery took before the run existed: `intent` is what the card showed before the claim,
    and what it shows now is the claim's own write (or the claim marker's settled decision)."""
    claim(state_dir, s, tracker, intent)
    marker = claim_marker(state_dir, s["id"]) or {}
    resolved = marker.get("resolved")
    if resolved and not wrote(s):
        before, pending = marker["previous_status"], marker["pending_status"]
        if resolved == "confirmed":
            record(state_dir, s, "claimed:confirmed", before, pending, SINGLEPANE, last_written_status=pending)
        else:
            record(state_dir, s, "claimed:lost", before, before, SINGLEPANE)
    shown = read(tracker, card_number(s))
    if shown is not UNREAD and shown is not NOREAD and not wrote(s):
        before = None if intent is UNREAD or intent is NOREAD else intent
        record(state_dir, s, "claimed", before, shown, SINGLEPANE, last_written_status=shown)
    drop_claim_marker(state_dir, s["id"])


# -- the owner's items --------------------------------------------------------------------------------------


def open_item(project, state_dir, s, ident, key, **fields):
    """The owner's item `ident` of the run (once: a repeated call keeps the item as it is)."""
    subject = f"run:{s['id']}"
    text = language.render(say(key, ref=s.get("ref") or s["id"], title=s.get("title") or "", **fields),
                           language.settings_of(project)["owner"])
    items.Store(state_dir).collect(subject, [dict(id=ident, subject=subject, source="status", ref=ident, thread=None,
                                                  author="singlepane", text=str(text), created_at=items.now())])


def item_open(state_dir, s, ident):
    try:
        data = items.Store(state_dir).read(f"run:{s['id']}")
    except (KeyError, ValueError):
        return False
    return any(i["id"] == ident and i["status"] == "open" for i in data["items"])


# -- the write ----------------------------------------------------------------------------------------------


@dataclass
class Change:
    """A human change as the rows of `card.changed` see it: the event whose write found it, the status shown now, the
    name it is asked about (`shown`: `closed` for a closed card), the item's id, and whether the run's writes may be
    held (not for the merge). `committed` says the history entry is written; `held` is the status the run holds."""
    event: str
    expected: Any
    current: Any
    shown: Any
    shut: bool
    ident: str
    may_hold: bool
    writes: bool = False
    committed: bool = False
    held: Optional[str] = None


@dataclass
class Journal:
    """What a row sees where the journal decides: the project, the state directory, the tracker, the run, the human
    change under judgement (None at the end of a run) and, for a restore, the setter and the owner's gate."""
    project: Any
    state_dir: Any
    tracker: Any
    s: dict
    change: Optional[Change] = None
    setter: Any = None
    permit: Any = None

    @property
    def phase(self):
        return self.s.get("phase")


def rows_of(project):
    return getattr(getattr(project, "workflow", None), "reactions", ())


def commit(journal, **fields):
    """Writes the history entry of the human change with `fields` in one write (the first call), or `fields` alone."""
    change, s = journal.change, journal.s
    if change.committed:
        save(journal.state_dir, s, **fields)
        return
    record(journal.state_dir, s, f"{change.event}:human", change.expected, change.shown, HUMAN, **fields)
    change.committed = True


def recomputed(change):
    """The run takes the card as it is: what it shows now is what is expected, and a close is answered for."""
    return {"last_written_status": change.current, **({"closed_ok": True} if change.shut else {})}


def human_change(project, state_dir, tracker, s, event, expected, current, *, may_hold, writes=False):
    """A status nobody of ours wrote: recorded as the human's, and the project's rows of `card.changed` decide what it
    does (by default a move to the intent or a close asks the owner and holds the run's writes, any other move is
    taken as it is). Returns the status held, else None."""
    number = card_number(s)
    shut = closed(tracker, number)
    shown = "closed" if shut else current
    seen = sum(1 for h in s.get("history") or [] if str(h.get("event")).endswith(":human")) + 1
    change = Change(event, expected, current, shown, shut, f"status:{shown}:{seen}", may_hold, writes)
    journal = Journal(project, state_dir, tracker, s, change)
    row = reactions.match(rows_of(project), "card.changed", s.get("phase"), journal)
    if row is not None:
        reactions.run(row, journal)
    if not change.committed:
        commit(journal)             # a change no row acts on is recorded all the same
    return change.held


def is_human_change(context):
    """The predicate `human_change`: the journal judges a change of the card's status as made by a human."""
    return getattr(context, "change", None) is not None


def is_status(context, name):
    """The predicate `status_is(name)`: the card's status (`closed` for a closed card) is the project's status named
    `name` or called so; `intent` is any status of a card nobody works on yet."""
    change = getattr(context, "change", None)
    if change is not None:
        current, shut = change.current, change.shut
    else:
        tracker, number = getattr(context, "tracker", None), card_number(context.s)
        current = read(tracker, number) if tracker is not None else UNREAD
        shut = tracker is not None and closed(tracker, number)
        if current is UNREAD or current is NOREAD:
            current = None
    if name == "closed":
        return shut
    if name == "intent":
        return is_intent(context.project, current)
    wanted = config_event(context.project, name) or name
    return not shut and current is not None and str(current).casefold() == str(wanted).casefold()


def do_owner_item(context, reason):
    """The action `owner_item(reason)`: `stop_run` asks the owner about the human change under judgement,
    `no_intent` about a run that ended without a status to give back."""
    change = getattr(context, "change", None)
    if reason == "stop_run" and change is not None:
        open_item(context.project, context.state_dir, context.s, change.ident, "status_item_stop", status=change.shown)
    elif reason == "no_intent":
        open_item(context.project, context.state_dir, context.s, "status:no-intent", "status_item_no_intent")
    else:
        raise reactions.ReactionError(f"owner_item({reason}): not a reason of a row for this event (stop_run needs "
                                      "a human change, no_intent a run)")


def do_status(context, op):
    """The action `status(op)`. `recompute`: the run takes the card as it shows and the next event's status goes over
    it. `hold`: the run's writes wait until the owner's item is closed or the card moves again (the merge is never
    held: it recomputes). `write`: the event's status goes over the change. `restore_intent`: the run that ended gives
    its card the status of the claim back. The first three judge a human change, so only a row of `card.changed` has
    them."""
    if op == "restore_intent":
        from . import run_steps
        if context.s.get("phase") not in run_steps.ENDED:
            return UNCHANGED        # the run has not ended its card (a row may end the run after this action)
        tracker = getattr(context, "tracker", None)
        if tracker is None:
            raise reactions.ReactionError("status(restore_intent): no tracker for the project")
        return restore(context.project, context.state_dir, tracker, context.s, context.setter, context.permit)
    change = getattr(context, "change", None)
    if change is None:
        raise reactions.ReactionError(f"status({op}): there is no human change here to judge")
    if op == "hold" and change.may_hold:
        commit(context, status_held=change.shown, status_held_item=change.ident)
        change.held = change.shown
        return
    commit(context, **recomputed(change))
    if op == "write" and not change.writes:       # a check that writes nothing after it: the event's status goes now
        slug = config_event(context.project, change.event)
        if slug:
            write_status(context.project, context.state_dir, context.tracker, context.s, change.event, slug)


def settle_marker(project, state_dir, tracker, s, event, current, writes=False):
    """Decides what an interrupted write was, by what the tracker shows now. Returns the status held by a human
    change (see `human_change`), else None."""
    marker = s.get("status_write")
    if not marker:
        return None
    may_hold = event != MERGED
    event = marker.get("event") or event
    landed = current == marker["pending_status"] or (
        event == MERGED and current is None and closed(tracker, card_number(s)))      # a closed card shows no status
    if landed:
        record(state_dir, s, f"{event}:confirmed", marker["previous_status"], marker["pending_status"], SINGLEPANE,
               last_written_status=marker["pending_status"], status_write=None)
    elif current == marker["previous_status"]:
        record(state_dir, s, f"{event}:lost", current, current, SINGLEPANE, status_write=None)
    else:
        save(state_dir, s, status_write=None)
        return human_change(project, state_dir, tracker, s, event, marker["previous_status"], current,
                            may_hold=may_hold, writes=writes)
    return None


def hold_over(state_dir, tracker, s, current):
    """How a held run's hold ends: `decided` (the owner closed the item), `moved` (the card is no longer in the
    status that was held), or None while it stands."""
    held = s["status_held"]
    if not item_open(state_dir, s, s.get("status_held_item") or f"status:{held}"):
        return "decided"
    moved = not closed(tracker, card_number(s)) if held == "closed" else current != held
    return "moved" if moved else None


def expected_status(s):
    return s.get("last_written_status")


def changed(tracker, s, current):
    """Whether the card is not as the run left it: another status, or closed (unless the owner already answered for
    the close)."""
    return (expected_status(s) is not None and current != expected_status(s)) \
        or (not s.get("closed_ok") and wrote(s) and closed(tracker, card_number(s)))


def check(project, state_dir, tracker, s, event, current, writes=False):
    """What every write and the restore settle before they go on: an interrupted write, the hold of an earlier human
    change, a human change not seen yet. Returns the status held (the run writes nothing), else None."""
    merging = event == MERGED
    held = settle_marker(project, state_dir, tracker, s, event, current, writes)
    if held is None and s.get("status_held") and not merging:
        over = hold_over(state_dir, tracker, s, current)
        if over is None:
            return s["status_held"]
        shut = s["status_held"] == "closed"
        save(state_dir, s, status_held=None, status_held_item=None,
             **({"last_written_status": current, "closed_ok": shut} if over == "decided" else {}))
    if held is None and changed(tracker, s, current):
        held = human_change(project, state_dir, tracker, s, event, expected_status(s), current, may_hold=not merging,
                            writes=writes)
    return held


def write_status(project, state_dir, tracker, s, event, slug, setter=None):
    """Writes `slug` as the status of the run's card for `event`: the marker first, the write, then the read-back.
    `written`, `unchanged` (the card shows it already), `held` (a human moved the card to the intent or closed it;
    the owner is asked) or `deferred` (the card cannot be read now: nothing is written and the marker stays, so the
    interrupted write is judged by the next read). `setter(slug)` does the write when it is not `set_status`; its
    write is made even when the card shows `slug` already (it finishes what a stopped one left). A write that raises
    leaves the marker for the next call and raises."""
    number = card_number(s)
    current = read(tracker, number)
    if current is UNREAD:
        return SKIPPED if deleted(tracker, number) else DEFERRED
    if current is not NOREAD:
        if check(project, state_dir, tracker, s, event, current, writes=True) is not None:
            return HELD
        if current == slug and setter is None:
            if expected_status(s) != slug:
                save(state_dir, s, last_written_status=slug)
            return UNCHANGED
    return put(state_dir, tracker, s, event, slug, None if current is NOREAD else current, setter)


def put(state_dir, tracker, s, event, slug, previous, setter=None):
    """The journaled write itself."""
    number = card_number(s)
    save(state_dir, s, status_write={"pending_status": slug, "previous_status": previous, "event": event})
    (setter or (lambda status: tracker.set_status(number, status)))(slug)
    record(state_dir, s, event, previous, slug, SINGLEPANE, last_written_status=slug, status_write=None)
    after = read(tracker, number)
    gone = event == MERGED and after is None and closed(tracker, number)       # a card closed by its status shows none
    if after is not UNREAD and after is not NOREAD and after != slug and not gone:
        record(state_dir, s, f"{event}:race", slug, after, UNKNOWN)
    return WRITTEN


# -- the projection of a GitHub issue ---------------------------------------------------------------------------


class Projected:
    """The journal as `projection.apply` uses it: the run of a stored projection, its event, and the two things the
    projection asks of it (the write of the status, and the news that a human closed the card)."""

    def __init__(self, project, state_dir, tracker, s, event):
        self.project, self.state_dir, self.tracker, self.s, self.event = project, state_dir, tracker, s, event

    @classmethod
    def of(cls, project, state_dir, tracker, record, run=None):
        """None when the projection's run has no file (it is then written as it always was)."""
        from . import kanban_run
        try:
            s = run if run is not None and run.get("id") == record["run"] else kanban_run.load(state_dir, record["run"], project)
        except (kanban_run.KanbanError, OSError, ValueError):
            return None
        return cls(project, state_dir, tracker, s, record["event"])

    def write(self, slug):
        return write_status(self.project, self.state_dir, self.tracker, self.s, self.event, slug)

    def closed(self):
        current = read(self.tracker, card_number(self.s))
        if current is not UNREAD and current is not NOREAD and self.event != MERGED:
            check(self.project, self.state_dir, self.tracker, self.s, self.event, current)


# -- a write that is owed ---------------------------------------------------------------------------------------


def owe(state_dir, s, event, slug):
    """A terminal write that must land even when the tracker is down now: kept in the run until it is done."""
    if (s.get("status_owed") or {}).get("event") != event:
        save(state_dir, s, status_owed={"event": event, "slug": slug})


def owed_fields(project, event, slug):
    """The `status_owed` field to store in the same write as a terminal phase, so a stop between the two leaves the debt."""
    return {"status_owed": {"event": event, "slug": slug}} if slug else {}


def owed(s):
    return s.get("status_owed")


def paid(state_dir, s):
    if s.get("status_owed"):
        save(state_dir, s, status_owed=None)


# -- the end of a run -----------------------------------------------------------------------------------------


def wrote(s):
    return s.get("last_written_status") is not None or bool(s.get("status_write"))


def claims_card(project):
    """Whether a run of the project moves its card at its start: by the `started` event, or by the executor's claim of a
    local delivery."""
    return bool(config_event(project, "started")) or getattr(project, "delivery", None) == "local"


def ends_card(s):
    """Whether the run is the card's own: a sync or a fix run of an open pull request ends no card."""
    return (s.get("kind") or "card") == "card"


def owes_restore(project, s, ended):
    """Whether a run that ended without a merge still owes its card the status of the claim (or the owner a question
    about it): a run that never touched its card, one that has done it, and one that is not the card's own (a sync or
    a fix run of an open pull request) owe nothing."""
    if not ended or s.get("status_restored") or not ends_card(s):
        return False
    return wrote(s) or "intent_at_claim" not in s and claims_card(project)


def restore(project, state_dir, tracker, s, setter=None, permit=None):
    """A run that ends without a merge gives the card back its status of the claim, once. A run of before the journal
    has no intent: the status stays and the owner is asked. A card a human closed or moved to the intent stays too,
    until the owner has answered the question. `permit(status)` is the owner's gate for the write (`go`, `stop` or
    anything else to wait)."""
    if s.get("status_restored") or not ends_card(s):
        return UNCHANGED
    if "intent_at_claim" not in s:
        if not wrote(s) and not claims_card(project):
            return UNCHANGED
        record(state_dir, s, "restore:no_intent", s.get("last_written_status"), s.get("last_written_status"),
               SINGLEPANE, status_restored=True)
        do_owner_item(Journal(project, state_dir, tracker, s), "no_intent")
        return HELD
    if not wrote(s):
        save(state_dir, s, status_restored=True)
        return UNCHANGED
    number = card_number(s)
    current = read(tracker, number)
    if current is UNREAD:
        if not deleted(tracker, number):
            return DEFERRED
        save(state_dir, s, status_restored=True)             # a card that is gone has no status to give back
        return SKIPPED
    intent = s["intent_at_claim"]
    if current is not NOREAD:
        if check(project, state_dir, tracker, s, "restore", current) is not None:
            return HELD
        if (s.get("closed_ok") and closed(tracker, number)) or current == intent:
            save(state_dir, s, status_restored=True)             # at the intent already, or closed by a human the owner answered
            return UNCHANGED
    if intent is None:
        save(state_dir, s, status_restored=True)
        return UNCHANGED
    if permit is not None:          # the write of a card the owner's gate guards: asked before anything is stored
        verdict = permit(intent)
        if verdict == "stop":
            record(state_dir, s, "restore:refused", s.get("last_written_status"), s.get("last_written_status"), HUMAN,
                   status_restored=True)
            return UNCHANGED
        if verdict != "go":
            return HELD
    put(state_dir, tracker, s, "restored", intent, None if current is NOREAD else current, setter)
    save(state_dir, s, status_restored=True)
    return WRITTEN


# -- what `singlepane status` shows ---------------------------------------------------------------------------


def summary(state_dir):
    """One row per run whose status the humans touched or whose writes raced: `{run, changes, held}`."""
    from . import kanban_run
    rows = []
    try:
        files = kanban_run.run_files(state_dir)
    except OSError:
        return rows
    for path in files:
        try:
            s = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        changes = [h for h in s.get("history") or [] if h.get("by") in (HUMAN, UNKNOWN)]
        if changes or s.get("status_held"):
            rows.append({"run": s.get("id") or path.stem, "changes": changes, "held": s.get("status_held")})
    return rows


def lines(rows):
    out = []
    for row in rows:
        out.append(f"{row['run']}: card status" + (f" held at «{row['held']}» (asked the owner)" if row["held"] else ""))
        out += [f"  {h['at']} {h['event']} {h['before']} -> {h['after']} by {h['by']}" for h in row["changes"]]
    return out


reactions.bind_predicate("human_change", is_human_change)
reactions.bind_predicate("status_is", is_status)
reactions.bind_action("owner_item", do_owner_item)
reactions.bind_action("status", do_status)
