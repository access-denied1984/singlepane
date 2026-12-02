"""The guard of a public tracker: text bound for it is checked against the machine's private-name list first.

A project with `tracker_public = true` gets its tracker client wrapped in `Guarded` by `ports.tracker.build`, so
every adapter, plugin and import route that writes through a built client passes the same check. The list, its
path, its loading and the case-insensitive substring match are those of `deny_terms`. Before the first request:

- every string of a write's arguments (title, body, comment, label and status names, nested values) is checked;
- an absent, unreadable or empty list blocks every write, clean text included;
- a write whose adapter renders the outgoing body from the stored card (status change, claim, release, finish,
  settle, close, block) has the stored card's title and body read and checked first; a card that cannot be read
  blocks the write;
- a payload that is not text (bytes, a file) and a method the guard does not know are refused.

A refusal (`Blocked`, a `TrackerError`) names the field and the reason only: neither the text nor a term leaves
this module. The guard is local: a write made in the GitHub web UI or with another client is not seen by it.
"""
import os
import unicodedata

from . import deny_terms
from ..ports.tracker import TrackerError

READS = frozenset({
    "reachable", "access", "issue", "status", "open_cards", "labelled", "labels", "columns", "members", "container",
    "me", "relations", "blockers", "is_mine", "notifications", "url", "epics", "epic_cards", "plan_epic", "card",
    "tagged", "find_action", "planning_port", "checkpoint_dependencies", "checkpoint_blockers", "checkpoint"})
WRITES = frozenset({
    "create", "create_group", "edit", "rename", "close", "comment", "set_status", "block", "label", "claim",
    "release", "finish", "settle"})
# Writes whose adapter builds the outgoing body from the stored card: the card's number is the named argument.
RENDERED = {"set_status": ("number",), "claim": ("number",), "release": ("number",), "finish": ("number",),
            "settle": ("number",), "close": ("number",), "block": ("blocker", "blocked")}


class Blocked(TrackerError):
    """A write refused before it was sent. `fields` lists `(field, reason)`; the message has no text and no term."""

    def __init__(self, message, fields=()):
        super().__init__(message)
        self.fields = tuple(fields)


def squash(text):
    """The text as a reader sees it: compatibility forms folded, invisible format characters dropped, lowercased."""
    folded = unicodedata.normalize("NFKC", text)
    return "".join(c for c in folded if unicodedata.category(c) != "Cf").lower()


def terms(env=os.environ, home=None):
    """The terms of the machine's list, or `Blocked` when it is absent, unreadable or empty."""
    try:
        found = deny_terms.load(deny_terms.path(env, home))
    except (OSError, ValueError):
        raise Blocked("tracker_public: the private-name list is missing or unreadable, nothing is sent") from None
    if not found:
        raise Blocked("tracker_public: the private-name list is empty, nothing is sent")
    return found


def leaves(value, name):
    """`(field, text)` of every string in a payload; a payload that is not text raises `Blocked`."""
    if isinstance(value, str):
        yield name, value
    elif isinstance(value, (list, tuple, set, frozenset)):
        for index, inner in enumerate(value):
            yield from leaves(inner, f"{name}[{index}]")
    elif isinstance(value, dict):
        for index, (key, inner) in enumerate(value.items()):      # named by position: a key is input text
            yield from leaves(key, f"{name}.key[{index}]")
            yield from leaves(inner, f"{name}.value[{index}]")
    elif value is None or isinstance(value, (bool, int, float)):
        return
    else:
        raise Blocked(f"tracker_public: {name} is not text ({type(value).__name__}); "
                      "that path is not covered by the check, nothing is sent", [(name, "not text")])


def check(project, fields, env=os.environ, home=None):
    """Raises `Blocked` when a field of a public project matches a term or the list cannot be used.

    `fields` maps a field name to its text (or nested text). A private project passes without reading the list."""
    if not getattr(project, "tracker_public", False):
        return
    wanted = [squash(t) for t in terms(env, home)]
    bad = []
    for name, value in fields.items():
        for field, text in leaves(value, name):
            seen = squash(text)
            hit = next((i for i, t in enumerate(wanted, 1) if t in seen), None)
            if hit is not None:
                bad.append((field, f"matches term {hit} of the private-name list"))
    if bad:
        raise Blocked("tracker_public: refused before sending: " + "; ".join(f"{f} {why}" for f, why in bad), bad)


def stored(client, named, method):
    """The stored title and body of the cards a rendering write will resend, by field; unreadable ones block."""
    found = {}
    for key in RENDERED[method]:
        if key not in named:
            raise Blocked(f"tracker_public: {method} is called without {key}, so the text it sends cannot be "
                          "checked; it is not covered by the check, nothing is sent")
        try:
            card = client.issue(named[key])
        except Exception:
            raise Blocked(f"tracker_public: the stored card of {key} cannot be read, so the text {method} would "
                          "send cannot be checked, nothing is sent", [(f"stored {key}", "unreadable")]) from None
        if not isinstance(card, dict):
            raise Blocked(f"tracker_public: the stored card of {key} is not readable as text, nothing is sent",
                          [(f"stored {key}", "unreadable")])
        for field in ("title", "body"):
            found[f"stored {key} {field}"] = card.get(field) or ""
    return found


def arguments(function, args, kwargs):
    """The call's arguments by parameter name, or None when the signature does not take them."""
    import inspect
    try:
        bound = inspect.signature(function).bind(*args, **kwargs)
    except (TypeError, ValueError):
        return None
    return dict(bound.arguments)


class Guarded:
    """A tracker client whose writes are checked first; its reads and plain attributes pass through."""

    def __init__(self, client, project):
        self._client, self._project = client, project

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        member = getattr(self._client, name)
        if not callable(member) or name in READS:
            return member

        def refuse(why):
            raise Blocked(f"tracker_public: {name} is {why}; it is not covered by the check, nothing is sent")

        if name not in WRITES:
            return lambda *a, **k: refuse("not known to the guard")

        def guarded(*args, **kwargs):
            named = arguments(member, args, kwargs)
            if named is None:
                refuse("called with arguments the guard cannot read")
            if name in RENDERED:
                named = {**named, **stored(self._client, named, name)}
            check(self._project, named)
            return member(*args, **kwargs)
        return guarded


def wrap(project, client):
    """The client of a project as it must be used: guarded when the tracker is public."""
    return Guarded(client, project) if getattr(project, "tracker_public", False) else client


def publish_all(project, writes, client=None):
    """The bulk entry point: `writes` is a list of `(method, args)` or `(method, args, kwargs)` for the project's
    tracker. Every write is checked before the first is sent; a blocked one stops the whole batch. Returns the
    results in order."""
    from ..ports import tracker
    built = client if client is not None else tracker.build(project)
    inner = built._client if isinstance(built, Guarded) else built
    plan = []
    for index, write in enumerate(writes, 1):
        method, args, kwargs = write[0], write[1], (write[2] if len(write) > 2 else {})
        if getattr(project, "tracker_public", False):
            try:
                if method not in WRITES:
                    raise Blocked(f"tracker_public: {method} is not covered by the check, nothing is sent")
                named = arguments(getattr(inner, method), args, kwargs)
                if named is None:
                    raise Blocked(f"tracker_public: {method} is called with arguments the guard cannot read, "
                                  "nothing is sent")
                if method in RENDERED:
                    named = {**named, **stored(inner, named, method)}
                check(project, named)
            except Blocked as stopped:
                raise Blocked(f"write {index}: {stopped}", stopped.fields) from None
        plan.append((method, args, kwargs))
    return [getattr(built, method)(*args, **kwargs) for method, args, kwargs in plan]
