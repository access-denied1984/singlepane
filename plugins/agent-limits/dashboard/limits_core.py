"""agent-limits backend logic (stdlib only): asks the agent harness for its pools and epics, caches them.

`harness status --json` reads every subscription pool's limit windows from its provider without a model turn
(a few seconds per pool), so it runs in the background at most every `pools_every` seconds; `harness epics
--json` only reads state files and runs more often. A failed refresh keeps the last data and reports the error.
"""
import json
import os
import subprocess
import threading
import time

WARN_FIVE_HOUR = 70   # the harness closes a pool at 85% of 5 hours
WARN_WEEK = 85        # and at 95% of the week
LABELS = {"claude-work": "W", "claude-personal": "P", "codex": "C"}
LAUNCHER_ONLY = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "CONDA_PREFIX")


def tone(pool):
    if not pool.get("open"):
        return "bad"
    if (pool.get("five_hour") or 0) >= WARN_FIVE_HOUR or (pool.get("week") or 0) >= WARN_WEEK:
        return "warn"
    return "good"


def label(name):
    return LABELS.get(name) or name.rsplit("-", 1)[-1][:1].upper()


def payload(pools, epics, updated_at, error, refreshing, now=None):
    now = time.time() if now is None else now
    return {"pools": [dict(p, label=label(p["pool"]), tone=tone(p)) for p in pools or []],
            "epics": epics or [],
            "waiting_owner": sum(1 for e in epics or [] if e.get("phase") == "WAITING_OWNER"),
            "age_s": None if updated_at is None else int(now - updated_at),
            "error": error, "refreshing": refreshing}


class Cache:
    def __init__(self, harness, pools_every=300.0, epics_every=20.0):
        self.harness, self.pools_every, self.epics_every = harness, pools_every, epics_every
        self.pools, self.epics = None, None
        self.pools_at = self.epics_at = None
        self.error = None
        self.refreshing = False
        self._lock = threading.Lock()

    def run(self, *args, timeout=180):
        env = {k: v for k, v in os.environ.items() if k not in LAUNCHER_ONLY}
        done = subprocess.run([self.harness, *args, "--json"], capture_output=True, text=True, env=env,
                              timeout=timeout)
        if done.returncode:
            raise RuntimeError((done.stderr or done.stdout).strip()[-300:] or f"exit {done.returncode}")
        return json.loads(done.stdout)

    def refresh_epics(self):
        try:
            self.epics, self.epics_at = self.run("epics", timeout=30), time.time()
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            self.error = f"epics: {error}"

    def refresh(self):
        try:
            self.pools, self.pools_at = self.run("status"), time.time()
            self.error = None
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            self.error = f"status: {error}"
        self.refresh_epics()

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
            elif not self.refreshing and (self.epics_at is None or now - self.epics_at >= self.epics_every):
                self.refresh_epics()
        return payload(self.pools, self.epics, self.pools_at, self.error, self.refreshing, now)
