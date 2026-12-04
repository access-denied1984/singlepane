"""The current step of each live run, for `status` and for the board.

A run's record (`kanban_run`, schema 2) holds its `step` (`name`, `since`, `expect`) and its attempts. `rows` lists
the runs that are not over as `{run, project, card, step, since, expect, attempt}`; `sync_title` shows the step on
the run's last board task while no agent works on it: the title is prefixed `[<step>]`, and the prefix goes when an
agent starts or the run ends.
"""
import json
import re
import subprocess

from . import kanban_run

ENDED = ("DECLINED", "SYNCED", "NO_CHANGES", "PREPARE_FAILED", "REVIEWED", "REMOVED")      # nothing left to do, nothing to reconcile
OVER = (*ENDED, "MERGED")
AGENT = "agent:"
RUN_END = "run_end"
# the steps a run writes (`kanban_run.write(step=...)`) that can stand in a title; an agent's step and the end are not
SHOWN = ("verify", "push", "pr_open", "review_limit", "merge_wait", "merging")
PREFIX = re.compile(r"^\[(?:%s)\] " % "|".join(SHOWN))
RUNNING = "running"
UNREACHABLE = (OSError, subprocess.SubprocessError, ValueError, KeyError, kanban_run.KanbanError)


def row(s, project):
    step = s.get("step") or {}
    last = (s.get("attempts") or [None])[-1]
    attempt = last and {"attempt": last.get("attempt"), "role": last.get("role"), "state": last.get("state"),
                        "board_task": last.get("board_task")}
    return {"run": s["id"], "project": project, "card": s.get("card"), "step": step.get("name"),
            "since": step.get("since"), "expect": kanban_run.expect_name(step.get("expect")), "attempt": attempt}


def rows(project, state_dir):
    """One row per run of the state dir that is not over; a file that cannot be read is skipped."""
    out = []
    for path in kanban_run.run_files(state_dir):
        try:
            s = kanban_run.upgrade(json.loads(path.read_text()))
        except (OSError, ValueError):
            continue
        if not isinstance(s, dict) or s.get("phase") in OVER:
            continue
        s.setdefault("id", path.stem)
        out.append(row(s, project))
    return out


def line(r):
    """The row as one line of `status`."""
    since = r["since"][5:16].replace("T", " ") if r["since"] else "-"
    card = f"#{r['card']}" if r["card"] is not None else "-"
    last = r["attempt"]
    tried = f"attempt {last['attempt']} ({last['role'] or '?'}, {last['state']})" if last else "no attempt"
    return f"{r['project']}/{r['run']} {card}: {r['step'] or '-'} since {since}; waits for {r['expect'] or '-'}; {tried}"


def shown_step(s):
    """The step the run's board task shows: the run's step while it is not an agent's and the run is not over."""
    name = (s.get("step") or {}).get("name")
    return name if name in SHOWN and s.get("phase") not in OVER else None


def titled(title, step):
    """`title` without the prefix of an earlier step, and with `[step]` in front when `step` is shown."""
    bare = PREFIX.sub("", title, count=1)
    return f"[{step}] {bare}" if step in SHOWN else bare


def retitle(task, step):
    """Gives the board task the title that shows `step` (none: no step). False when nothing was settled: the board
    cannot be reached, shows no title, or an agent holds the task that would get a prefix."""
    try:
        found = kanban_run.board_task(task)["task"]
        title = found.get("title")
        if title is None or (step and found.get("status") == RUNNING):
            return False
        wanted = titled(title, step)
        if wanted != title:
            kanban_run.kanban("edit", task, "--title", wanted)
    except UNREACHABLE:
        return False
    return True


def owes_title(s):
    """Whether the run's board task still shows a step the run no longer has (a prefix that could not be taken off)."""
    return (s.get("titled") or {}).get("step") != shown_step(s) and bool((s.get("titled") or {}).get("step"))


def sync_title(state_dir, s):
    """Makes the title of the run's last board task show the step of the run (see the module); a task that an
    earlier step prefixed and that is no longer the last one is cleaned too. The step shown is kept on the run
    (`titled`), so a step already on the board costs no board call; what cannot be settled is looked at again by
    the next call."""
    if not s.get("tasks"):
        return
    task, step = s["tasks"][-1], shown_step(s)
    done = s.get("titled") or {}
    if (task, step) == (done.get("task"), done.get("step")) or (step is None and done.get("step") is None):
        return
    if done.get("step") and done.get("task") != task and not retitle(done["task"], None):
        return
    if retitle(task, step):
        kanban_run.write(state_dir, s, titled={"task": task, "step": step})
