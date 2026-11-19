"""agent-harness backend logic (stdlib only): `harness kanban list --json`, cached.

It only reads state files (no provider calls, no model turn), so a short cache is enough and a card that asks
right after a state change sees it: `snapshot(force=True)` skips the cache. A failed call keeps the last data
and reports the error.
"""
import json
import os
import re
import subprocess
import threading
import time

LAUNCHER_ONLY = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "CONDA_PREFIX")


def payload(epics, updated_at, error, now=None):
    now = time.time() if now is None else now
    return {"epics": epics or [],
            "waiting_owner": sum(1 for e in epics or [] if e.get("phase") == "WAITING_OWNER"),
            "age_s": None if updated_at is None else int(now - updated_at), "error": error}


class Cache:
    def __init__(self, harness, ttl=5.0):
        self.harness, self.ttl = harness, ttl
        self.epics, self.at, self.error = None, None, None
        self._lock = threading.Lock()

    def run(self, *args, timeout=30):
        env = {k: v for k, v in os.environ.items() if k not in LAUNCHER_ONLY}
        done = subprocess.run([self.harness, *args, "--json"], capture_output=True, text=True, env=env,
                              timeout=timeout)
        if done.returncode:
            raise RuntimeError((done.stderr or done.stdout).strip()[-300:] or f"exit {done.returncode}")
        return json.loads(done.stdout)

    def snapshot(self, force=False):
        """The cached runs. A refresh takes seconds (a `hermes kanban show` per board task): a caller that finds one
        under way is answered from the last data instead of waiting, so no caller is ever queued behind it."""
        now = time.time()
        if not force and self.at is not None and now - self.at < self.ttl:
            return payload(self.epics, self.at, self.error, now)
        if not self._lock.acquire(blocking=self.at is None):
            return payload(self.epics, self.at, self.error, now)
        try:
            self.epics, self.at, self.error = self._read()
        finally:
            self._lock.release()
        return payload(self.epics, self.at, self.error, time.time())

    def _read(self):
        try:
            return self.run("kanban", "list"), time.time(), None
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            return self.epics, self.at, f"kanban list: {error}"


def act(harness, *args, timeout=300):
    """A harness command the owner pressed a button for (e.g. `kanban publish <run>`): (ok, last output lines)."""
    env = {k: v for k, v in os.environ.items() if k not in LAUNCHER_ONLY}
    try:
        done = subprocess.run([harness, *args], capture_output=True, text=True, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    return done.returncode == 0, (done.stdout + done.stderr).strip()[-600:]


MODE_KINDS = ("nonstop", "window", "pause")
CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def mode_args(form):
    """`harness mode set` arguments from the mode panel's form; a value of the wrong shape raises ValueError before
    anything runs (the harness validates the meaning again)."""
    kind = form.get("kind")
    if kind not in MODE_KINDS:
        raise ValueError(f"mode must be one of {', '.join(MODE_KINDS)}")
    active = form.get("max_active", 2)
    if not isinstance(active, int) or isinstance(active, bool):
        raise ValueError("max_active must be a number")
    args = ["mode", "set", kind, "--max-active", str(active)]
    if kind == "window":
        start, end, every = form.get("start"), form.get("end"), form.get("every_min")
        if not (isinstance(start, str) and CLOCK.match(start) and isinstance(end, str) and CLOCK.match(end)):
            raise ValueError("window start and end must be HH:MM")
        if not isinstance(every, int) or isinstance(every, bool):
            raise ValueError("every_min must be a number")
        args += ["--start", start, "--end", end, "--every", str(every)]
    if form.get("today") is True:
        args.append("--today")
    return args


def read_args(ids):
    """`harness inbox --read` arguments: message ids are digits, or "all"."""
    if ids == "all":
        return ["inbox", "--read", "all"]
    if not ids or not all(isinstance(i, str) and i.isdigit() for i in ids):
        raise ValueError("message ids are digits")
    return ["inbox", "--read", *ids]


def command(harness, args, timeout=30):
    """A short harness command for a button (mode switch, inbox read): (ok, output). Run it off the event loop."""
    return act(harness, *args, timeout=timeout)


def query(harness, *args, timeout=30):
    """A read-only harness command with JSON output: (ok, data or error text)."""
    env = {k: v for k, v in os.environ.items() if k not in LAUNCHER_ONLY}
    try:
        done = subprocess.run([harness, *args, "--json"], capture_output=True, text=True, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    if done.returncode:
        return False, (done.stderr or done.stdout).strip()[-300:]
    try:
        return True, json.loads(done.stdout)
    except ValueError as error:
        return False, f"not JSON: {error}"


class Publish:
    """`harness kanban publish <run>` takes longer than the desktop waits for an answer (30 s): the press starts it
    in a thread and returns, the card polls `status` until it is done or failed. One publish per run at a time."""

    def __init__(self, harness):
        self.harness, self.jobs, self._lock = harness, {}, threading.Lock()

    def start(self, run):
        with self._lock:
            if self.jobs.get(run, {}).get("state") != "running":
                self.jobs[run] = {"state": "running", "output": ""}
                threading.Thread(target=self._work, args=(run,), daemon=True).start()
            return dict(self.jobs[run])

    def _work(self, run):
        ok, output = act(self.harness, "kanban", "publish", run)
        with self._lock:
            self.jobs[run] = {"state": "done" if ok else "failed", "output": output}

    def status(self, run):
        with self._lock:
            return dict(self.jobs.get(run, {"state": "idle", "output": ""}))
