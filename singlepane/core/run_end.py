"""The end of a run (merged, declined, removed): the project's `on_run_end` commands in the run's worktree, then every
process that lives in the worktree is stopped (an Nx daemon or a compose stand started by the run outlives it).

The stage is recorded on the run, `run_end {state, failures, error, failed}`, `state` one of `started`,
`commands_done`, `processes_stopped`, `done`; each call goes on from the recorded state, so an interruption repeats only
the stage it was in. The commands are therefore run at least once: a restart between the commands and the record
that they ran runs them again, so every command must be safe to run twice. A command that fails or runs past
`limits.run_end.timeout` is recorded, the processes are stopped all the same, and the stage is tried again by the next
reconcile pass; after `limits.run_end.retries` failed passes the run is routed to `orphans.on_unsafe` and the stage is
`done` with `failed` set (it is not tried again).
"""
import os
import signal
import subprocess
from pathlib import Path

from . import kanban_run, orphan_route

STATES = ("started", "commands_done", "processes_stopped", "done")
TAIL = 500


def pending(s):
    """The run ended (or is being removed) and its end is not done: what the reconcile pass still owes it. The roles
    after a merge work on the merged target, so the end waits for them. A run whose worktree is gone has nothing to
    run commands in or to stop, so it owes nothing."""
    return s.get("phase") in kanban_run.RUN_END_PHASES and not s.get("after_merge") \
        and bool(s.get("worktree")) and Path(s["worktree"]).is_dir() and (s.get("run_end") or {}).get("state") != "done"


def run_command(command, worktree, timeout):
    """None when the command succeeded, else what went wrong. A command that runs past `timeout` is killed with
    everything it started in its process group."""
    proc = subprocess.Popen(["bash", "-c", command], cwd=str(worktree), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, start_new_session=True)
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        return f"`{command}` timed out after {timeout} s"
    if proc.returncode:
        return f"`{command}` exit {proc.returncode}: {(output or '').strip()[-TAIL:]}"
    return None


def run_commands(project, worktree):
    """The first error of the project's `on_run_end` commands (the rest do not run), None when all succeeded or the
    run has no worktree any more."""
    if not worktree or not Path(worktree).is_dir():
        return None
    for command in project.on_run_end:
        error = run_command(command, worktree, project.workflow.limits.run_end.timeout)
        if error:
            return error
    return None


def step(project, state_dir, s, pick=None):
    """Takes the run's end as far as it goes now and returns the record. A failed pass leaves the stage to the next
    one (see the module)."""
    s = kanban_run.load(state_dir, s["id"], project)
    retries = project.workflow.limits.run_end.retries

    def save(**fields):
        kanban_run.write(state_dir, s, run_end={"failures": 0, **(s.get("run_end") or {}), **fields})

    state = (s.get("run_end") or {}).get("state") or "started"
    if state == "started":
        save(state="started")
        error = run_commands(project, s.get("worktree"))
        if error:
            if s.get("worktree") and Path(s["worktree"]).exists():
                kanban_run.stop_processes_in(s["worktree"])     # what the failed command left
            failures = s["run_end"]["failures"] + 1
            if failures < retries:
                save(state="started", failures=failures, error=error)
            else:
                save(state="done", failures=failures, error=error, failed=True)
                orphan_route.route(project, state_dir, s, [f"the end of the run failed {failures} times: {error}"], pick)
            return s["run_end"]
        save(state="commands_done", error=None)
        state = "commands_done"
    if state == "commands_done":
        if s.get("worktree") and Path(s["worktree"]).exists():
            kanban_run.stop_processes_in(s["worktree"])
        save(state="processes_stopped")
    save(state="done")
    return s["run_end"]
