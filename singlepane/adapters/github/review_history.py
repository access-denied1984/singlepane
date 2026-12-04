"""The history of one colleague PR, read from the attempt records `colleague_reviews` keeps (`history.json`).

Read-only. A record is one registered draft: it names the canonical repository, PR, reviewed head, attempt id, the
session that registered it (absent when the launcher did not set one: never guessed) and the state it reached. The
file keeps the last state of an attempt with its update time, so an attempt is shown as two events: the registration
and, once it left `pending`, its outcome. Free text of the record (author, title, summary, error) is untrusted and
is returned as written; the view layer escapes and caps it.
"""
import json
from pathlib import Path

from ...core.task_history import iso, sha_of
from . import colleague_reviews

OUTCOMES = {"superseded", "stale_head", "declined", "unreadable", "refused", "accepted", "disabled"}


def question_id(pr, sha):
    """The id of the owner's question about this draft: the key `approvals.gate` pins for it."""
    return f"harness:post_review:{pr}@{sha}"


def read(history_file):
    """`(records, reason)`: the records of the file, or `None` and why they are not there."""
    path = Path(history_file)
    if not path.exists():
        return None, "missing"
    try:
        records = json.loads(path.read_text())
    except (OSError, ValueError):
        return None, "unreadable"
    if not isinstance(records, list):
        return None, "unreadable"
    return [r for r in records if isinstance(r, dict)], None


def session_of(record):
    origin = record.get("origin")
    session = origin.get("session_id") if isinstance(origin, dict) else None
    if isinstance(session, str) and session:
        return {"status": "known", "id": session, "profile": None, "candidates": [session]}
    return {"status": "missing", "id": None, "profile": None, "candidates": []}


def events_of(record):
    attempt = str(record.get("attempt"))
    base = {"type": "review_history", "attempt": attempt, "pr": record.get("pr"), "sha": record.get("sha")}
    question = question_id(record.get("pr"), record.get("sha"))
    session = session_of(record)
    registered = {"id": f"review:{attempt}:registered", "kind": "review.registered", "at": iso(record.get("registered_at")),
                  "run": None, "source": dict(base), "evidence": dict(base), "question": question, "session": session,
                  "details": {"sha": sha_of(record.get("sha")) or record.get("sha"), "author": record.get("author"),
                              "title": record.get("title"), "summary": record.get("summary")},
                  "_sort": (float(record.get("registered_at") or 0), 0)}
    out = [registered]
    state = record.get("state")
    if state in OUTCOMES:
        details = {"state": state, "confirmed": bool(record.get("confirmed")) if state == "accepted" else None,
                   "review_id": record.get("review_id"), "superseded_by": record.get("superseded_by"),
                   "found_head": sha_of(record.get("found_head")), "error": record.get("error")}
        out.append({"id": f"review:{attempt}:{state}", "kind": f"review.{state}", "at": iso(record.get("updated_at")),
                    "run": None, "source": dict(base), "evidence": dict(base), "question": question, "session": None,
                    "details": {k: v for k, v in details.items() if v is not None},
                    "_sort": (float(record.get("updated_at") or 0), 1)})
    return out


def history(project, pr, history_file):
    """`{subject, complete, incomplete, attempts, events}` for the PR `pr` of the project's repository, or `None` when
    the file has records but none of this PR (a wrong subject). A missing or unreadable file is an incomplete source."""
    records, reason = read(history_file)
    source = f"review_history:{Path(history_file).name}"
    if records is None:
        return {"incomplete": [{"source": source, "reason": reason}], "attempts": [], "events": []}
    repo = colleague_reviews.canonical(project.repo)
    mine = [r for r in records if r.get("repo") == repo and r.get("pr") == pr]
    if not mine:
        return None
    events = [e for r in mine for e in events_of(r)]
    events.sort(key=lambda e: (e["_sort"], e["id"]))
    for e in events:
        del e["_sort"]
    incomplete = [{"source": f"review:{r.get('attempt')}", "reason": "session_missing"} for r in mine
                  if session_of(r)["status"] == "missing"]
    return {"incomplete": incomplete, "events": events,
            "attempts": [{"attempt": r.get("attempt"), "sha": r.get("sha"), "state": r.get("state")} for r in mine]}
