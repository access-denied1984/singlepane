"""A daemon stopped for good leaves nothing running.

The unit runs with `KillMode=process`, so a restart finds its agents and checks still going. When no daemon comes back within
`daemon.orphan_grace` seconds, the runs are stopped (SIGTERM, SIGKILL after `daemon.stop_grace`):

- by the watcher (`python -m vataga.engine.orphans`), a process of its own that the daemon starts in a new session, so that
  stopping the unit leaves it alone. It looks at the daemon's heartbeat (`<state>/daemon/alive`, the daemon's clock, written every
  tick and at the end) while no daemon holds the lock, and stops the run folders it finds under the agent and check states;
- or by the next daemon start, which finds the heartbeat older than the grace and writes the stop of every unfinished run.

The journal entries are the daemon's: the watcher only signals. A daemon that starts after the stop writes, for each unfinished
run, the `stopping` entry and the stop entry of the owner's Stop with `source = "engine"` and the reason `daemon gone`.
"""
import fcntl
import json
import logging
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from . import processes

LOG = logging.getLogger("vataga.orphans")
REASON = "daemon gone"
ALIVE, LOCK, WATCHER = "alive", "lock", "watcher.lock"      # `lock` is the file the daemon holds while it serves
INFO_FILES = ("agent.json", "run.json")                     # the record of a run in an agent's folder and in a check's
GIVE_UP = 30                                                # seconds after SIGKILL that the watcher waits for a run to be gone
POLL = 1


def beat(directory, clock=time.time):
    """Record that a daemon is alive now."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ALIVE
    temporary = path.with_suffix(".tmp")
    temporary.write_text(repr(clock()))
    os.replace(temporary, path)


def gone_for(directory, clock=time.time):
    """Seconds since the last heartbeat, None when there was never one (no daemon has run here)."""
    try:
        return clock() - float((Path(directory) / ALIVE).read_text())
    except (OSError, ValueError):
        return None


def expired(directory, grace, clock=time.time):
    """Whether the last heartbeat is older than `grace` seconds (any age, with a grace of 0)."""
    gone = gone_for(directory, clock)
    return gone is not None and (grace <= 0 or gone > grace)


@contextmanager
def held(directory, name=LOCK):
    """Hold a lock file of the daemon's folder without waiting; yields whether it was free. With `lock` this keeps a daemon from starting."""
    path = Path(directory) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def candidates(roots):
    """The records of the runs under the state folders `roots` that may still run: a token, and no `exit` unless the leader lives."""
    for root in roots:
        for home in sorted(Path(root).glob("*")):
            for name in INFO_FILES:
                try:
                    info = json.loads((home / name).read_text())
                except (OSError, ValueError):
                    continue
                if info.get("run_token") and ((home / "exit").exists() is False or processes.alive(info)):
                    yield info
                break


def stop_runs(roots, stop_grace, clock=time.time, sleep=time.sleep):
    """SIGTERM to every process of every run under `roots`, SIGKILL after `stop_grace` seconds, until none is left (or `GIVE_UP`
    seconds after the SIGKILL)."""
    start = clock()
    while True:
        waited = clock() - start
        states = [processes.stop_run(info, waited > stop_grace, clock()) for info in candidates(roots)]
        if "signalled" not in states or waited > stop_grace + GIVE_UP:
            return states
        sleep(POLL)


def watch_once(directory, roots, grace, stop_grace, clock=time.time, sleep=time.sleep):
    """One look: when no daemon holds the lock and the heartbeat is older than `grace`, the runs are stopped (with the lock held, so
    that no daemon starts meanwhile). Whether they were."""
    if not expired(directory, grace, clock):
        return False
    with held(directory) as free:
        if not free or not expired(directory, grace, clock):
            return False
        stop_runs(roots, stop_grace, clock, sleep)
        return True


def watch(machine_file, state=None, interval=10):
    """The watcher: one per machine (its own lock), until it has stopped the runs of a gone daemon."""
    from . import daemon, settings
    from .. import shipped
    from .adapters import command_check
    directory = daemon.folder(state)
    with held(directory, WATCHER) as first:
        if not first:
            return
        while True:
            loaded = settings.load(None, machine_file, shipped=shipped.DIR)
            grace, stop_grace = loaded.value("daemon.orphan_grace"), loaded.value("daemon.stop_grace")
            if watch_once(directory, [processes.STATE, command_check.STATE], grace, stop_grace):
                return
            time.sleep(interval)


def spawn(machine_file, state=None):
    """Start the watcher apart from the daemon (a new session, no inherited descriptors): `KillMode=process` leaves it running."""
    command = [sys.executable, "-m", "vataga.engine.orphans", str(machine_file)] + ([str(state)] if state else [])
    subprocess.Popen(command, env={**os.environ, processes.WATCHER_ENV: "1"}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


if __name__ == "__main__":
    watch(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
