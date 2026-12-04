"""The read-only history of one subject, one page at a time (`singlepane history task|review`).

A subject is a card of a project (`task`) or a PR of a project's repository (`review`). The project must be one of the
machine's projects; a review subject is only the PRs of that project's own repository. Nothing is written, no message
is sent and no model is called: the sources are the run files, the board's `show`, and the review history file.

Paging: events keep the order of their history. A cursor is opaque and names the position after the last event of the
page together with a digest of the ids before it, so a history that changed before that position (an event inserted
or removed) answers `stale_cursor` instead of silently skipping or repeating events; events appended after it are
simply the next pages.

Focus: an event may carry a `question` id (the owner question it belongs to). `question=<id>` returns the events of
exactly that question, the page starting at the first of them; an id no event carries answers `question_not_found`.

Text: everything that is not an id is cleaned of control and format characters and capped, so a page is safe to print
and to show; the view escapes it again as text.
"""
import base64
import hashlib
import json
import unicodedata

from . import task_history
from ..adapters.github import review_history

KINDS = ("task", "review")
DEFAULT_LIMIT, MAX_LIMIT, TEXT_CAP = 50, 200, 2000
KEEP = "\n\t"


class ViewError(Exception):
    def __init__(self, code, detail=None):
        super().__init__(code)
        self.code, self.detail = code, detail


def clean(text):
    """`text` without control and format characters (escape sequences, bidi overrides), capped."""
    kept = "".join(c for c in text if c in KEEP or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn"))
    return kept if len(kept) <= TEXT_CAP else kept[:TEXT_CAP] + "…"


def sanitize(value):
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, dict):
        return {k: sanitize(v) for k, v in value.items()}
    return value


def digest(ids):
    return hashlib.sha256("\0".join(ids).encode()).hexdigest()[:16]


def encode(ids, position):
    raw = json.dumps({"n": position, "d": digest(ids[:position])})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode(cursor):
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        position, seen = data["n"], data["d"]
        if not (isinstance(position, int) and position >= 0 and isinstance(seen, str)):
            raise ValueError(cursor)
        return position, seen
    except (ValueError, KeyError, TypeError):
        raise ViewError("bad_cursor") from None


def checked_limit(limit):
    if limit is None:
        return DEFAULT_LIMIT
    if not (isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= MAX_LIMIT):
        raise ViewError("bad_limit", f"a whole number from 1 to {MAX_LIMIT}")
    return limit


def questions_of(events):
    """Mark the owner questions of a task: a block of the board is one, named by its event id."""
    for e in events:
        if e["kind"] == "board.blocked" and "question" not in e:
            e["question"] = e["id"]
    return events


def page(events, *, after=None, limit=None, question=None):
    """`(shown, next cursor or None, focus or None)` of the ordered `events`."""
    limit = checked_limit(limit)
    ids = [e["id"] for e in events]
    start, focus = 0, None
    if after is not None:
        start, seen = decode(after)
        if start > len(ids) or digest(ids[:start]) != seen:
            raise ViewError("stale_cursor")
    if question is not None:
        hits = [i for i, e in enumerate(events) if e.get("question") == question]
        if not hits:
            raise ViewError("question_not_found")
        if after is None:
            start = hits[0]
        focus = {"question": question, "events": [ids[i] for i in hits]}
    shown = events[start:start + limit]
    end = start + len(shown)
    return shown, (encode(ids, end) if end < len(ids) else None), focus


def build(kind, project, ref, *, state_dir, review_file, board=None):
    """The whole ordered history of the subject, or a `ViewError` for a subject that is not there."""
    if kind == "task":
        result = task_history.history(project, state_dir, ref, board=board)
        if not result["runs"] and not any(i["reason"] == "unreadable" for i in result["incomplete"]):
            raise ViewError("unknown_subject")
        questions_of(result["events"])
        return result
    found = review_history.history(project, ref, review_file)
    if found is None:
        raise ViewError("unknown_subject")
    return {"card": None, "project": project.name, "complete": not found["incomplete"], **found}


def show(kind, project, ref, *, state_dir, review_file, board=None, after=None, limit=None, question=None):
    """One page of the history of `ref` as the CLI and the plugin API answer it: `{ok: true, ...}`, or
    `{ok: false, error, detail}` for a subject, cursor, limit or question that is not valid."""
    try:
        if kind not in KINDS:
            raise ViewError("unknown_kind", f"one of {', '.join(KINDS)}")
        whole = build(kind, project, ref, state_dir=state_dir, review_file=review_file, board=board)
        shown, following, focus = page(whole["events"], after=after, limit=limit, question=question)
    except ViewError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    rest = {k: v for k, v in whole.items() if k != "events"}
    return sanitize({"ok": True, "kind": kind, "subject": {"project": project.name, "ref": ref}, **rest,
                     "total": len(whole["events"]), "events": shown, "next": following, "focus": focus})
