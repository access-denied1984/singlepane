"""The lifecycle of an item's actions (docs/items.md §8).

`register` records an agent's requests on an item (a bad request becomes a question); `step` advances every open item
with actions by one pass: the project's mode decides (`auto` performs, `ask` waits for the owner's `yes`, `off` skips),
`performing` is recorded before `perform`, a pass that finds `performing` asks `find` first, a failure is retried once
per pass up to `max_action_retries` and then asked about, and the item closes when every action has an outcome.
"""
import json

from . import actions
from .item_gate import ask, settled, unsettled
from .items import Store, now
from .language import say

DONE = ("performed", "skipped")


def edit(store, subject, ident, change):
    """Applies `change(item)` to the item under the subject's lock and writes it; returns what `change` returns."""
    with store.locked(subject):
        data = store.read(subject)
        item = next(i for i in data["items"] if i["id"] == ident)
        out = change(item)
        store.write(subject, data)
        return out


def note(item, text):
    item["history"].append(dict(at=now(), **{"from": item["status"], "to": item["status"], "by": "action", "note": text}))


def register(store, subject, ident, requests, confirmed=False, attached=False):
    """Records the valid `{name, params}` requests as pending actions of the item, a repeated one once. An unknown
    action or params that fail the schema give the item a new `owner_question` with the request. An action is
    performed only once the reviewer confirmed the request (`review`). An `attached` action belongs to a verdict
    that closes the item itself: it is performed but never closes the item. Returns the problems found."""
    problems = []

    def change(item):
        sha = item["text_sha"][:12]
        item["actions"] = [a for a in item["actions"] if f":{sha}:" in a["key"]]
        item["waiting"] = [q for q in item["waiting"] if q["kind"] != "action" or settled(q)
                           or q.get("action_key") in {a["key"] for a in item["actions"]}]
        for request in requests if isinstance(requests, list) else [requests]:
            why = actions.problem(request)
            if why is None and request["name"] == "pr_reply" and request["params"]["item"] != ident:
                why = "pr_reply must answer the item it is requested on"
            if why is not None:
                problems.append(why)
                ask(item, "owner_question", say("action_invalid", request=json.dumps(request, ensure_ascii=False, default=str), why=why))
                continue
            if any(a["name"] == request["name"] and a["params"] == request["params"] for a in item["actions"]):
                continue
            item["actions"].append(dict(name=request["name"], params=request["params"], state="pending", result=None,
                                        errors=0, confirmed=confirmed, attached=attached,
                                        key=actions.key_of(item, request["name"], len(item["actions"]))))
    edit(store, subject, ident, change)
    return problems


def review(store, subjects, confirmations):
    """The reviewer's verdict on the requests (`{item id: confirmed}`): the unconfirmed actions of an item are
    confirmed with a `true` entry and withdrawn otherwise (a missing entry counts as `false`)."""
    for subject in subjects:
        try:
            data = store.read(subject)
        except KeyError:
            continue
        for found in data["items"]:
            if found["status"] != "open" or not any(not a["confirmed"] for a in found.get("actions", [])):
                continue

            def change(item, yes=confirmations.get(found["id"]) is True):
                for action in item["actions"]:
                    if not action["confirmed"]:
                        action["confirmed"] = yes
                if not yes:
                    note(item, "action request not confirmed by the reviewer")
                    item["actions"] = [a for a in item["actions"] if a["confirmed"]]
            edit(store, subject, found["id"], change)


def skip(item, action, why):
    action.update(state="skipped", reason=why)
    note(item, f"action {action['name']} skipped: {why}")


def prepare(project, index, item, hold_attached=False):
    """Under the lock: what to do with action `index`: None (nothing now) or `perform` / `find`."""
    action = item["actions"][index]
    if action.get("halted"):
        question = next(q for q in item["waiting"] if q["qid"] == action["halted"])
        if not settled(question):
            return None
        action.pop("halted")
        action["errors"] = 0
    mode = project.actions.get(action["name"], actions.ACTIONS[action["name"]]["default_mode"])
    if mode == "off":
        skip(item, action, str(say("action_off", name=action["name"])))
        return None
    if mode == "ask":
        question = next((q for q in reversed(item["waiting"]) if q["kind"] == "action" and q.get("action_key") == action["key"]), None)
        if question is None:
            ask(item, "action", say("action_ask", name=action["name"],
                                    params=json.dumps(action["params"], ensure_ascii=False)), index, action["key"])
            return None
        if not settled(question):
            return None
        if question["answer"]["text"].strip().lower() == "no":
            skip(item, action, str(say("action_declined", name=action["name"])))
            return None
    if hold_attached and action.get("attached"):
        return None         # the consent is given; the publish the action rides on has not been allowed yet
    if action["state"] == "pending":
        action["state"] = "performing"
        return "perform"
    return "find"


def failed(project, item, action, error):
    action["errors"] += 1
    action["error"] = str(error)
    note(item, f"action {action['name']} failed: {error}")
    if action["errors"] >= project.items["max_action_retries"]:
        ask(item, "owner_question", say("action_failed", name=action["name"], count=action["errors"], error=str(error)))
        action["halted"] = item["waiting"][-1]["qid"]


def attempt(project, store, subject, ident, index, how):
    snapshot, item = edit(store, subject, ident, lambda item: (json.loads(json.dumps(item["actions"][index])),
                                                                json.loads(json.dumps(item))))
    entry = actions.ACTIONS[snapshot["name"]]
    result, error = None, None
    try:
        params = snapshot["params"]
        if "context" in entry:
            params = {**params, **entry["context"](project, item)}
        if how == "find":
            result = entry["find"](project, snapshot["key"], params)
        if result is None:
            result = entry["perform"](project, params, snapshot["key"])
    except Exception as exc:        # a failed find or perform is retried on the next pass; a failed find never performs
        error = exc

    def record(item):
        action = item["actions"][index]
        if error is not None:
            failed(project, item, action, error)
        else:
            action.update(state="performed", result=result["result"], error=None)
            note(item, f"action {action['name']} performed: {result['result']}")
    edit(store, subject, ident, record)


def close(store, subject, ident):
    """Closes the item once every action has an outcome (§8): all performed → done; otherwise not_doing, listing
    what was performed with its results and what was not."""
    item = next(i for i in store.read(subject)["items"] if i["id"] == ident)
    if (item["status"] != "open" or not item["actions"] or unsettled(item, ("owner_question",))
            or any(a.get("attached") for a in item["actions"])
            or any(a["state"] not in DONE or not a["confirmed"] for a in item["actions"])):
        return
    done = [a for a in item["actions"] if a["state"] == "performed"]
    off = [a for a in item["actions"] if a["state"] == "skipped"]
    by = "action:" + ",".join(sorted({a["name"] for a in item["actions"]}))
    listing = lambda rows: "; ".join(f"{a['name']}: {a['result']}" for a in rows)
    if not off:
        store.mark(subject, ident, "done", listing(done), by)
    else:
        store.mark(subject, ident, "not_doing", str(say("action_outcome", done=listing(done) or "—",
                                                       off="; ".join(f"{a['name']} ({a['reason']})" for a in off))), by)


def drop_stale(item):
    """Under the lock: removes the actions recorded for an older text of the item; their consent does not carry over."""
    sha = item["text_sha"][:12]
    item["actions"] = [a for a in item["actions"] if f":{sha}:" in a["key"]]


def step(project, store, subjects, hold_attached=False):
    """One pass over the open items of `subjects` that have actions: each action is advanced at most once. With
    `hold_attached` an action attached to a verdict is asked about but not performed (its publish is not allowed yet)."""
    for subject in subjects:
        try:
            data = store.read(subject)
        except KeyError:
            continue
        for found in data["items"]:
            if found["status"] != "open" or not found.get("actions"):
                continue
            ident = found["id"]
            edit(store, subject, ident, drop_stale)
            found = next(i for i in store.read(subject)["items"] if i["id"] == ident)
            for index in range(len(found["actions"])):
                if found["actions"][index]["state"] in DONE or not found["actions"][index]["confirmed"]:
                    continue
                how = edit(store, subject, ident, lambda item, i=index: prepare(project, i, item, hold_attached))
                if how:
                    attempt(project, store, subject, ident, index, how)
            close(store, subject, ident)
