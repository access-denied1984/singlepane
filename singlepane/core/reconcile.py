"""The reconcile timer: the Hermes cron job `harness-tick` runs `singlepane reconcile` every `reconcile_every` minutes,
and a gap since the last reconcile of more than twice that interval (the machine slept) asks for one at once.

The time of the last reconcile is a machine file (`reconcile.json` beside the machine config), not git.
"""
import json
import os
import re
import subprocess
from pathlib import Path

JOB = "harness-tick"
SCRIPT_NAME = "harness-reconcile.sh"
GAP_FACTOR = 2          # a gap over this many intervals is a sleep


class TimerError(Exception):
    pass


def schedule_text(every):
    """The Hermes schedule of an interval in minutes (`hermes cron create 'every 15m'`)."""
    return f"every {every}m"


def script_text():
    return "#!/bin/sh\nexec env -u PYTHONPATH singlepane reconcile\n"


def scripts_dir():
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes") / "scripts"


def install_script():
    """Writes the job's script into the Hermes scripts folder (a job names its script by file name there)."""
    path = scripts_dir() / SCRIPT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_text() != script_text():
        path.write_text(script_text())
    path.chmod(0o755)
    return path


def job_rows(listing):
    """`{label: value}` of the rows of job `harness-tick` in `hermes cron list` (a job is `  <id> [state]` and rows read
    `    Schedule:  every 15m`), or None when the list has no such job."""
    jobs, row = [], None
    for line in listing.splitlines():
        if re.fullmatch(r"  \S+ \[[^\]]*\]", line):
            row = {}
            jobs.append(row)
        elif row is not None and line.startswith("    ") and ":" in line:
            label, value = line.split(":", 1)
            row[label.strip()] = value.strip()
    return next((job for job in jobs if job.get("Name") == JOB), None)


def read_schedule(listing):
    rows = job_rows(listing)
    return None if rows is None else rows.get("Schedule")


def listing(run=subprocess.run):
    done = run(["hermes", "cron", "list"], capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise TimerError(f"hermes cron list: {(done.stderr or done.stdout).strip()[-200:]}")
    return done.stdout


def current_schedule(run=subprocess.run):
    return read_schedule(listing(run))


def sync_timer(every, run=subprocess.run):
    """Brings the job `harness-tick` to `every` minutes and the reconcile script; True when it had to be edited. A job
    that does not exist is an error: the harness does not create the owner's timers."""
    rows = job_rows(listing(run))
    if rows is None:
        raise TimerError(f"cron job {JOB} is missing")
    if rows.get("Schedule") == schedule_text(every) and rows.get("Script") == SCRIPT_NAME:
        return False
    done = run(["hermes", "cron", "edit", JOB, "--schedule", schedule_text(every), "--script", SCRIPT_NAME],
               capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise TimerError(f"cron job {JOB} not edited: {(done.stderr or done.stdout).strip()[-200:]}")
    return True


def state_path(machine_path):
    return Path(machine_path).expanduser().parent / "reconcile.json"


def last(machine_path):
    """The epoch time of the last reconcile, or None (no reconcile yet, or a file that cannot be read)."""
    try:
        value = json.loads(state_path(machine_path).read_text())["last"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def record(machine_path, at):
    path = state_path(machine_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"last": at}))
    temporary.replace(path)


def overdue(last_at, now, every):
    """True when more than twice the interval (minutes) has passed since the last reconcile."""
    return last_at is not None and now - last_at > GAP_FACTOR * every * 60
