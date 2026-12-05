"""The JSON shapes of the HTTP API (C2): built by hand from the engine's own values, never by `asdict`.

No import of the daemon: it imports the API. `Row` and `Item` are read by their fields.
"""
from urllib.parse import unquote


def parse_ref(text):
    """`<repository>#<n>`, as sent in a query (still URL-encoded, or already decoded) -> (repository, n); ValueError when it is none."""
    if "#" not in text:
        text = unquote(text)
    repository, _, number = text.rpartition("#")
    if not repository or not number.isdigit():
        raise ValueError(f"{text!r} is not <repository>#<number>")
    return repository, int(number)


def null(value):
    return None if value in ("", "none", None) else value


def task(row):
    return {"ref": row.reference, "title": row.title, "step": row.step, "state": row.state, "since": null(row.since),
            "last_output": null(row.last_output), "pr": null(row.pr)}


def item(found, qid):
    return {"qid": qid, "ref": found.reference, "title": found.title, "step": found.step, "options": list(found.options),
            "pr": null(found.pr), "output": null(found.output), "head": null(found.head)}


def detail(engine, number, entries, step=None, pr=None):
    """The task's page: its tracker facts and the whole journal, closed tasks included; `step`/`pr` are the caller's reads."""
    found = engine.tracker.task(number)
    closed = found.state == "closed"
    return {"ref": f"{engine.repository}#{number}", "title": found.title, "closed": closed, "pr": null(pr),
            "step": None if closed else step, "history": [{**entry, "index": index} for index, entry in enumerate(entries)]}


def queue(loaded, rows):
    return {"mode": loaded.value("queue.mode"), "parallel": loaded.value("queue.parallel"),
            "order": [row.reference for row in rows], "tasks": [task(row) for row in rows]}


def items(state, engine_of):
    """The `ItemJson`s of every open question of a task under `state` (`engine_of(repository)`: its engine, None to skip)."""
    from . import inbox         # the inbox imports run, which is no business of the shapes above
    from .journal import Journal
    out = []
    for found in inbox.listing(state, engine_of):
        if found.number == 0:       # the daemon's own notice: no task to answer
            continue
        repository = found.reference.rpartition("#")[0]
        qid = inbox.qid_of(found.reference, Journal(repository, found.number, state).read())
        if qid:
            out.append(item(found, qid))
    return out
