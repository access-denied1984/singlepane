"""The owner's controls: one machine file (`controls.json` beside the machine config, not git) that the desktop tab
edits and the harness reads on every pass.

- `queue`: what `tick` takes cards from, in order: `{"kind": "epic", "project", "name"}` (its cards in the tracker's
  `blocks` order) or `{"kind": "card", "project", "number"}`.
- `jobs`: what the agents do by themselves, each on or off (JOBS).
- `approvals`: per action, `ask` (a question with buttons on the corkboard, the action waits) or `auto` (APPROVALS).
- `stopped`: the board tasks `harness stop-all` stopped, so `harness start` resumes exactly those.
- `skip`: cards the harness never takes from an epic, such as frontend cards (another team's area).

When to take new cards and how many at once stay in the work mode (modes.py).
"""
import json
from pathlib import Path

JOBS = {
    "review_colleagues": False,   # review colleagues' PRs where the owner is a reviewer (drafts only)
    "pr_fixes": True,             # fix and answer review comments on our PRs
    "comments_to_me": False,      # comments to the owner on GitHub and in the tracker -> the corkboard
    "stack_sync": True,           # merge a lower PR's new commits into the PRs stacked on it
}
APPROVALS = {
    "merge": "ask",               # merge a PR
    "post_review": "ask",         # post a review on a colleague's PR
    "publish_fixes": "auto",      # push fixes and reply to reviewers on our PRs
    "open_pr": "auto",            # open the PR of a finished card
    "tracker_move": "auto",       # move a card between tracker columns
}
CHOICES = ("ask", "auto")
WORKS = ("pr_fixes", "cards")       # what tick takes next, most urgent first (colleague reviews join when tick runs them)
POLICY = {
    "priority": list(WORKS),        # the order tick fills free slots in
    "on_comment": "ask",            # a new comment on our PR: `ask` (the owner decides each publish) or `fix` (auto)
}
ON_COMMENT = ("ask", "fix")


class ControlsError(Exception):
    pass


def defaults():
    return {"queue": [], "jobs": dict(JOBS), "approvals": dict(APPROVALS), "stopped": [], "skip": [],
            "policy": {"priority": list(POLICY["priority"]), "on_comment": POLICY["on_comment"]}}


def load(path):
    """The controls in force: the file over the defaults; a missing or broken file gives the defaults."""
    out = defaults()
    try:
        stored = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return out
    out["queue"] = list(stored.get("queue") or [])
    out["jobs"].update({k: v for k, v in (stored.get("jobs") or {}).items() if k in JOBS})
    out["approvals"].update({k: v for k, v in (stored.get("approvals") or {}).items() if k in APPROVALS})
    out["stopped"] = list(stored.get("stopped") or [])
    out["skip"] = list(stored.get("skip") or [])
    policy = stored.get("policy") or {}
    priority = policy.get("priority")
    if isinstance(priority, list) and sorted(priority) == sorted(WORKS):
        out["policy"]["priority"] = list(priority)
    if policy.get("on_comment") in ON_COMMENT:
        out["policy"]["on_comment"] = policy["on_comment"]
    return out


def check_skip(skip):
    """Cards the harness never takes from an epic (another team's area, e.g. frontend): `{"project", "number"}`."""
    if not isinstance(skip, list):
        raise ControlsError("skip must be a list")
    out = set()
    for entry in skip:
        if not isinstance(entry, dict) or not isinstance(entry.get("project"), str) or not entry["project"] \
                or not isinstance(entry.get("number"), int) or isinstance(entry["number"], bool):
            raise ControlsError(f"skip entry is a project and a card number: {entry!r}")
        out.add((entry["project"], entry["number"]))
    return [{"project": p, "number": n} for p, n in sorted(out)]


def skipped_cards(current, project):
    return {e["number"] for e in current.get("skip") or [] if e["project"] == project}


def check_queue(queue):
    if not isinstance(queue, list):
        raise ControlsError("queue must be a list")
    seen = set()
    for entry in queue:
        if not isinstance(entry, dict) or not isinstance(entry.get("project"), str) or not entry["project"]:
            raise ControlsError(f"queue entry needs a project: {entry!r}")
        if entry.get("kind") == "epic" and isinstance(entry.get("name"), str) and entry["name"].strip():
            key = ("epic", entry["project"], entry["name"])
            clean = {"kind": "epic", "project": entry["project"], "name": entry["name"]}
        elif entry.get("kind") == "card" and isinstance(entry.get("number"), int) and not isinstance(entry["number"], bool):
            key = ("card", entry["project"], entry["number"])
            clean = {"kind": "card", "project": entry["project"], "number": entry["number"]}
        else:
            raise ControlsError(f"queue entry is an epic with a name or a card with a number: {entry!r}")
        if key in seen:
            raise ControlsError(f"queue lists {entry!r} twice")
        seen.add(key)
        yield clean


def check_policy(policy):
    if not isinstance(policy, dict) or set(policy) - set(POLICY):
        raise ControlsError(f"policy has only {', '.join(POLICY)}")
    priority = policy.get("priority")
    if priority is not None and (not isinstance(priority, list) or sorted(priority) != sorted(WORKS)):
        raise ControlsError(f"priority lists each of {', '.join(WORKS)} once, most urgent first")
    if policy.get("on_comment") not in (None, *ON_COMMENT):
        raise ControlsError(f"on_comment is one of {', '.join(ON_COMMENT)}")
    return policy


def update(path, *, queue=None, jobs=None, approvals=None, stopped=None, skip=None, policy=None):
    """Validates the change, merges it into the file and writes it atomically; a bad value writes nothing."""
    current = load(path)
    if queue is not None:
        current["queue"] = list(check_queue(queue))
    for name, value in (jobs or {}).items():
        if name not in JOBS or not isinstance(value, bool):
            raise ControlsError(f"job {name!r} is one of {', '.join(JOBS)} and is true or false")
        current["jobs"][name] = value
    for name, value in (approvals or {}).items():
        if name not in APPROVALS or value not in CHOICES:
            raise ControlsError(f"approval {name!r} is one of {', '.join(APPROVALS)} and is ask or auto")
        current["approvals"][name] = value
    if stopped is not None:
        current["stopped"] = sorted(set(stopped))
    if skip is not None:
        current["skip"] = check_skip(skip)
    if policy is not None:
        current["policy"].update(check_policy(policy))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2))
    tmp.replace(path)
    return current


def project_queue(queue, project):
    """The queue entries of one project, in order."""
    return [entry for entry in queue if entry["project"] == project]
