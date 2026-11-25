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
GRACE = 10.0
KILL_WAIT = 5.0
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


def task_pids(shown):
    """[(pid, token)] of the live worker processes of the task's latest run, from `hermes kanban show --json`."""
    runs = shown.get("runs") or []
    if not runs:
        return []
    run = max(runs, key=lambda r: r["id"])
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


def end(pids, grace=GRACE):
    """Ends the processes of `pids` [(pid, token)] and their descendants; one report per process ended or found."""
    spared = set(ancestors())
    roots = [pid for pid, token in pids if pid not in spared and is_same(pid, token)]
    victims = [p for p in tree(roots) if p not in spared]
    if not victims:
        return []
    signal_all(victims, signal.SIGTERM)
    stubborn = wait_gone(victims, grace)
    signal_all(stubborn, signal.SIGKILL)
    left = wait_gone(stubborn, KILL_WAIT)
    return [{"pid": p, "how": "alive" if p in left else "killed" if p in stubborn else "terminated"}
            for p in victims]


def survivors(reports):
    return [r["pid"] for r in reports if r["how"] == "alive"]


def describe(task_id, reports, grace=GRACE):
    """One line per process ended: how it ended."""
    said = {"terminated": "ended on SIGTERM",
            "killed": f"ignored SIGTERM, killed with SIGKILL after {grace}s",
            "alive": "STILL ALIVE after SIGKILL"}
    return "\n".join(f"{task_id}: process {r['pid']} {said[r['how']]}" for r in reports)


def end_task(shown, task_id, say, grace=GRACE):
    """Ends the worker processes of the task's latest run (`shown` is `hermes kanban show --json`), prints what
    happened and the check; returns the pids still alive."""
    reports = end(task_pids(shown or {}), grace=grace)
    if reports:
        say(describe(task_id, reports, grace))
    alive = survivors(reports)
    say(f"{task_id}: worker process STILL ALIVE: {' '.join(map(str, alive))}" if alive
        else f"{task_id}: no worker process alive")
    return alive
