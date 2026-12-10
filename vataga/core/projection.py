"""The events of a pull-request delivery, projected onto the status of a GitHub issue.

A run of a `delivery = "pr"` project emits `started`, `fix`, `published`, `pr_open` and `merged`; the project's
`statuses` (config.status_event) names the status each one moves its issue to, and an event with no entry moves
nothing. The issue's own status stays the only status. What this module keeps is the latest intent per issue
(`<state dir>/projections/<number>.json`), not a second status:

- a newer event replaces the stored projection, so an approval that arrives for an older one finds nothing to
  write and cannot move the issue back;
- every projection asks `approvals.tracker_move` (`gate`) before its write: `auto` goes at once, `ask` waits for
  the owner's Yes on a question tied to project, run, event and verified head, and a No or a pending question
  writes nothing;
- a write that fails or has an unknown effect leaves the projection `pending` with a diagnostic; the next pass
  reads the issue as it is, and writes only what is still missing;
- the terminal status (`done`) is written only for a merge verified by `verified_merge` (the exact PR, into the
  target), selects the status once in native mode (GitHub closes the issue) and in labels mode writes the label
  and then closes, two checked writes of the same projection.

The PR names its issue by plain number (`mention`); a closing keyword would close the issue outside this gate,
so the PR text never keeps one. Assignment is never written here. Only the transitions of this delivery are
projected; reconciling the tracker with Git is another job.
"""
import json
import re
from pathlib import Path

from . import alarms, status_journal
from ..settings import config

TRACKERS = ("github",)      # the trackers whose issues this module moves; the others keep `kanban_run.move` as it was
ACTION = "tracker_move"
TERMINAL = "done"
PENDING, DONE, REFUSED, SKIPPED = "pending", "done", "refused", "skipped"
# GitHub's closing keywords before an issue reference: `#7`, `owner/repo#7`, `GH-7` or the issue's URL
CLOSING = re.compile(r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(?=\s*:?\s+(?:[\w.-]+/[\w.-]+#\d|#\d|GH-\d|"
                     r"https?://[^\s)]*/issues/\d))", re.IGNORECASE)


def applies(project):
    return project.tracker in TRACKERS


def folder(state_dir):
    return Path(state_dir) / "projections"


def load(state_dir, number):
    path = folder(state_dir) / f"{number}.json"
    return json.loads(path.read_text()) if path.exists() else None


def save(state_dir, record):
    path = folder(state_dir) / f"{record['issue']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2))
    tmp.replace(path)


def propose(project, state_dir, s, event, *, number=None, head=None, verified=False):
    """The projection of `event` of run `s`, stored as the latest one of its issue (it replaces the older one, however
    far that got); None when the project maps no status to the event."""
    status, number = config.status_event(project.statuses, event), number or s.get("number")
    if not status or number is None:
        return None
    old = load(state_dir, number)
    record = {"issue": int(number), "seq": (old["seq"] + 1) if old else 1, "run": s["id"], "event": event,
              "status": status, "head": head, "verified": bool(verified), "state": PENDING, "attempts": 0,
              "diagnostic": None}
    save(state_dir, record)
    return record


def subject(project, record):
    """What the owner's answer is tied to: project, run, event and the verified head (`-` when there is none)."""
    return f"{project.name}/{record['run']}/{record['event']}@{(record['head'] or '-')[:12]}"


def pr_number(url):
    found = re.search(r"/pull/(\d+)", url or "") or re.search(r"(\d+)/?$", url or "")
    return int(found.group(1)) if found else None


def pr_url(run):
    """The URL of a run's PR: `pr` is `{number, head, url}` (run schema 2), a bare URL in a schema 1 file."""
    pr = run.get("pr")
    return pr.get("url") if isinstance(pr, dict) else pr


def verified_merge(info, s, targets):
    """Whether `info` (the PR as the forge shows it now) is the run's own PR, merged into a final target with a head
    the forge names. A merge into another PR's branch is an intermediate one of a stack: it closes nothing."""
    return (info.get("state") == "MERGED" and bool(info.get("headRefOid")) and pr_number(pr_url(s)) is not None
            and info.get("number") == pr_number(pr_url(s)) and info.get("baseRefName") in {t for t in targets if t})


def final_target(s):
    """The branch the run's work is meant to reach, as against the base its PR has now: a fix run of a stacked PR
    has the parent's branch as its base, and keeps what the run it fixes aimed at in `final_target` (None when that
    run is unknown)."""
    return s.get("final_target") if s.get("kind") in ("fix", "sync") else s.get("target")


def mention(text):
    """`text` without a closing keyword before an issue reference (`Fixes #7` -> `Refs #7`): GitHub would link and
    close the issue when the PR merges, outside the gate."""
    return CLOSING.sub("Refs", text)


class UnconfirmedClose(Exception):
    """The issue is closed, but not shown to be closed as completed; read again before the next try."""


def apply(tracker, record, journal=None):
    """Writes what the issue still lacks. Returns the state it ends in; a failure raises with `.step` named. With a
    `journal` (status_journal.Projected) the status goes through the run's journal: a human change is told from ours
    and the write is journaled, and a card the run's writes are held on (or that cannot be read now) stays pending."""
    number, status = record["issue"], record["status"]
    step = "read"
    try:
        issue = tracker.issue(number)
        if issue.get("state") == "closed":
            reason = issue.get("state_reason")
            if status != TERMINAL:
                if journal is not None:
                    journal.closed()            # a human closed the card the run works on: the owner is asked
                return SKIPPED                  # a late move never reopens
            if reason == "completed":
                return DONE
            if reason is None:
                raise UnconfirmedClose(f"#{number} is closed with no reason read; only a close as completed confirms "
                                       "the terminal status")
            return SKIPPED                      # closed as not planned or a duplicate: not this projection's close
        step = "status"
        if journal is not None:
            outcome = journal.write(status)
            if outcome == status_journal.SKIPPED:
                return SKIPPED                  # the tracker confirmed the card deleted: nothing to move
            if outcome in (status_journal.HELD, status_journal.DEFERRED):
                return PENDING
        elif tracker.status(number) != status:
            tracker.set_status(number, status)
        if status == TERMINAL:
            step = "close"
            after = tracker.issue(number)
            if after.get("state") != "closed":
                tracker.close(number)
            elif after.get("state_reason") != "completed":
                raise UnconfirmedClose(f"#{number} is closed, but not read as closed as completed")
    except Exception as error:
        error.step = step
        raise
    return DONE


def failed(project, state_dir, record, error):
    record.update(attempts=record["attempts"] + 1, state=PENDING,
                  diagnostic=f"{error.step} of #{record['issue']} failed ({type(error).__name__}: {error}); "
                             f"the issue is read again before the next try")
    save(state_dir, record)
    alarms.report(f"{project.name}: {record['event']} of {record['run']} not projected onto #{record['issue']}: "
                  f"{record['diagnostic']}")
    return PENDING


def process(project, state_dir, tracker, number, gate, run=None):
    """One step of the issue's stored projection: ask `tracker_move`, then write. Returns its state; `pending`
    means it waits for an answer, a gate or a retry. `run` is the run's record when the caller holds it (the journal
    writes into that one), else it is read from its file."""
    record = load(state_dir, number)
    if record is None or record["state"] != PENDING:
        return record and record["state"]
    if record["status"] == TERMINAL and not record["verified"]:
        record.update(state=SKIPPED, diagnostic="the merge of the exact PR into the target is not verified")
        save(state_dir, record)
        return SKIPPED
    if gate is None:
        return PENDING
    try:
        link = tracker.url(number)
    except Exception:
        link = None
    verdict = gate(project.name, ACTION, subject(project, record),
                   title=f"Move #{number} to {record['status']}?",
                   question=f"{record['run']}: {record['event']} moves #{number} to «{record['status']}»"
                            + (" and closes it" if record["status"] == TERMINAL else "")
                            + f" (head {(record['head'] or '-')[:12]}). Yes writes it.", link=link)
    current = load(state_dir, number)
    if current is None or current["seq"] != record["seq"]:
        return PENDING                      # a newer event replaced this one while it was asked
    if verdict == "stop":
        record["state"] = REFUSED
        save(state_dir, record)
        return REFUSED
    if verdict != "go":
        return PENDING
    try:
        record["state"] = apply(tracker, record, status_journal.Projected.of(project, state_dir, tracker, record, run))
    except Exception as error:
        return failed(project, state_dir, record, error)
    record["diagnostic"] = None
    save(state_dir, record)
    return record["state"]


def resume(project, state_dir, tracker, gate):
    """Every stored projection that is still pending (waiting for an answer or for a retry), one step each; the
    states it ended in."""
    out = []
    for path in sorted(folder(state_dir).glob("*.json")):
        record = json.loads(path.read_text())
        if record["state"] == PENDING:
            out.append(process(project, state_dir, tracker, record["issue"], gate))
    return out
