"""agent-harness backend logic (stdlib only): `harness kanban list --json` and `harness epics --json`, cached.

It only reads state files (no provider calls, no model turn), so a short cache is enough and a card that asks
right after a state change sees it: `snapshot(force=True)` skips the cache. A failed call keeps the last data
and reports the error.
"""
import json
import os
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
        now = time.time()
        with self._lock:
            if force or self.at is None or now - self.at >= self.ttl:
                found, errors = [], []
                for args in (("kanban", "list"), ("epics",)):   # Kanban card runs first, then the old epic runs
                    try:
                        found += self.run(*args)
                    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
                        errors.append(f"{' '.join(args)}: {error}")
                if found or not errors:
                    self.epics, self.at = found, time.time()
                self.error = "; ".join(errors) or None
        return payload(self.epics, self.at, self.error, time.time())


def act(harness, *args, timeout=300):
    """A harness command the owner pressed a button for (e.g. `kanban publish <run>`): (ok, last output lines)."""
    env = {k: v for k, v in os.environ.items() if k not in LAUNCHER_ONLY}
    try:
        done = subprocess.run([harness, *args], capture_output=True, text=True, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    return done.returncode == 0, (done.stdout + done.stderr).strip()[-600:]
