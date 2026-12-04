"""The items of a run: how agents close and confirm them and what stops a gate (docs/items.md §4, §5).

A run's subjects are `run:<id>` and, with a pull request, `pr:<number>` (`item_collection.subjects`). The worker
closes every open item with evidence or a reason, the reviewer confirms each close a profile made, and a gate
(`enforce` for card and sync runs, `fix_blockers` for a fix run's publish, `merge_blockers` for the merge offer)
refuses while an item is open, closed without confirmation, waiting for the owner, or its subject is unreadable.
"""
import json
from uuid import uuid4

from . import alarms, item_collection, language
from .items import Store, now, profile

ITEMS_OPEN = "ITEMS_OPEN"
ACTION_DONE = ("performed", "skipped")


# -- what an entry says -------------------------------------------------------------------------------------


def settled(question):
    """A question is settled when `owner_question` has any answer, or `refusal`/`action` has `yes` or `no`."""
    answer = question.get("answer")
    if answer is None:
        return False
    if question.get("kind") in ("refusal", "action"):
        return answer["text"].strip().lower() in ("yes", "no")
    return True


def in_progress(item, attached=None):
    """An item with a confirmed action that has no outcome yet: the harness performs or retries it on its next pass,
    nobody needs to be asked or sent back. `attached` limits it to the actions attached (or not) to a verdict."""
    return any(a.get("confirmed") and a["state"] not in ACTION_DONE and (attached is None or bool(a.get("attached")) == attached)
               for a in item.get("actions", []))


def unsettled(item, kinds=None):
    return [q for q in item.get("waiting", []) if not settled(q) and (kinds is None or q["kind"] in kinds)]


def read_all(store, subjects):
    """`{subject: data}` of the subjects that have a record."""
    out = {}
    for subject in subjects:
        try:
            out[subject] = store.read(subject)
        except KeyError:
            continue
    return out


def last_by_id(entries):
    """The dict entries of a handoff by id, a repeated id counting by its last entry; the rest is not an entry."""
    found = {}
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            found[entry["id"]] = entry
    return found


def text_of(entry, key):
    value = entry.get(key)
    return value.strip() if isinstance(value, str) else ""


def close(store, subjects, entries, by, requested=(), ignore=()):
    """Applies the worker's `ItemClose` entries (§4) to the items of `subjects`; returns the problems that send the
    run back to the worker: an open item without an entry, an unknown id, `done` without evidence, `not_doing`
    without a reason. The valid entries close their items anyway. `ignore` lists item ids the caller handles itself."""
    data = read_all(store, subjects)
    where = {item["id"]: subject for subject, record in data.items() for item in record["items"]}
    listed = last_by_id(entries)
    problems = [f"entry for an unknown item: {ident}" for ident in listed if ident not in where]
    for ident, entry in listed.items():
        if ident not in where:
            continue
        status = entry.get("status")
        if status == "action":
            requests = entry.get("actions")
            requests = requests if isinstance(requests, list) else []
            if not requests and ident not in requested:
                problems.append(f"{ident}: action without actions")
                continue
            item = next(i for i in data[where[ident]]["items"] if i["id"] == ident)
            if item["status"] == "open" and requests:
                from . import action_run
                action_run.register(store, where[ident], ident, requests)
            continue
        if status == "done":
            detail = text_of(entry, "evidence")
            if not detail:
                problems.append(f"{ident}: done without evidence")
                continue
        elif status == "not_doing":
            detail = text_of(entry, "reason")
            if not detail:
                problems.append(f"{ident}: not_doing without a reason")
                continue
        else:
            problems.append(f"{ident}: status must be done, not_doing or action (got {status!r})")
            continue
        item = next(i for i in data[where[ident]]["items"] if i["id"] == ident)
        if item["status"] == "open":
            store.mark(where[ident], ident, status, detail, by)
    for record in data.values():
        for item in record["items"]:
            if item["status"] == "open" and item["id"] not in listed and item["id"] not in ignore \
                    and not unsettled(item):
                problems.append(f"{item['id']}: open item without an entry")
    return problems


def ask(item, kind, question, action_index=None, action_key=None):
    """A new question is always a new entry with a new `qid` and no answer; an `action` question carries the index
    and the key of the action it asks about, so an answer never counts for another action."""
    item["waiting"].append({"qid": uuid4().hex, "kind": kind, "action_index": action_index, "action_key": action_key,
                            "question": question, "asked_at": now(), "answer": None})


def confirm(store, subjects, entries, refusals="reviewer"):
    """Applies the reviewer's `{id, confirmed, why}` entries: a close a profile made without a `confirmed: true`
    entry is reopened. With `refusals == "owner"` a confirmed refusal gets a `refusal` question and closes only on
    `yes`. Returns the errors (an unknown id is ignored and listed)."""
    listed = last_by_id(entries)
    known = {item["id"] for record in read_all(store, subjects).values() for item in record["items"]}
    confirmations = {ident: entry.get("confirmed") is True for ident, entry in listed.items()}
    for subject in subjects:
        try:
            store.read(subject)
        except KeyError:
            continue
        store.review(subject, confirmations)
        if refusals == "owner":
            with store.locked(subject):
                data = store.read(subject)
                for item in data["items"]:
                    if (item["status"] == "not_doing" and profile(item["by"]) and item.get("confirmed") is True
                            and not any(q["kind"] == "refusal" for q in item["waiting"])):
                        ask(item, "refusal", item.get("reason") or "")
                store.write(subject, data)
    return [f"unknown item in the reviewer's entries: {ident}" for ident in listed if ident not in known]


# -- what stops a gate --------------------------------------------------------------------------------------


def blockers(store, subjects, ignore=()):
    """`{open, unconfirmed, waiting, unreadable, acting}` of the subjects: an open item (`acting`: one whose actions the
    harness still performs),  an item a profile closed that the
    reviewer has not confirmed, an item with a question the owner has not settled, a subject that could not be
    read. `ignore` lists item ids the caller handles itself."""
    found = {"open": [], "unconfirmed": [], "waiting": [], "unreadable": [], "acting": []}
    for subject, data in read_all(store, subjects).items():
        if data.get("unreadable"):
            found["unreadable"].append(subject)
        for item in data["items"]:
            if item["id"] in ignore:
                continue
            if item["status"] == "open":
                found["acting" if in_progress(item) else "open"].append(item)
            elif profile(item["by"]) and item.get("confirmed") is not True:
                found["unconfirmed"].append(item)
            if unsettled(item, None if item["status"] == "open" else ("refusal",)):
                found["waiting"].append(item)       # a question left on a closed item is stale, but a refusal awaits his yes
    return found


def clear(found):
    return not any(found.values())


def latest_refusal(item):
    return next((q for q in reversed(item.get("waiting", [])) if q["kind"] == "refusal"), None)


def ask_refusals(store, s, disagree):
    """A fix run whose refusals the owner accepts: each disagreeing item gets a `refusal` question, unless one waits
    or was answered `yes` already. The item stays open until the owner says `yes`."""
    for ident in disagree:
        source = next(i for i in s["items"] if i["id"] == ident)
        with store.locked(source["subject"]):
            data = store.read(source["subject"])
            item = next(i for i in data["items"] if i["id"] == ident)
            question = latest_refusal(item)
            if question is None or (settled(question) and question["answer"]["text"].strip().lower() == "no"):
                ask(item, "refusal", item.get("text", ""))
                store.write(source["subject"], data)


def fix_blockers(store, s, disagree=(), acting=(), replying=(), unperformed=True):
    """What stops the publish of a fix run: its own items are closed by the publish itself, so an item the run
    holds is a blocker only when its text changed since the reviewer saw it, or when it is a refusal (`disagree`)
    the owner has not accepted, or one whose reply (`replying`) waits for the owner's yes or, with `unperformed`, is not performed yet;
    every other item is a blocker as for any run."""
    snapshot = {i["id"]: i for i in s.get("items", [])}
    subjects = item_collection.subjects(s)
    found = blockers(store, subjects, ignore=snapshot)
    for data in read_all(store, subjects).values():
        for item in data["items"]:
            before = snapshot.get(item["id"])
            if before is None or item["status"] != "open":
                continue        # closed by somebody else (the owner, a resolved thread): nothing left to publish
            question = latest_refusal(item) if item["id"] in disagree else None
            if item["text_sha"] != before["text_sha"]:
                found["open"].append(item)
            elif item["id"] in replying and (unsettled(item) or (unperformed and in_progress(item, attached=True))):
                found["waiting" if unsettled(item) else "acting"].append(item)  # the reply is not published before it
            elif item["id"] in acting:
                found["waiting" if unsettled(item) else "acting" if in_progress(item) else "open"].append(item)
            elif item["id"] in disagree:
                if question is None or (settled(question) and question["answer"]["text"].strip().lower() == "no"):
                    found["open"].append(item)
                elif not settled(question):
                    found["waiting"].append(item)
    return found


def replying_items(assessment):
    """The ids of the assessment's items whose reply is a `pr_reply` action (the project asks before replying)."""
    return [e["item"] for e in assessment if isinstance(e.get("reply"), str) and e["reply"]
            and e.get("verdict") in ("fixed", "fixed_differently", "disagree")]


def items_of(store, subjects):
    return [i for data in read_all(store, subjects).values() for i in data["items"] if i["status"] == "open"]


# -- the brief -----------------------------------------------------------------------------------------------


def shape_lines(s):
    """The two metadata shapes of §4, for every brief that can carry items."""
    reviewer = ("- Reviewer: for every item the worker closed, check that the evidence shows the item's current text is "
                "done and complete, and complete with `metadata={\"items\": [{\"id\": \"<item id>\", \"confirmed\": "
                "true|false, \"why\": \"<what you checked>\"}]}`; an item with no entry counts as not confirmed and "
                "is reopened.")
    if s.get("kind") == "fix":
        return ["- Every open item of this run gets one entry of the assessment with `evidence` (the commit, file:line "
                "or URL that proves it), a `why` for a disagreement. An item that asks for something other than a code "
                "change gets the verdict `action` with `actions`: `[{\"name\": \"tracker_task|tracker_comment|pr_reply\", "
                "\"params\": {...}}]`; the harness performs them after the review.", reviewer]
    return ["- Items: an item of this run (an `Owner decision:` comment on its board task) is closed in your handoff: "
            "`kanban_request_review(..., metadata={\"items\": [{\"id\": \"<item id>\", \"status\": \"done\", "
            "\"evidence\": \"<commit, file:line, URL>\"}, {\"id\": \"<item id>\", \"status\": \"not_doing\", "
            "\"reason\": \"<why>\"}]})`, one entry for every open item listed on your task. An item that asks for "
            "something other than a code change: `{\"id\": \"<item id>\", \"status\": \"action\", \"actions\": "
            "[{\"name\": \"tracker_task|tracker_comment|pr_reply\", \"params\": {...}}]}`; the harness performs the "
            "actions after the review.", reviewer]


def item_lines(items):
    out = []
    for item in items:
        out.append(f"### {item['id']} — {item['source']} by {item['author']} ({item['ref']}) text_sha={item['text_sha']}")
        out.append(item["text"].strip())
        for question in item.get("waiting", []):
            if question.get("answer"):
                out.append(f"Question: {question['question']}\nOwner's answer: {question['answer']['text']}")
        out.append("")
    return out


# -- refusing a gate -----------------------------------------------------------------------------------------


def open_task(project, state_dir, s, found, problems, note=""):
    """The board task `<ref> open items` for the worker, and the phase `ITEMS_OPEN`."""
    from . import kanban_run
    listed = items_of(Store(state_dir), item_collection.subjects(s))
    for item in found["unconfirmed"]:
        if item not in listed:
            listed.append(item)
    body = [f"The harness found items of this run that are not closed. Worktree {s['worktree']} (branch {s['branch']}).",
            "", *kanban_run.roles(project, s), "## Open items", *item_lines(listed)]
    if problems:
        body += ["## Problems with your last handoff", *[f"- {p}" for p in problems], ""]
    if note:
        body += [note, ""]
    if s.get("kind") == "fix":
        body += [f"Write the assessment to {s['assessment']}: one entry per open item above ("
                 "`{\"item\": \"<id>\", \"verdict\": \"fixed|fixed_differently|disagree|owner|action\", \"why\": \"...\", "
                 "\"reply\": null, \"evidence\": null, \"actions\": []}`), commit what changed, "
                 f"then call kanban_request_review with reviewer \"{s['reviewer']}\". Never push.", ""]
    else:
        body += ["Close each open item above in your handoff, then commit what changed and "
                 f"call kanban_request_review with reviewer \"{s['reviewer']}\". Never push.", ""]
    body += kanban_run.approval_lines(project)
    body += shape_lines(s)
    s["item_tasks"] = s.get("item_tasks", 0) + 1
    created = json.loads(kanban_run.kanban(
        "create", f"{s['ref']} open items", "--body", "\n".join(body), "--assignee", s["worker"], "--workspace",
        f"dir:{s['worktree']}", "--parent", s["tasks"][-1], "--completion-contract", "local-only", "--max-runtime", "1h",
        "--max-retries", str(project.workflow.limits.board.max_retries), "--idempotency-key",
        f"harness:{s['id']}:items{s['item_tasks']}", "--json"))
    s["tasks"].append(created["id"])
    s["phase"] = ITEMS_OPEN
    s.pop("awaiting", None)


def last_note(shown):
    for run in reversed((shown or {}).get("runs", [])):
        if run.get("outcome") == "review_requested" and run.get("summary"):
            return run["summary"]
    return ""


def to_owner(state_dir, s, notify, found, why, **owed):
    """The run goes to the owner in one write: `owed` (the fields the hand-over settles, such as a cleared
    `route_start` or the `step`) is stored together with the phase, so an interruption never leaves one without
    the other."""
    from . import kanban_run
    held = {key: value for key, value in s.items() if key != "awaiting"}
    kanban_run.write(state_dir, held, phase="WAITING_OWNER", items_waiting=True, error=why, **owed)
    s.clear()
    s.update(held)
    names = ", ".join(sorted({i["id"] for i in found["waiting"]}))
    notify(language.say("item_gate_question", ref=s["ref"], title=s["title"], names=names))
    return s["phase"]


def refuse(project, state_dir, s, notify, found, problems=(), shown=None):
    """The gate's refusal. Returns the phase the run is in, or None when nothing stops it. Never counts as a verify
    fix (§5): a board task `<ref> open items` goes to the worker; the same open set `max_item_returns` times in a row
    goes to the owner; a waiting item sends the run to the owner at once; an unreadable subject only stops the run
    (the reading alarms once)."""
    from . import kanban_run
    if clear(found) and not problems:
        if s.get("item_returns") or s.get("items_unreadable"):
            s.pop("item_returns", None)
            s.pop("items_unreadable", None)
            kanban_run.write(state_dir, s)
        return None
    if found["waiting"]:
        return to_owner(state_dir, s, notify, found, "items wait for the owner")
    if found["unreadable"] and not (found["open"] or found["unconfirmed"] or problems):
        if s.get("items_unreadable") != found["unreadable"]:
            s["items_unreadable"] = list(found["unreadable"])
            kanban_run.write(state_dir, s)
            alarms.report(f"{s['id']}: items of {', '.join(found['unreadable'])} unreadable, the run stays")
        return s["phase"]
    if found.get("acting") and not (found["open"] or found["unconfirmed"] or problems):
        s.update(phase="WAITING_OWNER", items_waiting=True, error="actions are retried on the next pass")
        s.pop("awaiting", None)     # no worker task and no return counted: the next tick performs or retries them
        kanban_run.write(state_dir, s)
        return s["phase"]
    store = Store(state_dir)
    ids = sorted({i["id"] for i in found["open"] + found["unconfirmed"]}) + sorted(problems)
    before = s.get("item_returns") or {}
    count = before["n"] + 1 if before.get("ids") == ids else 1
    s["item_returns"] = {"ids": ids, "n": count}
    if count >= project.items["max_item_returns"]:
        note = last_note(shown) or "no handoff note"
        stuck = found["open"] + found["unconfirmed"]
        for item in stuck:
            with store.locked(item["subject"]):
                data = store.read(item["subject"])
                target = next(i for i in data["items"] if i["id"] == item["id"])
                ask(target, "owner_question", f"returned {count} times: {note}")
                store.write(item["subject"], data)
        return to_owner(state_dir, s, notify, {**found, "waiting": stuck}, f"items returned {count} times")
    open_task(project, state_dir, s, found, list(problems))
    kanban_run.write(state_dir, s)
    return s["phase"]


def entries_of(shown):
    """`(worker entries, reviewer entries)` of a board task's runs: the worker's `kanban_request_review` metadata of
    every round (the last entry of an id counts) and the last `kanban_complete` metadata of the reviewer. Metadata
    that is not the shape counts as no entries."""
    worker, reviewer = [], []
    for run in (shown or {}).get("runs", []):
        metadata = run.get("metadata")
        entries = metadata.get("items") if isinstance(metadata, dict) else None
        entries = entries if isinstance(entries, list) else []
        if run.get("outcome") == "review_requested":
            worker += entries
        elif run.get("outcome") == "completed":
            reviewer = entries
    return worker, reviewer


def requests_of(shown):
    """The `{item, name, params}` requests of the worker's handoffs (`metadata.actions`), every round."""
    found = []
    for run in (shown or {}).get("runs", []):
        metadata = run.get("metadata")
        listed = metadata.get("actions") if isinstance(metadata, dict) and run.get("outcome") == "review_requested" else None
        found += [r for r in listed if isinstance(r, dict)] if isinstance(listed, list) else []
    return found


def register_requests(store, subjects, requests):
    """Records the handoff-level action requests on their items; returns the problems (an unknown item)."""
    from . import action_run
    where = {item["id"]: subject for subject, record in read_all(store, subjects).items() for item in record["items"]}
    grouped, problems = {}, []
    for request in requests:
        if request.get("item") not in where:
            problems.append(f"action request for an unknown item: {request.get('item')}")
        else:
            grouped.setdefault(request["item"], []).append(request)
    for ident, listed in grouped.items():
        item = next(i for i in store.read(where[ident])["items"] if i["id"] == ident)
        if item["status"] == "open":
            action_run.register(store, where[ident], ident, listed)
    return problems


def enforce(project, state_dir, s, notify, shown=None):
    """The gate of a card or sync run, before anything is merged or pushed: re-collects the run's subjects, applies
    what the worker and the reviewer said in the done board task `shown`, and refuses past an open item. Returns the
    phase to stop with, or None to go on."""
    from . import action_run, kanban_run
    store = Store(state_dir)
    subjects = item_collection.subjects(s)
    kanban_run.recollect(project, state_dir, s)
    problems = []
    if shown is not None:
        worker, reviewer = entries_of(shown)
        requests = requests_of(shown)
        problems = close(store, subjects, worker, s["worker"], {r.get("item") for r in requests},
                         ignore=event_items(store, subjects))
        problems += register_requests(store, subjects, requests)
        confirm(store, subjects, reviewer, refusals=project.items["refusal_accepted_by"])
        action_run.review(store, subjects, {ident: entry.get("confirmed") is True for ident, entry in last_by_id(reviewer).items()})
        action_run.step(project, store, subjects)
    return refuse(project, state_dir, s, notify, blockers(store, subjects, ignore=event_items(store, subjects)),
                  problems, shown)


def event_items(store, subjects):
    """Ids of the items an event given up left for the owner. They ask for a retry of that event, which is the very
    delivery this gate guards, so they do not stop it; the retry closes them."""
    return [item["id"] for data in read_all(store, subjects).values() for item in data["items"]
            if item.get("source") == "event" and item["status"] == "open"]


def merge_blockers(project, state_dir, s):
    """For the merge offer of a PR: re-collects and returns the blockers of the PR's subjects."""
    from . import kanban_run
    kanban_run.recollect(project, state_dir, s)
    return blockers(Store(state_dir), item_collection.subjects(s))


def resume(project, state_dir, s, notify):
    """A run in `WAITING_OWNER` for its items: once every waiting item is answered, the next pass makes the worker
    task with the answers (as `ITEMS_OPEN`) and the run goes on; with nothing left open it goes back to its delivery.
    Returns the new phase or None when the run still waits."""
    from . import action_run, kanban_run
    store = Store(state_dir)
    kanban_run.recollect(project, state_dir, s)
    action_run.step(project, store, item_collection.subjects(s), hold_attached=s.get("kind") == "fix")
    if s.get("kind") == "fix":
        disagree = [e["item"] for e in s.get("verified_assessment", []) if e.get("verdict") == "disagree"
                    and project.items["refusal_accepted_by"] == "owner"]
        acting = [e["item"] for e in s.get("verified_assessment", []) if e.get("verdict") == "action"]
        found = fix_blockers(store, s, disagree, acting, replying_items(s.get("verified_assessment", [])), unperformed=False)
    else:
        found = blockers(store, item_collection.subjects(s))
    if found["waiting"] or found["unreadable"]:
        return None
    if found.get("acting") and not (found["open"] or found["unconfirmed"]):
        return None         # the pass above performed or retried what it could; the next tick goes on
    due = s.get("after_merge") if (s.get("after_merge") or {}).get("owner") else None
    if found["open"] or found["unconfirmed"]:
        if due:     # the owner's answer is work on the target: its delivery merges again and the roles start over
            kanban_run.drop_after_merge(project, state_dir, s)
        open_task(project, state_dir, s, found, [], "The owner answered the questions above.")
    elif due:       # nothing is left to do about the result: the run is merged again and its list goes on
        s.update(phase="MERGED", after_merge={**{k: v for k, v in due.items() if k != "owner"}, "index": due["index"] + 1})
    elif s.get("kind") == "fix":
        s.update(phase="WAITING_DECISION", awaiting="publish_fixes")
    else:
        s.update(phase="RUNNING")
    for key in ("items_waiting", "error", "item_returns", "items_unreadable"):
        s.pop(key, None)
    kanban_run.write(state_dir, s)
    return s["phase"]
