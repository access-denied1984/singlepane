"""agent-limits backend logic (stdlib only): asks the agent harness for its pools (the subscription limit windows), caches them.

`harness status --json` reads every subscription pool's limit windows from its provider without a model turn
(a few seconds per pool), so it runs in the background at most every `pools_every` seconds. A failed refresh
keeps the last data and reports the error. The harness's epics are a separate plugin: agent-harness.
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


def payload(pools, updated_at, error, refreshing, now=None):
    now = time.time() if now is None else now
    # "epics"/"waiting_owner": empty, only so a window still running the old agent-limits (which read them) does not crash
    return {"pools": [dict(p, label=label(p["pool"]), tone=tone(p)) for p in pools or []],
            "epics": [], "waiting_owner": 0,
            "age_s": None if updated_at is None else int(now - updated_at),
            "error": error, "refreshing": refreshing}


class Cache:
    def __init__(self, harness, pools_every=300.0):
        self.harness, self.pools_every = harness, pools_every
        self.pools, self.pools_at = None, None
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

    def refresh(self):
        try:
            self.pools, self.pools_at = self.run("status"), time.time()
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
        return payload(self.pools, self.pools_at, self.error, self.refreshing, now)
