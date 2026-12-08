"""singlepane backend logic (stdlib only): the harness epics and controls, and the limit windows of every pool.

Everything is a call of the product's command (`singlepane`), so the
plugin holds no state of its own. The epics only read state files (no provider calls, no model turn), so a short
cache is enough and a card that asks right after a state change sees it: `EpicsCache.snapshot(force=True)` skips the
cache. The limit windows come from `status --json`, which asks every pool's provider (a few seconds per pool): it
runs in the background at most every `pools_every` seconds. A failed call keeps the last data and reports the error.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

COMMAND = "singlepane"
LAUNCHER_ONLY = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "CONDA_PREFIX")


def _env():
    return {k: v for k, v in os.environ.items() if k not in LAUNCHER_ONLY}


def run_json(command, *args, timeout=30):
    """`<command> <args> --json`, parsed; RuntimeError carries the command's own last words."""
    done = subprocess.run([command, *args, "--json"], capture_output=True, text=True, env=_env(), timeout=timeout)
    if done.returncode:
        raise RuntimeError((done.stderr or done.stdout).strip()[-300:] or f"exit {done.returncode}")
    return json.loads(done.stdout)


# ---- epics ----

def epics_payload(epics, updated_at, error, now=None):
    now = time.time() if now is None else now
    return {"epics": epics or [],
            "waiting_owner": sum(1 for e in epics or [] if e.get("phase") == "WAITING_OWNER"),
            "age_s": None if updated_at is None else int(now - updated_at), "error": error}


class EpicsCache:
    def __init__(self, command, ttl=5.0):
        self.harness, self.ttl = command, ttl
        self.epics, self.at, self.error = None, None, None
        self._lock = threading.Lock()

    def run(self, *args, timeout=30):
        return run_json(self.harness, *args, timeout=timeout)

    def snapshot(self, force=False):
        """The cached runs. A refresh takes seconds (a `hermes kanban show` per board task): a caller that finds one
        under way is answered from the last data instead of waiting, so no caller is ever queued behind it."""
        now = time.time()
        if not force and self.at is not None and now - self.at < self.ttl:
            return epics_payload(self.epics, self.at, self.error, now)
        if not self._lock.acquire(blocking=self.at is None):
            return epics_payload(self.epics, self.at, self.error, now)
        try:
            self.epics, self.at, self.error = self._read()
        finally:
            self._lock.release()
        return epics_payload(self.epics, self.at, self.error, time.time())

    def _read(self):
        try:
            return self.run("kanban", "list"), time.time(), None
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            return self.epics, self.at, f"kanban list: {error}"


def act(command, *args, timeout=300):
    """A command the owner pressed a button for (e.g. `kanban publish <run>`): (ok, last output lines)."""
    try:
        done = subprocess.run([command, *args], capture_output=True, text=True, env=_env(), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    return done.returncode == 0, (done.stdout + done.stderr).strip()[-600:]


MODE_KINDS = ("nonstop", "window", "pause")
CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def mode_args(form):
    """`mode set` arguments from the mode panel's form; a value of the wrong shape raises ValueError before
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


SWITCHES = ("stop", "start")
CONTROL_KEYS = {"queue", "jobs", "approvals", "policy", "skip", "project", "reset", "max_active"}
PROJECT = re.compile(r"^[a-z][a-z0-9-]{0,40}$")


def switch_args(button):
    """The Stop / Start buttons."""
    if button not in SWITCHES:
        raise ValueError(f"button is one of {', '.join(SWITCHES)}")
    return [button]


def controls_args(change):
    """`controls set <json>` for a change of the queue, the jobs or the approvals (the harness validates the
    values; here only the shape, so nothing else reaches the command line)."""
    if not isinstance(change, dict) or not change or set(change) - CONTROL_KEYS:
        raise ValueError(f"a change has some of {', '.join(sorted(CONTROL_KEYS))}")
    return ["controls", "set", json.dumps(change, ensure_ascii=False)]


def tracker_args(project, what):
    """The queue picker's lists: a project's epics or open cards."""
    if not (isinstance(project, str) and PROJECT.match(project)) or what not in ("epics", "cards"):
        raise ValueError("a project name and epics or cards")
    return ["tracker", what, project]


HISTORY_KINDS = ("task", "review")
CURSOR = re.compile(r"^[A-Za-z0-9_-]{1,200}$")


def history_args(kind, project, ref, after=None, limit=None, question=None):
    """`history <kind> <project> <ref>` with the page, cursor and question: a read-only command. Every value is checked
    here and passed as one `--name=value` argument, so nothing else reaches the command line."""
    if kind not in HISTORY_KINDS:
        raise ValueError(f"kind is one of {', '.join(HISTORY_KINDS)}")
    if not (isinstance(project, str) and PROJECT.match(project)):
        raise ValueError("a project name")
    if not (isinstance(ref, str) and ref.isascii() and ref.isdigit()):
        raise ValueError("a card or PR number")
    args = ["history", kind, project, ref]
    if after is not None:
        if not (isinstance(after, str) and CURSOR.match(after)):
            raise ValueError("a cursor as the history gave it")
        args.append(f"--after={after}")
    if limit is not None:
        if not (str(limit).isascii() and str(limit).isdigit() and 1 <= int(limit) <= 200):
            raise ValueError("a limit from 1 to 200")
        args.append(f"--limit={int(limit)}")
    if question is not None:
        if not (isinstance(question, str) and 0 < len(question) <= 300 and question.isprintable()):
            raise ValueError("a question id as the history gave it")
        args.append(f"--question={question}")
    return args


def discussion_args(kind, project, ref):
    """`discussion <kind> <project> <ref>`: the draft of a discussion with an orchestrator, a read-only command."""
    if kind not in HISTORY_KINDS:
        raise ValueError(f"kind is one of {', '.join(HISTORY_KINDS)}")
    if not (isinstance(project, str) and PROJECT.match(project)):
        raise ValueError("a project name")
    if not (isinstance(ref, str) and ref.isascii() and ref.isdigit()):
        raise ValueError("a card or PR number")
    return ["discussion", kind, project, ref]


def command(harness, args, timeout=30):
    """A short command for a button (mode switch): (ok, output). Run it off the event loop."""
    return act(harness, *args, timeout=timeout)


def query(harness, *args, timeout=30):
    """A read-only command with JSON output: (ok, data or error text)."""
    try:
        done = subprocess.run([harness, *args, "--json"], capture_output=True, text=True, env=_env(), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    if done.returncode:
        return False, (done.stderr or done.stdout).strip()[-300:]
    try:
        return True, json.loads(done.stdout)
    except ValueError as error:
        return False, f"not JSON: {error}"


def endpoint(harness):
    """`(api, token, answer_wait)` from `<harness> engine endpoint --json` and the token file it names; RuntimeError says why not.
    A fresh CLI process each time: the plugin holds no settings schema, so a key added by a merge does not break it."""
    try:
        done = subprocess.run([harness, "engine", "endpoint", "--json"], capture_output=True, text=True, env=_env(), timeout=10)
    except subprocess.TimeoutExpired:
        raise RuntimeError("engine endpoint timed out")
    try:
        data = json.loads(done.stdout)
    except ValueError:
        raise RuntimeError((done.stderr or done.stdout).strip()[-300:] or f"exit {done.returncode}")
    if done.returncode or "error" in data:
        raise RuntimeError(str(data.get("error", f"exit {done.returncode}")))
    try:
        return data["api"], Path(data["token_file"]).expanduser().read_text().strip(), data.get("answer_wait", 30)
    except (KeyError, OSError) as error:
        raise RuntimeError(f"endpoint: {error}")


class Publish:
    """`kanban publish <run>` takes longer than the desktop waits for an answer (30 s): the press starts it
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


# ---- limit windows ----

WARN_FIVE_HOUR = 70   # the harness closes a pool at 85% of 5 hours
WARN_WEEK = 85        # and at 95% of the week
LABELS = {"claude-work": "W", "claude-personal": "P", "codex": "C"}


def tone(pool):
    if not pool.get("open"):
        return "bad"
    if (pool.get("five_hour") or 0) >= WARN_FIVE_HOUR or (pool.get("week") or 0) >= WARN_WEEK:
        return "warn"
    return "good"


def label(name):
    return LABELS.get(name) or name.rsplit("-", 1)[-1][:1].upper()


def limits_payload(pools, updated_at, error, refreshing, now=None):
    now = time.time() if now is None else now
    # "epics"/"waiting_owner": empty, only so a window still running the old limits plugin (which read them) does not crash
    return {"pools": [dict(p, label=label(p["pool"]), tone=tone(p)) for p in pools or []],
            "epics": [], "waiting_owner": 0,
            "age_s": None if updated_at is None else int(now - updated_at),
            "error": error, "refreshing": refreshing}


class LimitsCache:
    def __init__(self, command, pools_every=300.0):
        self.harness, self.pools_every = command, pools_every
        self.pools, self.pools_at = None, None
        self.error = None
        self.refreshing = False
        self._lock = threading.Lock()

    def run(self, *args, timeout=180):
        return run_json(self.harness, *args, timeout=timeout)

    def refresh(self):
        try:
            self.pools, self.pools_at = self.run("status")["pools"], time.time()
            self.error = None
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            self.error = f"status: {error}"

    def _background(self):
        try:
            self.refresh()
        finally:
            self.refreshing = False

    def snapshot(self, force=False):
        now = time.time()
        with self._lock:
            stale = force or self.pools_at is None or now - self.pools_at >= self.pools_every
            if stale and not self.refreshing:
                self.refreshing = True
                threading.Thread(target=self._background, daemon=True).start()
        return limits_payload(self.pools, self.pools_at, self.error, self.refreshing, now)
