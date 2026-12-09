"""The JSON shapes of the HTTP API (C2): built by hand from the engine's own values, never by `asdict`.

No import of the daemon: it imports the API. `Row` and `Item` are read by their fields.
"""
from urllib.parse import unquote

from . import refs


def parse_ref(loaded, text):
    """`Ref.text()` as sent in a query (still URL-encoded, or already decoded) -> `Ref`; ValueError when it is none."""
    if "#" not in text:
        text = unquote(text)
    return refs.parse(loaded, text)


def number_of(loaded, ref):
    """The `number` of an object about `ref` (C2): its int id when its workflow has no prefix (a task), else None."""
    return int(ref.id) if loaded.workflow_value(ref.repository, ref.workflow, "prefix") == "" else None


def null(value):
    return None if value in ("", "none", None) else value


def task(row):
    return {"ref": row.reference, "title": row.title, "step": row.step, "state": row.state, "since": null(row.since),
            "last_output": null(row.last_output), "pr": null(row.pr),
            "workflow": row.workflow, "id": row.id, "number": row.number,
            "epic": row.epic, "position": row.position, "kind": row.kind}


def question(asked):
    """A role's structured question (`inbox.Question`) as JSON; None when the item holds none."""
    if asked is None:
        return None
    return {"text": asked.text, "done": list(asked.done), "not_done": list(asked.not_done),
            "options": [{"id": o.id, "label": o.label, "detail": o.detail, "recommended": o.recommended} for o in asked.options]}


def choices(found):
    """The owner's choices of an item (C4): a role's options first (`a:<id>`), or the options of an ask that is no question
    (`c:<n>`, answered with `action` and `text`), then the engine's options and actions (`e:<option>`)."""
    agent = [{"key": f"a:{o.id}", "label": o.label, "recommended": o.recommended} for o in (found.question.options if found.question else ())]
    agent += [{"key": c.key, "label": c.label, "detail": c.detail, "recommended": c.recommended, "action": c.action, "text": c.text}
              for c in found.custom]
    return agent + [{"key": f"e:{option}", "label": option, "recommended": found.question is None and option == found.recommended}
                    for option in found.options]


def item(found, qid):
    return {"qid": qid, "kind": found.kind, "choices": choices(found), "ref": found.reference, "title": found.title, "step": found.step, "options": list(found.options),
            "pr": null(found.pr), "output": null(found.output), "head": null(found.head),
            "workflow": found.workflow, "id": found.id, "number": found.number,
            "question": question(found.question), "recommended": found.recommended,
            "reason": found.reason}


def detail(engine, ref, entries, step=None, pr=None, facts=None):
    """The reference's page: its facts and the whole journal, closed ones included; `step`/`pr`/`facts` are the caller's reads."""
    from . import run       # run is no business of the shapes above
    found = facts or run.read(engine, ref, entries)
    closed = found.closed
    return {"ref": ref.text(), "workflow": ref.workflow, "id": ref.id, "number": number_of(engine.loaded, ref), "title": found.title, "closed": closed, "pr": null(pr),
            "step": None if closed else step, "history": [{**entry, "index": index} for index, entry in enumerate(entries)]}


def queue(loaded, rows, picked=None):
    """`picked`: `take.report`; none given: nothing is said of the take."""
    return {"mode": loaded.value("queue.mode"), "parallel": loaded.value("queue.parallel"),
            "order": [row.reference for row in rows], "tasks": [task(row) for row in rows], **(picked or {"take": {}, "not_in_order": [], "unresolved": []})}


def items(state, engine_of, read=None):
    """The `ItemJson`s of every open question of a task under `state` (`engine_of(repository)`: its engine, None to skip;
    `read(reference)`: its stored `Entry`, so that nothing is read from the host)."""
    from . import inbox         # the inbox imports run, which is no business of the shapes above
    from .journal import Journal
    out = []
    for found in inbox.listing(state, engine_of, read):
        repository = found.reference.rpartition("#")[0]
        qid = inbox.qid_of(found.reference, Journal(repository, found.reference.rpartition("#")[2], state).listed())
        if qid:
            out.append(item(found, qid))
    return out
