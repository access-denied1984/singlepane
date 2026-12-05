"""The tasks of an epic delivered into the epic's own branch (the setting `epic_branch`).

What is kept, and where: the epic and its branch are chosen once, by whichever comes first (the first member's step `branch`, the epic's own steps), and
journalled in the epic's journal as `{target, epic_branch}`; every reader uses that pair. That a member is in the epic branch is the delivering entry of
the member's own journal (`data.target` = the epic branch, `data.merged` = the commit now on it): nothing else records it.

`Route` is what the facts of a task read: where its base is (the epic branch), who may still hold it back (the blockers inside the epic wait for each
other, never stack), which earlier member of the epic has not been delivered yet. One lock per epic orders the choice of the pair and every delivery.
"""
import fcntl
from contextlib import contextmanager
from pathlib import Path

from ..adapters.github.git_tools import slug
from . import targets
from .journal import Journal, state_root

EPIC = "epic"                  # the `works_on` of the workflows that work on an epic
FALLBACK_PREFIX = "epic-"      # the journal prefix of an epic when no workflow of the settings works on epics


def enabled(engine):
    return bool(engine.loaded.repository_value(engine.repository, "epic_branch"))


def journal_name(engine, epic):
    """The journal of an epic: the prefix of the first workflow of the settings that works on epics, else `epic-`."""
    loaded = engine.loaded
    from .refs import workflow_names
    for name in workflow_names(loaded, engine.repository):
        if loaded.workflow_value(engine.repository, name, "works_on") == EPIC:
            return name, f"{loaded.workflow_value(engine.repository, name, 'prefix') or FALLBACK_PREFIX}{epic}"
    return None, f"{FALLBACK_PREFIX}{epic}"


def journal(engine, epic):
    workflow, name = journal_name(engine, epic)
    return Journal(engine.repository, name, engine.state, first={"workflow": workflow} if workflow else None)


@contextmanager
def lock(engine, epic):
    """The per-epic lock: `<state>/locks/<repository>/epic-<number>.lock`, one for the choice of the pair and every delivery into or of the epic."""
    root = Path(engine.state) if engine.state is not None else state_root()
    path = root / "locks" / engine.repository / f"epic-{epic}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def pair(engine, epic):
    """`(target, branch)` the epic's journal recorded, else None."""
    found = next((e for e in reversed(journal(engine, epic).read()) if "epic_branch" in e and "target" in e and "step" not in e), None)
    return (found["target"], found["epic_branch"]) if found else None


def choose(engine, ref, epic):
    """The epic's `(target, branch)`: the recorded pair, else made now, under the lock, from the repository's target and `epic_branch_name`, and journalled.
    `NoTarget` when the target cannot be known."""
    with lock(engine, epic):
        chosen = pair(engine, epic)
        if chosen:
            return chosen
        loaded = engine.loaded
        target = targets.of_settings(loaded, engine.repository, ref.workflow, engine.git, engine.host)
        name = loaded.repository_value(engine.repository, "epic_branch_name").format(number=epic, slug=slug(engine.tracker.task(epic).title))
        journal(engine, epic).append({"target": target, "epic_branch": name, "source": "engine"})
        return target, name


def delivering(entry):
    """Whether `entry` is the finished delivery of a delivering step."""
    from .run import STEPS      # run imports this module
    spec = STEPS.get(entry.get("step"))
    return bool(spec and spec.delivers and entry.get("result") == "ok")


def delivered_into(engine, entries, branch, local):
    """Whether the journal `entries` holds a delivery into `branch`: `ok` of a delivering step with `data.target` the branch and, in a local workflow, `data.merged`
    in the local branch (a host merge made the commit on the remote: the entry is its read-back)."""
    for entry in entries:
        data = entry.get("data") or {}
        if delivering(entry) and data.get("target") == branch and (not local or not data.get("merged") or engine.git.contains(data["merged"], branch, False)):
            return True
    return False


def epic_delivered(engine, epic, chosen, local):
    """The epic is delivered: its journal has the `ok` of a delivering step, or (killed before it) the head its delivering step started with is in the target."""
    from .run import STEPS
    entries = journal(engine, epic).read()
    if any(delivering(e) for e in entries):
        return True
    if not chosen:
        return False
    base_from = "local" if local else "remote"
    ref = targets.ref_of(engine.loaded.repository_value(engine.repository, "remote"), chosen[0], base_from)
    return any(STEPS.get(e.get("started")) and STEPS[e["started"]].delivers and e.get("head") and engine.git.contains(e["head"], ref, False) for e in entries)


class Route:
    """What the epic of a task says to its facts."""

    def __init__(self, engine, ref, epic, chosen, members, local):
        self.engine, self.ref, self.epic, self.members, self.local = engine, ref, epic, members, local
        self.target, self.branch = chosen if chosen else ("", "")

    def _entries(self, number):
        return Journal(self.engine.repository, f"{self.ref.prefix}{number}", self.engine.state).read()

    def member(self, number):
        return number in self.members

    def delivered(self, number):
        """The member `number` is delivered into the epic branch."""
        return bool(self.branch) and delivered_into(self.engine, self._entries(number), self.branch, self.local)

    def done(self, number):
        """A task outside the epic (local workflows): its journal has a delivery whose commit is in the branch it was delivered into."""
        return any(delivering(e) and (e.get("data") or {}).get("merged") and self.engine.git.contains(e["data"]["merged"], e["data"]["target"], False)
                   for e in self._entries(number))

    def earlier_pending(self, number):
        """An earlier member of the epic (blockers first, ties by number) is open and not in the epic branch."""
        from .works_on import dependency_order      # works_on imports this module
        order = dependency_order(self.engine.tracker, list(self.members))
        return number in order and any(not self.delivered(n) for n in order[:order.index(number)])

    def ready(self):
        """The epic branch exists where the workflow reads its base from."""
        return bool(self.branch) and self.engine.git.branch_head(self.branch, "local" if self.local else "remote") is not None


def route(engine, ref, number, local):
    """The `Route` of task `number`: None when `epic_branch` is off, the task has no epic, its epic is not in the tracker's queue or is delivered already."""
    if not enabled(engine):
        return None
    epic = engine.tracker.epic_of(number)
    if epic is None or epic not in {task.number for task in engine.tracker.queue_candidates()}:
        return None
    chosen = pair(engine, epic)
    if epic_delivered(engine, epic, chosen, local):
        return None
    members = tuple(n for n in engine.tracker.epic_tasks(epic) if engine.tracker.task(n).state == "open")
    return Route(engine, ref, epic, chosen, members, local)


def recheck(ctx):
    """Under the epic's lock, right before a member's delivery: `(result, reason)` when it must not be made (`changed`: the epic was delivered or the branch
    the work was checked against is another; `wait`: an earlier member is not in yet), else None."""
    found = route(ctx.engine, ctx.ref, ctx.task.number, ctx.local())
    if found is None:
        return "changed", "the epic of the task is delivered (or no longer in the queue)"
    if found.branch != ctx.facts.wanted:
        return "changed", f"the task works against {ctx.facts.wanted}, its epic's branch is {found.branch or 'not chosen'}"
    if found.earlier_pending(ctx.task.number):
        return "wait", "an earlier member of the epic is not in its branch yet"
    return None


def checkout_of(engine, branch):
    """The worktree an epic branch's merges update, where it exists (None: not made yet)."""
    return engine.git.worktree_of(branch)
