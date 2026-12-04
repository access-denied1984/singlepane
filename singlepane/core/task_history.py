"""The history of one card: its runs and attempts, in order, from exact records (`singlepane kanban history`).

Read-only. Three sources are joined, each by its own id and never by a profile or a title:

- the run files of the project (`<state dir>/kanban/<run>.json`): the card's run, and the fix and sync runs whose
  saved PR URL equals the card's PR URL (a PR number alone proves nothing, another repository has the same numbers);
- the board tasks those runs name (`tasks`, attempts, resets, QA records), read by task id through `hermes kanban
  show`; a task linked on the board to one of them joins only when its idempotency key names the same run, so a
  replaced run file does not lose the earlier tasks;
- the sessions: the `owner_admitted` event of one board run (`event.run_id`) and `metadata.worker_session_id` of that
  same run. Two different ids, or a disagreement, name no session.

The board's events carry no id of their own, so an event id is `board:<board>:<task>:run:<run>:<kind>:<n>` (`n`
counts the events of that kind in that run). What the harness saved without a time (the checks, the PR, the merge,
the QA verdicts) has `at` null and follows the board's events of the card. Free text of the board and of the checks
(summaries, reasons, output tails, evidence) never enters the result; only its length does.
"""
import json
import re
import subprocess
from datetime import datetime, timezone

from . import kanban_run, projection

BOARD = "default"                       # the board `hermes kanban` uses when no `--board` is given
BOARD_EVENTS = {"review_requested": "review.requested", "changes_requested": "review.returned",
                "completed": "board.completed", "blocked": "board.blocked"}
UNREADABLE = (OSError, subprocess.SubprocessError, ValueError, KeyError, kanban_run.KanbanError)
SHA = re.compile(r"[0-9a-f]{40}")
RELATED = ("fix", "sync")


def iso(epoch):
    try:
        return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if epoch else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def chars(text):
    return len(text) if isinstance(text, str) else None


def sha_of(value):
    return value if isinstance(value, str) and SHA.fullmatch(value) else None


def read_runs(state_dir):
    """`(records, unreadable)`: every run file as a schema 2 record in memory, the files that cannot be read."""
    records, unreadable = [], []
    for path in kanban_run.run_files(state_dir):
        try:
            records.append(kanban_run.upgrade(json.loads(path.read_text())))
        except (OSError, ValueError, AttributeError):
            unreadable.append(path.stem)
    return records, unreadable


def of_project(project, record):
    return record.get("project") in (None, project.name)


def pr_number_of(record):
    return projection.pr_number(projection.pr_url(record)) or record.get("pr_number")


def join_runs(project, card, records):
    """`(joined, excluded)`: the card's runs, then the fix and sync runs proved by the PR URL. A run that looks related
    (the card's PR number, or the card number) and is not proved is `excluded` with the reason."""
    mine = [r for r in records if of_project(project, r) and (r.get("kind") or "card") == "card" and r.get("card") == card]
    urls = {projection.pr_url(r) for r in mine if projection.pr_url(r)}
    numbers = {pr_number_of(r) for r in mine} - {None}
    joined = [(r, "card", "card_number") for r in mine]
    excluded = []
    for r in sorted((r for r in records if of_project(project, r) and r.get("kind") in RELATED), key=lambda r: r["id"]):
        url = projection.pr_url(r)
        if card != r.get("number") and r.get("pr_number") not in numbers:
            continue
        if not url:
            excluded.append({"run_id": r["id"], "reason": "pr_url_missing"})
        elif url not in urls:
            excluded.append({"run_id": r["id"], "reason": "pr_url_differs" if urls else "pr_url_unproved"})
        elif r.get("number") not in (None, card):
            excluded.append({"run_id": r["id"], "reason": "card_differs"})
        else:
            joined.append((r, r["kind"], "pr_url"))
    return joined, excluded


def task_sources(record):
    """`{board task: purpose}` named by the run's saved records, in the order they were saved."""
    found = {}
    qa = [*(record.get("qa_history") or []), record.get("qa") or {}]
    reset = [r.get("task") for r in (record.get("resets") or {}).values() if isinstance(r, dict)]
    for task in [*(record.get("tasks") or []), *(a.get("board_task") for a in record.get("attempts") or []), *reset]:
        if task:
            found.setdefault(task, "work")
    for entry in qa:
        if isinstance(entry, dict) and entry.get("task"):
            found[entry["task"]] = "qa"
    return found


def linked_to(record, shown):
    """Whether the key the board kept on `shown` was made for the run `record`."""
    key = (shown.get("task") or {}).get("idempotency_key") or ""
    own = f"harness:{record['id']}"
    return key == own or key.startswith(own + ":")


def session_ref(board_name, task, run_id, run, events):
    """The session of one board run, from that run's own records. Known only when every record names one id."""
    found = {e["payload"]["session_id"] for e in events if e.get("run_id") == run_id and e.get("kind") == "owner_admitted"
             and isinstance(e.get("payload"), dict) and e["payload"].get("session_id")}
    saved = (run.get("metadata") or {}).get("worker_session_id") if isinstance(run.get("metadata"), dict) else None
    if saved:
        found.add(saved)
    ids = sorted(found)
    status = "known" if len(ids) == 1 else "ambiguous" if ids else "missing"
    return {"board": board_name, "task": task, "run": run_id, "profile": run.get("profile"), "status": status,
            "id": ids[0] if status == "known" else None, "candidates": ids}


class Reader:
    """Reads the board once per task and turns a task's runs and events into history events."""

    def __init__(self, board_name):
        self.board_name = board_name
        self.incomplete = []

    def where(self, task, run_id=None):
        return f"board:{self.board_name}:{task}" + (f":run:{run_id}" if run_id is not None else "")

    def events(self, record, shown, purpose):
        task = shown["task"]["id"]
        attempts = {a.get("board_run"): a for a in record.get("attempts") or [] if a.get("board_run") is not None}
        runs = {r.get("id"): r for r in shown.get("runs") or []}
        out = []
        for run_id, run in runs.items():
            session = session_ref(self.board_name, task, run_id, run, shown.get("events") or [])
            if session["status"] != "known":
                self.incomplete.append({"source": self.where(task, run_id), "reason": f"session_{session['status']}"})
            saved = attempts.get(run_id) or {}
            details = {"profile": run.get("profile"), "status": run.get("status"), "outcome": run.get("outcome"),
                       "ended_at": iso(run.get("ended_at")), "purpose": purpose, "role": saved.get("role"),
                       "attempt": saved.get("attempt"), "summary_chars": chars(run.get("summary"))}
            out.append(self.make(record, task, run_id, "attempt", "attempt", 0, run.get("started_at"), details, session))
        counts = {}
        for e in shown.get("events") or []:
            kind = BOARD_EVENTS.get(e.get("kind"))
            if not kind:
                continue
            run_id = e.get("run_id")
            run = runs.get(run_id) or {}
            meta = run.get("metadata") if isinstance(run.get("metadata"), dict) else {}
            counts[(run_id, kind)] = counts.get((run_id, kind), 0) + 1
            payload = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            details = {"profile": run.get("profile"), "purpose": purpose}
            if kind == "board.completed":
                details["approved_commit"] = sha_of(meta.get("approved_commit")) or sha_of(payload.get("approved_commit"))
            elif kind == "review.requested":
                details["pr_text_chars"] = chars(meta.get("pr_text"))
            elif kind == "board.blocked":
                details["reason_chars"] = chars(payload.get("reason"))
            session = session_ref(self.board_name, task, run_id, run, shown.get("events") or []) if run else None
            out.append(self.make(record, task, run_id, kind, f"{kind}:{counts[(run_id, kind)]}", 1, e.get("created_at"),
                                 details, session, ordinal=counts[(run_id, kind)], event_kind=e.get("kind")))
        return out

    def make(self, record, task, run_id, kind, suffix, rank, epoch, details, session, ordinal=None, event_kind=None):
        run_part = "-" if run_id is None else run_id
        source = {"type": "board_run" if kind == "attempt" else "board_task_event", "board": self.board_name,
                  "task": task, "run": run_id}
        if event_kind:
            source.update(event=event_kind, ordinal=ordinal)
        return {"id": f"board:{self.board_name}:{task}:run:{run_part}:{suffix}", "kind": kind,
                "at": iso(epoch), "run": record["id"], "source": source, "evidence": dict(source), "details": details,
                "session": session, "_sort": (int(epoch or 0), rank)}


def state_events(record, relation):
    """What the run file saved without a time: the checks, the PR, the merge and the QA verdicts."""
    out = []

    def add(kind, suffix, source, details):
        out.append({"id": f"run:{record['id']}:{suffix}", "kind": kind, "at": None, "run": record["id"],
                    "source": {"type": "run_state", "run": record["id"], **source},
                    "evidence": {"type": "run_state", "run": record["id"], **source}, "details": details,
                    "session": None})

    for index, check in enumerate(record.get("verify") or []):
        add("verify.passed" if check.get("exit") == 0 else "verify.failed", f"verify:{index}",
            {"field": "verify", "index": index},
            {"sha": sha_of(check.get("sha")), "exit": check.get("exit"), "tail_chars": chars(check.get("tail"))})
    pr = record.get("pr") if isinstance(record.get("pr"), dict) else {}
    if relation == "card" and (pr.get("url") or pr.get("number")):
        add("delivery.pr_opened", "pr", {"field": "pr"},
            {"number": pr.get("number"), "head": sha_of(pr.get("head")), "url": pr.get("url")})
    if relation == "card" and (record.get("merged") or record.get("phase") == "MERGED"):
        add("delivery.merged", "merged", {"field": "merged"},
            {"sha": sha_of(record.get("merged")), "head": sha_of(record.get("merged_head"))})
    entries = [*(record.get("qa_history") or []), record.get("qa") or {}]
    for index, entry in enumerate(entries):
        verdict = entry.get("verdict") if isinstance(entry, dict) else None
        if isinstance(verdict, dict):
            add("qa.verdict", f"qa:{index}", {"field": "qa_history" if index < len(entries) - 1 else "qa", "index": index},
                {"task": entry.get("task"), "outcome": verdict.get("outcome"), "sha": sha_of(verdict.get("sha")),
                 "stage": verdict.get("stage")})
    return out


def history(project, state_dir, card, *, board=None, board_name=BOARD):
    """The ordered history of `card` of `project`: `{card, project, board, complete, incomplete, runs, excluded, tasks,
    state, events}`. `board(ids)` returns the board tasks as `hermes kanban show --json` gives them (the default);
    nothing is written."""
    board = board or kanban_run.board_tasks
    records, unreadable = read_runs(state_dir)
    joined, excluded = join_runs(project, card, records)
    reader = Reader(board_name)
    incomplete = [{"source": f"run_state:{name}", "reason": "unreadable"} for name in unreadable]
    if not joined:
        incomplete.append({"source": f"run_state:{project.name}:{card}", "reason": "missing"})
    wanted = {}                         # task -> (run record, purpose, joined by)
    for record, _, _ in joined:
        for task, purpose in task_sources(record).items():
            wanted.setdefault(task, (record, purpose, "run_state"))
    shown = {}

    def read(ids):
        ids = [i for i in ids if i not in shown]
        try:
            shown.update({s["task"]["id"]: s for s in board(ids)} if ids else {})
        except UNREADABLE:
            pass
    read(list(wanted))
    for task in wanted:
        if task not in shown:
            incomplete.append({"source": reader.where(task), "reason": "unreadable"})
    while True:                         # a replaced run file lost earlier tasks: the board's links bring back those it proves
        linked = [t for s in list(shown.values()) for t in [*(s.get("parents") or []), *(s.get("children") or [])]
                  if t not in wanted and t not in {x["task"] for x in excluded if "task" in x}]
        read(linked)
        added = False
        for task in dict.fromkeys(linked):
            if task not in shown:
                continue
            owner = next((r for r, _, _ in joined if linked_to(r, shown[task])), None)
            if owner:
                wanted[task] = (owner, "work", "board_link")
                added = True
            else:
                excluded.append({"source": reader.where(task), "task": task, "reason": "link_not_proved"})
        if not added:
            break
    events = []
    for task, (record, purpose, _) in wanted.items():
        if task in shown:
            events += reader.events(record, shown[task], purpose)
    events.sort(key=lambda e: (e["_sort"], e["id"]))
    rounds = 0
    for e in events:
        if e["kind"] == "review.returned":
            rounds += 1
            e["details"]["round"] = rounds
        del e["_sort"]
    for record, rel, _ in joined:
        events += state_events(record, rel)
    cards = [r for r, rel, _ in joined if rel == "card"]
    last = cards[-1] if cards else {}
    last_task = shown.get((last.get("tasks") or [None])[-1]) or {}
    board_done = (last_task.get("task") or {}).get("status") == "done"
    checks = last.get("verify") or []
    verified = bool(last.get("verified"))
    return {"card": card, "project": project.name, "board": board_name,
            "complete": not (incomplete + reader.incomplete), "incomplete": incomplete + reader.incomplete,
            "runs": [{"run_id": r["id"], "relation": rel, "joined_by": by} for r, rel, by in joined],
            "excluded": [{k: v for k, v in x.items() if k != "task"} for x in excluded],
            "tasks": [{"task": t, "run": r["id"], "purpose": p, "joined_by": by} for t, (r, p, by) in wanted.items()],
            "state": {"board_done": board_done, "verified": verified,
                      "verify_failed_after_board": board_done and not verified and bool(checks) and checks[-1].get("exit") != 0,
                      "pr_opened": any(e["kind"] == "delivery.pr_opened" for e in events),
                      "merged": any(e["kind"] == "delivery.merged" for e in events)},
            "events": events}
