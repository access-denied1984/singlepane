"""Which of our open PRs have review comments nobody has answered yet, so that `tick` can start a fix run for them.

A thread needs attention when it is unresolved and its last comment is not ours; a comment edited since is new
again (its id stays, its text does not). A fix run does not always reply
(a thread fixed as asked has no reply, the commit answers it), so what a run has seen is kept per PR in a state file:
`{pr: {thread id: id of its last comment}}`. A PR that already has a run but no entry yet is only recorded (it was
handled before this queue existed). A finished run (PUBLISHED, DECLINED, MERGED) is archived to make room for the new
one; an active run is left alone.
"""
import json
from pathlib import Path

from . import handover

DONE = ("PUBLISHED", "DECLINED", "MERGED", "SYNCED")


def attention(feedback, me):
    """`{thread id: last comment id}` of the unresolved threads whose last comment is by somebody else."""
    out = {}
    for thread in feedback["threads"]:
        comments = thread["comments"]["nodes"]
        last = comments[-1] if comments else None
        if last and (last.get("author") or {}).get("login", "").lower() != me.lower():
            value = str(last.get("databaseId") or last.get("id") or last["createdAt"])
            edited = max((c.get("lastEditedAt") or "" for c in comments), default="")
            out[thread["id"]] = f"{value}@{edited}" if edited else value   # an edit is new; unedited keeps the old form
    return out


def pending(prs, feedback, me, seen, run_phase, project=None):
    """`(to_start, seen')`: the PRs to start a fix run on, and the state to keep. `prs` are our open PR numbers,
    `feedback(number)` the PR with its unresolved threads, `run_phase(number)` the phase of its fix run or None.
    `project`: the project they belong to; one the engine serves (core/handover.py) starts nothing."""
    seen = {k: dict(v) for k, v in seen.items()}
    start = []
    if project is not None and handover.handed_over(project):
        return start, seen
    for number in prs:
        waiting = attention(feedback(number), me)
        phase = run_phase(number)
        key = str(number)
        if key not in seen and phase is not None:
            seen[key] = waiting                  # handled before: remember what is there, start nothing
            continue
        if not waiting or phase is not None and phase not in DONE:
            continue
        new = {t: c for t, c in waiting.items() if seen.get(key, {}).get(t) != c}
        if new:
            start.append(number)
            seen[key] = waiting
    return start, seen


def archive(state_dir, run_id, stamp):
    """Moves a finished run (and its assessment) aside so the same PR can get a new fix run."""
    base = Path(state_dir) / "kanban"
    target = base / "archive"
    target.mkdir(exist_ok=True)
    for name in (f"{run_id}.json", f"{run_id}.assessment.json"):
        if (base / name).exists():
            (base / name).rename(target / f"{stamp}-{name}")


def restore(state_dir, run_id, stamp):
    """Undoes `archive` after a fix run that could not start."""
    base = Path(state_dir) / "kanban"
    for name in (f"{run_id}.json", f"{run_id}.assessment.json"):
        old = base / "archive" / f"{stamp}-{name}"
        if old.exists() and not (base / name).exists():
            old.rename(base / name)


def load(path):
    path = Path(path)
    return json.loads(path.read_text()) if path.exists() else {}


def save(path, seen):
    Path(path).write_text(json.dumps(seen))
