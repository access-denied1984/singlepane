"""The event inbox (Annex E of issue #23): triggers append events, a dispatcher handles each one under the lock of
its key, so one run is handled by one dispatcher at a time and only for its own events.

Files, all under `<state dir>/events/` (the locks under `<state dir>/locks/`):

- `inbox.jsonl`: append-only, one event per line, written under `.append.lock` with fsync. A line that is no event
  (a writer died in the middle of it) is moved to `inbox.rejected` and reported once; the lines after it are kept.
- `done/<sha256(id)>`: the processed marker, written after the handler returned (its content is the time).
- `retry.json`: `{id: {attempts, next_at, error, given_up}}` of the events whose handler failed.
- `index.json`: the routing index (`runs`, `pr`, `board`, `task_run`), rebuilt from the run files at each dispatch.
- `reported.json`: ids of the unknown-kind events already reported.

Routing: an event goes to the lock key `card:<project>#<n>` (a card's run, its fix runs and its PR share it) or
`project:<name>` (no card). One exclusive `flock` per key; the events of one key run in inbox order; different keys
run in parallel up to `workers`.
"""
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import alarms, handover

KINDS = ("board.task_done", "board.task_blocked", "pr.opened", "pr.head_moved", "pr.merged", "pr.closed",
         "pr.review_activity", "card.changed", "card.closed", "card.deleted", "queue.changed", "slot.free",
         "run.resume", "reconcile.subject")
FIELDS = ("v", "id", "source", "kind", "project", "run", "subject", "observed_at", "data")


def event(source, kind, project, subject, data=None, *, id=None, run=None, observed_at=None):
    """An event record v1. `id` is deterministic from the source facts unless given, so a repeated observation is
    the same event; `run` is filled by routing when the source does not know it."""
    data = {} if data is None else data
    if not isinstance(data, dict):
        raise ValueError(f"event data must be an object, not {type(data).__name__}")
    if id is None:
        id = hashlib.sha256(json.dumps([source, kind, project, subject, data], sort_keys=True).encode()).hexdigest()[:32]
    return {"v": 1, "id": id, "source": source, "kind": kind, "project": project, "run": run, "subject": subject,
            "observed_at": observed_at or datetime.now(timezone.utc).isoformat(timespec="seconds"), "data": data}


def valid(record):
    return (isinstance(record, dict) and record.get("v") == 1 and isinstance(record.get("data"), dict)
            and all(isinstance(record.get(name), str) and record[name] for name in ("id", "source", "kind", "project", "subject")))


def folder(state_dir):
    return Path(state_dir) / "events"


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


@contextmanager
def locked(path, wait=True):
    """The exclusive lock of `path`; yields True. With `wait` false a lock another process holds is not waited for:
    it yields False and the caller does not own the lock."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def hold(state_dir, key, wait=True):
    """The exclusive lock of one lock key: `<state dir>/locks/<sha256(key)>.lock` (`locked`)."""
    return locked(Path(state_dir) / "locks" / f"{digest(key)}.lock", wait)


def write_atomic(path, text):
    """Writes `text` (str or bytes) to `path` through a temp file, fsync and rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with tmp.open("wb" if isinstance(text, bytes) else "w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return default


# ─── the inbox ───────────────────────────────────────────────────────────────

def is_done(state_dir, event_id):
    return (folder(state_dir) / "done" / digest(event_id)).exists()


def mark_done(state_dir, event_id, now=None):
    marker = folder(state_dir) / "done" / digest(event_id)
    write_atomic(marker, str(datetime.now(timezone.utc).timestamp() if now is None else now))


def _lines(state_dir):
    """The lines of the inbox as bytes: a writer that died inside a multibyte character leaves bytes no text decoding
    survives, and that must cost one line, not the inbox."""
    inbox = folder(state_dir) / "inbox.jsonl"
    return inbox.read_bytes().split(b"\n") if inbox.exists() else []


def _parsed(line):
    try:
        record = json.loads(line.decode("utf-8"))      # a UnicodeDecodeError is a ValueError
    except ValueError:
        return None
    return record if valid(record) else None


def read(state_dir):
    """`(events, bad)`: the events of the inbox in order, and the lines that are no event."""
    good, bad = [], []
    for line in _lines(state_dir):
        if line.strip():
            record = _parsed(line)
            (good if record else bad).append(record or line.decode("utf-8", "replace"))
    return good, bad


def append(state_dir, record):
    """Adds `record` to the inbox with fsync; False when an event of this id is in the inbox or was handled."""
    if not valid(record):
        raise ValueError(f"not an event: {record!r}")
    where = folder(state_dir)
    with locked(where / ".append.lock"):
        if is_done(state_dir, record["id"]) or any(e["id"] == record["id"] for e in read(state_dir)[0]):
            return False
        inbox = where / "inbox.jsonl"
        with inbox.open("ab+") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")           # end a torn line, so the new one does not grow into it
            handle.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
            handle.flush()
            os.fsync(handle.fileno())
        return True


def repair(state_dir):
    """Moves the lines that are no event to `inbox.rejected`; the lines after them are kept. Returns the moved lines."""
    where = folder(state_dir)
    if not (where / "inbox.jsonl").exists():
        return []
    with locked(where / ".append.lock"):
        keep, moved = [], []
        for line in _lines(state_dir):
            if line.strip():
                (keep if _parsed(line) else moved).append(line)
        if moved:
            with (where / "inbox.rejected").open("ab") as handle:
                handle.write(b"".join(line + b"\n" for line in moved))
                handle.flush()
                os.fsync(handle.fileno())
            write_atomic(where / "inbox.jsonl", b"".join(line + b"\n" for line in keep))
        return moved


def compact(state_dir, keep_done, now=None):
    """Drops the events handled more than `keep_done` seconds ago (`limits.events.keep_done`) from the inbox (their markers stay, so the same observation is
    not handled again). Returns how many were dropped."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    where = folder(state_dir)
    if not (where / "inbox.jsonl").exists():
        return 0
    with locked(where / ".append.lock"):
        keep, dropped = [], 0
        for line in _lines(state_dir):
            if not line.strip():
                continue
            record = _parsed(line)
            marker = where / "done" / digest(record["id"]) if record else None
            try:
                old = bool(marker) and now - float(marker.read_text()) > keep_done
            except (OSError, ValueError):
                old = False
            if old:
                dropped += 1
            else:
                keep.append(line)
        if dropped:
            write_atomic(where / "inbox.jsonl", b"".join(line + b"\n" for line in keep))
        return dropped


# ─── routing ─────────────────────────────────────────────────────────────────

def _pr_number(run):
    pr = run.get("pr")
    number = pr.get("number") if isinstance(pr, dict) else None
    if number is None and isinstance(pr, str):
        found = re.search(r"/pull/(\d+)", pr)
        number = int(found.group(1)) if found else None
    return number if number is not None else run.get("pr_number")


def run_tasks(record):
    """The board tasks of a run: its own, the one it waits on for a route and those of the head resets."""
    tasks = list(record.get("tasks") or [])
    waiting = (record.get("route_wait") or {}).get("task")
    resets = [(r or {}).get("task") for r in (record.get("resets") or {}).values()]
    return [t for t in dict.fromkeys([*tasks, waiting, *resets]) if isinstance(t, str) and t]


def rebuild_index(state_dir):
    """The routing index from the run files: run → card, PR number → card, board task → card and run. A fix run
    has the card of its parent run."""
    runs = {}
    for path in sorted((Path(state_dir) / "kanban").glob("*.json")):
        if not path.name.endswith(".assessment.json"):
            record = load_json(path, None)
            if isinstance(record, dict):
                runs[record.get("run_id") or record.get("id") or path.stem] = record

    def card_of(run_id, seen=()):
        record = runs.get(run_id)
        if record is None or run_id in seen:
            return None
        card = record.get("card")
        if card is None and (record.get("kind") or "card") == "card":
            card = record.get("number")
        parent = record.get("parent_run") or record.get("parent")
        return card if card is not None else (card_of(parent, (*seen, run_id)) if parent else None)
    index = {"v": 1, "runs": {}, "pr": {}, "board": {}, "task_run": {}}
    for run_id, record in runs.items():
        card = card_of(run_id)
        index["runs"][run_id] = card
        number = _pr_number(record)
        if number is not None and card is not None:
            index["pr"][str(number)] = card
        for task in run_tasks(record):
            index["task_run"][task] = run_id
            if card is not None:
                index["board"][task] = card
    where = folder(state_dir)
    with locked(where / ".state.lock"):
        write_atomic(where / "index.json", json.dumps(index, indent=1, sort_keys=True))
    return index


def route(index, record):
    """`(lock key, run id or None)` of an event."""
    data, kind = record["data"], record["kind"]
    run = record.get("run") or index["task_run"].get(data.get("task"))
    card = None
    if run is not None and run in index["runs"]:
        card = index["runs"][run]
    elif kind.startswith("pr.") and data.get("number") is not None:
        card = index["pr"].get(str(data["number"]))
    elif kind.startswith("card.") and data.get("number") is not None:
        card = data["number"]
    key = f"card:{record['project']}#{card}" if card is not None else f"project:{record['project']}"
    return key, run


# ─── retry ───────────────────────────────────────────────────────────────────

def retries(state_dir):
    return load_json(folder(state_dir) / "retry.json", {})


def _update_retries(state_dir, change):
    where = folder(state_dir)
    with locked(where / ".state.lock"):
        rows = retries(state_dir)
        change(rows)
        write_atomic(where / "retry.json", json.dumps(rows, indent=1, sort_keys=True))
        return rows


def _failed(state_dir, record, error, now, limits):
    """Notes one more failure of `record`; the row after it. `limits`: the `limits.events` of the record's project."""
    result = {}

    def change(rows):
        before = rows.get(record["id"], {})
        attempts = before.get("attempts", 0) + 1
        over = attempts >= limits.max_failures
        result.update(attempts=attempts, error=error, given_up=over, next_at=None if over else now + limits.backoff[attempts - 1])
        if before.get("recovering"):
            result["recovering"] = True       # the owner's item of this event stays linked through every attempt
        told = bool(before.get("alarmed"))
        due = not told and attempts >= min(limits.alarm_after, limits.max_failures)   # giving up always counts as the last chance
        result["alarmed"] = told or due        # the owner hears of one event once, also after a later retry_given_up
        alarm.append(due)
        rows[record["id"]] = dict(result)
    alarm = []
    _update_retries(state_dir, change)
    if alarm[0]:
        keeps = "it gave up" if result["given_up"] else "it keeps retrying"
        alarms.report(f"event {record['id']} ({record['kind']}) failed {result['attempts']} times in a row, "
                      f"{keeps}: {error}")
    return result


def _succeeded(state_dir, record):
    _update_retries(state_dir, lambda rows: rows.pop(record["id"], None))


def schedule_run(at, now=None, argv=None):
    """One `singlepane events run` at epoch time `at`: a transient systemd user timer; False when there is none (the
    next tick's dispatch finds the retry then)."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    unit = shutil.which("systemd-run")
    if unit is None:
        return False
    delay = max(1, int(at - now) + 1)
    done = subprocess.run([unit, "--user", "--quiet", f"--on-active={delay}s", *(argv or [sys.executable, "-m", "singlepane", "events", "run"])],
                          capture_output=True, text=True)
    return done.returncode == 0


# ─── dispatch ────────────────────────────────────────────────────────────────

def dispatch(state_dirs, handlers, *, limits_of, workers=1, now=None, stop=None, give_up=None, schedule=None, report=None, only=None,
             retry_given_up=False, recovered=None, wait=True, kinds=None, keep=(), holding=None):
    """Handles every pending event of `state_dirs`: `handlers[kind](event)` under the lock of the event's key.

    `limits_of(state_dir)` is the `limits.events` of the project that owns the state dir. A handler that raises leaves
    its event unprocessed with the project's backoff; the events after it in its key wait; after `max_failures`
    failures `give_up(event, error, attempts)` is called once and the next event of the key runs.
    `schedule(at)` is called with the earliest retry time when retries are pending; `report(text)` says what the
    inbox needs the owner to know (a rejected line, a kind nobody knows), once. `stop(event)` is asked after each handled
    event; when true no more events start. `only(key)` limits the pass to the keys it accepts. `retry_given_up`: an
    event given up is tried again from its first attempt (the owner fixed the cause and ran `events run`; the tick
    leaves it alone); `recovered(event)` is called for such an event once its handler returned. A key another process
    holds is waited for, or with `wait` false left for the next pass (its events stay pending), so one project's busy key
    never holds up the others. Events of the kinds in `keep` stay in the inbox: their handler is another dispatch's. `holding(state_dir, key, wait)` replaces `hold` as the way a key is locked. The events of a project the engine serves (core/handover.py) stay in the inbox untouched. Returns the ids of the events handled."""
    holding = holding or hold
    clock = now or (lambda: datetime.now(timezone.utc).timestamp())
    report = report or (lambda text: None)
    halt, done_ids, guard = threading.Event(), [], threading.Lock()
    groups, directories, handed = [], [], {}
    for state_dir in state_dirs:
        if str(state_dir) in directories:
            continue
        directories.append(str(state_dir))
        moved = repair(state_dir)
        if moved:
            report(f"{len(moved)} unreadable line(s) of the event inbox moved to {folder(state_dir) / 'inbox.rejected'}")
        index = rebuild_index(state_dir)
        said = load_json(folder(state_dir) / "reported.json", [])
        by_key = {}
        for record in read(state_dir)[0]:
            if (kinds is not None and record["kind"] not in kinds) or record["kind"] in keep:
                continue
            if record["project"] not in handed:      # the engine serves this project (core/handover.py): its events are not ours
                handed[record["project"]] = handover.handed_over(record["project"])
            if handed[record["project"]]:
                continue
            if record["kind"] not in KINDS:
                if record["id"] not in said:
                    said.append(record["id"])
                    report(f"event {record['id']} has the unknown kind {record['kind']!r}: kept, not handled")
                continue
            if is_done(state_dir, record["id"]):
                continue
            key, run = route(index, record)
            if only is not None and not only(key):
                continue
            by_key.setdefault(key, []).append(dict(record, run=record.get("run") or run))
        with locked(folder(state_dir) / ".state.lock"):
            write_atomic(folder(state_dir) / "reported.json", json.dumps(said))
        groups += [(state_dir, key, records) for key, records in by_key.items()]

    def work(state_dir, key, records):
        with holding(state_dir, key, wait) as owned:
            if not owned:
                return
            for record in records:
                if halt.is_set():
                    return
                if is_done(state_dir, record["id"]):          # another dispatcher handled it while this one waited
                    continue
                row = retries(state_dir).get(record["id"], {})
                again = bool(row.get("given_up"))
                if again and not retry_given_up:
                    continue
                if again:                                       # the backoff starts over, the item stays linked
                    row = {"attempts": 0, "next_at": 0, "error": row.get("error"), "given_up": False, "recovering": True,
                           "alarmed": bool(row.get("alarmed"))}
                    _update_retries(state_dir, lambda rows, new=row: rows.__setitem__(record["id"], dict(new)))
                if row and row["next_at"] > clock():
                    return                                      # the events after it wait their turn
                recovering = bool(row.get("recovering"))
                handler = handlers.get(record["kind"])
                try:
                    if handler is not None:
                        handler(record)
                except Exception as error:
                    text = f"{type(error).__name__}: {error}"
                    row = _failed(state_dir, record, text, clock(), limits_of(state_dir))
                    if stop is not None and stop(record):       # a failed handler may have moved what the process runs from
                        halt.set()
                    if row["given_up"]:
                        if give_up:
                            give_up(record, text, row["attempts"])
                        continue
                    return
                mark_done(state_dir, record["id"], clock())
                _succeeded(state_dir, record)
                if recovering and recovered is not None:
                    recovered(record)
                with guard:
                    done_ids.append(record["id"])
                if stop is not None and stop(record):
                    halt.set()

    if workers <= 1 or len(groups) <= 1:
        for group in groups:
            work(*group)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in [pool.submit(work, *group) for group in groups]:
                future.result()
    pending = [row["next_at"] for state_dir in directories for row in retries(state_dir).values() if not row.get("given_up")]
    if pending and schedule:
        schedule(min(pending))
    for state_dir in directories:
        compact(state_dir, limits_of(state_dir).keep_done, clock())
    return done_ids
