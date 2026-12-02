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

A human change is read from the tracker as a difference from the status the run expects. A move to the intent
(`ready`, `idea`, To Do) or a close asks the owner "stop run X?" (an item `status:<status>`) and holds the run's
status writes until the item is closed or the card is moved again: the run never stops itself. A move to another
execution status is recorded and the status of the next event is written back over it.

Known limit K1 (docs/events.md): the tracker has no conditional write, so a change between our read and our write is
overwritten; the read-back after the write shows it in the history as `unknown`.
"""
import json

from . import alarms, items, language
from .language import say

INTENT = ("ready", "idea", "to do", "todo")         # the statuses of a card nobody works on yet, as the owner left it
MERGED = "merged"
HUMAN, SINGLEPANE, UNKNOWN = "human", "singlepane", "unknown"
UNREAD = object()                                   # the tracker could not tell the status of the card
WRITTEN, UNCHANGED, HELD = "written", "unchanged", "held"


def read(tracker, number):
    """The status the tracker shows now (None when the card has none), `UNREAD` when it cannot be read."""
    reader = getattr(tracker, "status", None)
    if reader is None:
        return UNREAD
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


def claim(state_dir, s, tracker):
    """Stores the status the card has now as the run's intent; the first claim of a run is the only one."""
    if "intent_at_claim" in s:
        return
    status = read(tracker, card_number(s))
    if status is not UNREAD:
        save(state_dir, s, intent_at_claim=status)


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


def human_change(project, state_dir, tracker, s, event, expected, current, *, may_hold):
    """A status nobody of ours wrote: recorded as the human's. A move to the intent or a close holds the run's
    writes and asks the owner; returns the status held, else None."""
    number = card_number(s)
    shut = closed(tracker, number)
    shown = "closed" if shut else current
    hold = may_hold and (shut or is_intent(project, current))
    record(state_dir, s, f"{event}:human", expected, shown, HUMAN,
           **({"status_held": shown} if hold else {}))
    if hold:
        open_item(project, state_dir, s, f"status:{shown}", "status_item_stop", status=shown)
        return shown
    return None


def settle_marker(project, state_dir, tracker, s, event, current):
    """Decides what an interrupted write was, by what the tracker shows now. Returns the status held by a human
    change (see `human_change`), else None."""
    marker = s.get("status_write")
    if not marker:
        return None
    may_hold = event != MERGED
    event = marker.get("event") or event
    if current == marker["pending_status"]:
        record(state_dir, s, f"{event}:confirmed", marker["previous_status"], current, SINGLEPANE,
               last_written_status=current, status_write=None)
    elif current == marker["previous_status"]:
        record(state_dir, s, f"{event}:lost", current, current, SINGLEPANE, status_write=None)
    else:
        save(state_dir, s, status_write=None)
        return human_change(project, state_dir, tracker, s, event, marker["previous_status"], current,
                            may_hold=may_hold)
    return None


def hold_over(state_dir, tracker, s, current):
    """How a held run's hold ends: `decided` (the owner closed the item), `moved` (the card is no longer in the
    status that was held), or None while it stands."""
    held = s["status_held"]
    if not item_open(state_dir, s, f"status:{held}"):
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


def write_status(project, state_dir, tracker, s, event, slug):
    """Writes `slug` as the status of the run's card for `event`: the marker first, the write, then the read-back.
    `written`, `unchanged` (the card shows it already) or `held` (a human moved the card to the intent or closed it;
    the owner is asked). A write that raises leaves the marker for the next call and raises."""
    number = card_number(s)
    current = read(tracker, number)
    if current is not UNREAD:
        merging = event == MERGED
        held = settle_marker(project, state_dir, tracker, s, event, current)
        if held is None and s.get("status_held") and not merging:
            over = hold_over(state_dir, tracker, s, current)
            if over is None:
                return HELD
            save(state_dir, s, status_held=None,
                 **({"last_written_status": current, "closed_ok": s["status_held"] == "closed"}
                    if over == "decided" else {}))
        if held is None and not merging and changed(tracker, s, current):
            held = human_change(project, state_dir, tracker, s, event, expected_status(s), current,
                                may_hold=not merging)
        if held is not None:
            return HELD
        if current == slug:
            if expected_status(s) != slug:
                save(state_dir, s, last_written_status=slug)
            return UNCHANGED
    return put(state_dir, tracker, s, event, slug, None if current is UNREAD else current)


def put(state_dir, tracker, s, event, slug, previous):
    """The journaled write itself."""
    number = card_number(s)
    save(state_dir, s, status_write={"pending_status": slug, "previous_status": previous, "event": event})
    tracker.set_status(number, slug)
    record(state_dir, s, event, previous, slug, SINGLEPANE, last_written_status=slug, status_write=None)
    after = read(tracker, number)
    if after is not UNREAD and after != slug:
        record(state_dir, s, f"{event}:race", slug, after, UNKNOWN)
    return WRITTEN


# -- the end of a run -----------------------------------------------------------------------------------------


def wrote(s):
    return s.get("last_written_status") is not None or bool(s.get("status_write"))


def restore(project, state_dir, tracker, s):
    """A run that ends without a merge gives the card back its status of the claim, once. A run of before the journal
    has no intent: the status stays and the owner is asked. A card a human closed or moved to the intent stays too."""
    if s.get("status_restored") or not wrote(s):
        return UNCHANGED
    number = card_number(s)
    current = read(tracker, number)
    if "intent_at_claim" not in s:
        record(state_dir, s, "restore:no_intent", s.get("last_written_status"), s.get("last_written_status"), SINGLEPANE,
               status_restored=True)
        open_item(project, state_dir, s, "status:no-intent", "status_item_no_intent")
        return HELD
    if current is UNREAD:
        return UNCHANGED
    held = settle_marker(project, state_dir, tracker, s, "restore", current)
    if held is None and s.get("status_held"):
        held = s["status_held"]
    if held is None and changed(tracker, s, current):
        held = human_change(project, state_dir, tracker, s, "restore", expected_status(s), current, may_hold=True)
    intent = s["intent_at_claim"]
    if held is not None or current == intent or intent is None:
        save(state_dir, s, status_restored=True)
        return HELD if held is not None else UNCHANGED
    put(state_dir, tracker, s, "restored", intent, current)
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
