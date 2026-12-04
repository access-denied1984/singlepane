"""The owner's controls: one machine file (`controls.json` beside the machine config, not git) that the desktop tab
edits and the harness reads on every pass.

- the owner's queue (what `tick` takes cards from, in order: `{"kind": "epic", "project", "name"}` or
  `{"kind": "card", "project", "number"}`) is not here: it lives in the queue store (queue_intents.py). A file that
  still has a `queue` key is reported by `doctor`; `check_queue` validates a queue the desktop tab sends.
- `jobs`: what the agents do by themselves, each on or off (JOBS).
- `approvals`: per action, `ask` (a question with buttons on the corkboard, the action waits) or `auto` (APPROVALS).
- `skip`: cards the harness never takes from an epic, such as frontend cards (another team's area).

When to take new cards and how many at once stay in the work mode (modes.py).
"""
import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
from . import modes
from .queue_store import REACTION

JOBS = {
    "review_colleagues": False,   # review colleagues' PRs where the owner is a reviewer (drafts only): the `colleague_review` entries start only while it is on; on a machine that did not run `queue adopt colleague-reviews` it also resumes and pauses the cron job `pr-review-colleagues`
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
    return {"jobs": dict(JOBS), "approvals": dict(APPROVALS), "skip": [], "max_active": None,
            "policy": {"priority": list(POLICY["priority"]), "on_comment": POLICY["on_comment"]}}


def _stored(path):
    try:
        stored = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return stored if isinstance(stored, dict) else {}


def overrides(path):
    try:
        stored = json.loads(Path(path).read_text())
        value = stored.get("per_project", {})
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def leftover_stopped(path):
    """The `stopped` ids the removed Stop all left in the file, or None when it holds none (owner_stop.py unblocks them)."""
    try:
        value = json.loads(Path(path).read_text()).get("stopped")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, list) else None


def load(path, project=None):
    """The controls in force: the file over the defaults; a missing or broken file gives the defaults."""
    out = defaults()
    try:
        stored = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return out
    out["jobs"].update({k: v for k, v in (stored.get("jobs") or {}).items() if k in JOBS})
    out["approvals"].update({k: v for k, v in (stored.get("approvals") or {}).items() if k in APPROVALS})
    out["skip"] = list(stored.get("skip") or [])
    policy = stored.get("policy") or {}
    priority = policy.get("priority")
    if isinstance(priority, list) and sorted(priority) == sorted(WORKS):
        out["policy"]["priority"] = list(priority)
    if policy.get("on_comment") in ON_COMMENT:
        out["policy"]["on_comment"] = policy["on_comment"]
    if project is not None:
        own = overrides(path).get(project, {})
        if isinstance(own, dict):
            for group, allowed in (("jobs", JOBS), ("approvals", APPROVALS)):
                values = own.get(group, {})
                if isinstance(values, dict):
                    out[group].update({k: v for k, v in values.items() if k in allowed})
            policy = own.get("policy", {})
            if isinstance(policy, dict) and policy.get("on_comment") in ON_COMMENT:
                out["policy"]["on_comment"] = policy["on_comment"]
            if isinstance(policy, dict) and isinstance(policy.get("priority"), list) and sorted(policy["priority"]) == sorted(WORKS):
                out["policy"]["priority"] = list(policy["priority"])
            limit = own.get("max_active")
            if type(limit) is int and 1 <= limit <= modes.MAX_ACTIVE:
                out["max_active"] = limit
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
            if entry.get("origin") == REACTION:
                clean["origin"] = REACTION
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
    if priority is not None and (not isinstance(priority, list) or len(priority) != len(WORKS) or
                                 any(not isinstance(item, str) or item not in WORKS for item in priority) or
                                 len(set(priority)) != len(WORKS)):
        raise ControlsError(f"priority lists each of {', '.join(WORKS)} once, most urgent first")
    if policy.get("on_comment") not in (None, *ON_COMMENT):
        raise ControlsError(f"on_comment is one of {', '.join(ON_COMMENT)}")
    return policy


@contextmanager
def locked(path):
    """An exclusive `flock` beside the file: the read, the change and the write of one update are not interleaved with
    another process's."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def update(path, *, jobs=None, approvals=None, skip=None, policy=None, project=None, reset=None, max_active=None):
    """Validates the change, merges it into the file and writes it atomically under a lock shared by every writer; a bad
    value writes nothing."""
    with locked(path):
        return _update(path, jobs=jobs, approvals=approvals, skip=skip, policy=policy,
                       project=project, reset=reset, max_active=max_active)


def _update(path, *, jobs, approvals, skip, policy, project, reset, max_active):
    current = load(path)
    per_project = overrides(path)
    left = leftover_stopped(path)
    if left is not None:      # ids of the removed Stop all, kept until owner_stop.unblock_leftovers has run
        current["stopped"] = left
    if project is not None and (not isinstance(project, str) or not project):
        raise ControlsError("project must be a non-empty name")
    if reset is not None and (project is None or not isinstance(reset, list)):
        raise ControlsError("reset requires a project and a list of fields")
    fields = {f"{group}.{name}" for group, names in (("jobs", JOBS), ("approvals", APPROVALS),
                                                     ("policy", POLICY)) for name in names} | {"max_active"}
    if any(not isinstance(field, str) or field not in fields for field in (reset or [])):
        raise ControlsError("reset contains an unknown project field")
    if project is not None and skip is not None:
        raise ControlsError("skip is not a per-project control")
    if max_active is not None and (project is None or type(max_active) is not int or not 1 <= max_active <= modes.MAX_ACTIVE):
        raise ControlsError(f"max_active requires a project and an integer from 1 to {modes.MAX_ACTIVE}")
    if any(value is not None and not isinstance(value, dict) for value in (jobs, approvals)):
        raise ControlsError("jobs and approvals must be objects")
    if policy is not None:
        check_policy(policy)
    if project is not None and policy is not None and "on_comment" in policy and policy["on_comment"] not in ON_COMMENT:
        raise ControlsError(f"on_comment is one of {', '.join(ON_COMMENT)}")
    own = per_project.get(project, {}) if project is not None else {}
    if not isinstance(own, dict):
        raise ControlsError("invalid project controls")
    target = current if project is None else dict(own)
    if project is not None:
        for group in ("jobs", "approvals", "policy"):
            if not isinstance(target.get(group, {}), dict):
                raise ControlsError("invalid project controls")
            target[group] = dict(target.get(group, {}))
    for name, value in (jobs or {}).items():
        if name not in JOBS or not isinstance(value, bool):
            raise ControlsError(f"job {name!r} is one of {', '.join(JOBS)} and is true or false")
        target["jobs"][name] = value
    for name, value in (approvals or {}).items():
        if name not in APPROVALS or value not in CHOICES:
            raise ControlsError(f"approval {name!r} is one of {', '.join(APPROVALS)} and is ask or auto")
        target["approvals"][name] = value
    if skip is not None:
        current["skip"] = check_skip(skip)
    if policy is not None:
        target["policy"].update(check_policy(policy))
    if max_active is not None:
        target["max_active"] = max_active
    if project is not None:
        for field in reset or []:
            if field == "max_active":
                target.pop(field, None)
            else:
                group, name = field.split(".")
                target[group].pop(name, None)
        own = {group: values for group, values in target.items() if values}
        if own:
            per_project[project] = own
        else:
            per_project.pop(project, None)
    current["per_project"] = per_project
    path = Path(path)
    legacy = _stored(path).get("queue")
    if legacy is not None:      # an owner's queue not moved yet is kept, never dropped by an unrelated change (doctor reports it)
        current["queue"] = legacy
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2))
    tmp.replace(path)
    return current


def project_queue(queue, project):
    """The queue entries of one project, in order."""
    return [entry for entry in queue if entry["project"] == project]
