"""The worker process of a board task: find it from the board's run records and end it with its children.

The board records, per run, the pid of the worker client (`worker_pid`) and of the managed worker (events `spawned`
and `worker_bound`), each with a start token `<boot id>:<n>|<start ticks>`. A pid counts only while the process still
has that boot id and start time, so a reused pid is never touched. The local model server is not a child of the
worker and is left alone. Linux `/proc` only.

`end` sends SIGTERM to every process of the trees, waits `grace` seconds, sends SIGKILL to what is left and checks.
Each report is `{"pid", "how"}` with `how` one of `terminated`, `killed`, `alive`.
"""
import os
import signal
import time
from pathlib import Path

PROC = Path("/proc")
EVENTS = ("spawned", "worker_bound")


def boot_id():
    return (PROC / "sys/kernel/random/boot_id").read_text().strip()


def stat_fields(pid):
    """The fields of /proc/<pid>/stat after the command name (state, ppid, ..., start ticks at 19), or None."""
    try:
        return (PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None


def running(pid):
    fields = stat_fields(pid)
    return fields is not None and fields[0] not in ("Z", "X")


def is_same(pid, token):
    fields = stat_fields(pid)
    if fields is None or not token or "|" not in token or ":" not in token:
        return False
    return token.split(":", 1)[0] == boot_id() and token.rsplit("|", 1)[1] == fields[19]


def latest_run(shown):
    """The task's latest run record from `hermes kanban show --json`, or None."""
    runs = shown.get("runs") or []
    return max(runs, key=lambda r: r["id"]) if runs else None


def task_pids(shown):
    """[(pid, token)] of the live worker processes of the task's latest run, from `hermes kanban show --json`."""
    run = latest_run(shown)
    if run is None:
        return []
    tokens = {}
    for event in shown.get("events") or []:
        payload = event.get("payload") or {}
        if event.get("kind") in EVENTS and event.get("run_id") == run["id"] and payload.get("pid"):
            tokens[payload["pid"]] = payload.get("started_at")
    if run.get("worker_pid"):
        tokens.setdefault(run["worker_pid"], None)
    return [(pid, token) for pid, token in tokens.items() if is_same(pid, token)]


def children_map():
    out = {}
    for entry in PROC.iterdir():
        if entry.name.isdigit() and (fields := stat_fields(entry.name)):
            out.setdefault(int(fields[1]), []).append(int(entry.name))
    return out


def tree(roots):
    """The roots and all their descendants, roots first."""
    kids, seen, queue = children_map(), [], list(roots)
    while queue:
        pid = queue.pop(0)
        if pid not in seen:
            seen.append(pid)
            queue.extend(kids.get(pid, []))
    return seen


def ancestors():
    """This process and its parents: a stop issued from a worker's own hook must not end the hook's caller chain."""
    pids, pid = [], os.getpid()
    while pid > 1 and (fields := stat_fields(pid)):
        pids.append(pid)
        pid = int(fields[1])
    return pids


def signal_all(pids, sig):
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def wait_gone(pids, seconds):
    """The pids still running after up to `seconds`."""
    deadline = time.monotonic() + seconds
    while any(running(p) for p in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    return [p for p in pids if running(p)]


def end(pids, grace, kill_wait, spare=None):
    """Ends the processes of `pids` [(pid, token)] and their descendants; one report per process ended or found.

    `spare` (default: this process and its parents) is never signalled: a hook that runs inside a worker's own tree
    cannot end its caller. A spared worker root that is still running is reported `deferred`, and the rest of its tree
    ends as usual; whoever runs outside that tree ends it later (`reap`)."""
    spared = set(ancestors() if spare is None else spare)
    roots = [pid for pid, token in pids if is_same(pid, token)]
    victims = [p for p in tree(roots) if p not in spared]
    deferred = [p for p in roots if p in spared and running(p)]
    signal_all(victims, signal.SIGTERM)
    stubborn = wait_gone(victims, grace)
    signal_all(stubborn, signal.SIGKILL)
    left = wait_gone(stubborn, kill_wait)
    return [{"pid": p, "how": "alive" if p in left else "killed" if p in stubborn else "terminated"}
            for p in victims] + [{"pid": p, "how": "deferred"} for p in deferred]


def survivors(reports):
    """The pids not known to be gone: still alive after SIGKILL, or the caller's own worker left for the reap."""
    return [r["pid"] for r in reports if r["how"] in ("alive", "deferred")]


def describe(task_id, reports, grace):
    """One line per process ended: how it ended."""
    said = {"terminated": "ended on SIGTERM",
            "killed": f"ignored SIGTERM, killed with SIGKILL after {grace}s",
            "alive": "STILL ALIVE after SIGKILL",
            "deferred": "is the caller of this check, so it is not signalled here: left to exit by itself, "
                        "the reap ends it if it does not"}
    return "\n".join(f"{task_id}: {'worker ' if r['how'] == 'deferred' else ''}process {r['pid']} {said[r['how']]}"
                     for r in reports)


def end_task(shown, task_id, say, grace, kill_wait, spare=None, pids=None, of=""):
    """Ends the worker processes of the task's latest run (`shown` is `hermes kanban show --json`), prints what
    happened and the check; returns the pids not known to be gone (`survivors`). \"no worker process alive\" is said
    only when no process of the trees is running. `pids` [(pid, token)] replaces the latest run's own; `of` names
    the run they belong to when that is not the latest, so the check does not speak for another run."""
    reports = end(task_pids(shown or {}) if pids is None else pids, grace=grace, kill_wait=kill_wait, spare=spare)
    if reports:
        say(describe(task_id, reports, grace))
    alive = survivors(reports)
    say(f"{task_id}: {of}worker process NOT known to be gone: {' '.join(map(str, alive))}" if alive
        else f"{task_id}: no {of}worker process alive")
    return alive


def reconcile(kanban, say, grace, kill_wait, spare=None):
    """The idempotent pass over the board: every `blocked` task whose latest run still has a live worker loses it
    (`hermes kanban block` by hand or by the worker runs no singlepane hook). Says nothing for a task that has none.
    Returns the pids not known to be gone."""
    left = []
    for task in kanban("list") or []:
        if task.get("status") != "blocked":
            continue
        shown = kanban("show", task["id"])
        if task_pids(shown or {}):
            left += end_task(shown, task["id"], say, grace, kill_wait, spare)
    return left


def reap(kanban, task_id, say, wait, grace, kill_wait, run_id=None, pids=()):
    """Left after a hook ran inside the worker's own tree: after `wait` seconds, when the worker has not exited by
    itself, ends it and its children from outside, and checks. This process only is spared.

    It is bound to the run that blocked (`run_id`) and to the processes `pids` [(pid, token)] seen then, and ends
    only those: a pid that no longer has its start token is never signalled. When the task has a newer run by now
    (unblocked and started again), the blocked run's captured processes still end, the newer run's are never
    touched."""
    time.sleep(wait)
    shown = kanban("show", task_id)
    latest = latest_run(shown or {})
    newer = latest is not None and latest["id"] != run_id
    if newer:
        say(f"{task_id}: run {run_id} is over, the newer run {latest['id']} is not touched")
    return end_task(shown, task_id, say, grace, kill_wait, spare={os.getpid()}, pids=[(p, t) for p, t in pids],
                    of=f"run {run_id} " if newer else "")
