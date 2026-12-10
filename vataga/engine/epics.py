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
from .ports import subject_id

EPIC = "epic"                  # the `works_on` of the workflows that work on an epic
FALLBACK_PREFIX = "epic-"      # the journal prefix of an epic when no workflow of the settings works on epics


def enabled(engine):
    return bool(engine.loaded.repository_value(engine.repository, "epic_branch"))


def journal_name(engine, epic):
    """The journal of an epic: the prefix of the first workflow of the settings that works on epics, else `epic-`."""
    loaded = engine.loaded
    from .refs import enabled, workflow_names
    for name in enabled(loaded, engine.repository) + workflow_names(loaded, engine.repository):      # the enabled workflows first
        if loaded.workflow_value(engine.repository, name, "works_on") == EPIC:
            return name, f"{loaded.workflow_value(engine.repository, name, 'prefix') or FALLBACK_PREFIX}{epic}"
    return None, f"{FALLBACK_PREFIX}{epic}"


def journal(engine, epic):
    workflow, name = journal_name(engine, epic)
    return Journal(engine.repository, name, engine.state, first={"workflow": workflow} if workflow else None)


@contextmanager
def lock(engine, epic):
    """The per-epic lock: `<state>/locks/<repository>/epic-<id>.lock`, one for the choice of the pair and every delivery into or of the epic."""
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


def recorded_target(entries):
    """The target journalled for an epic without its own branch (`{target}` alone: no step, no branch pair, no merge in it), else None."""
    found = next((e for e in reversed(entries) if "target" in e and not {"step", "started", "epic_branch"} & e.keys()), None)
    return found["target"] if found else None


CHECKOUT = "checkout target"


def checkout_entry(entries):
    """`{head, folder}` of the run's latest `checkout target` that is still there (no `cleanup: ok` after it), else None."""
    for entry in reversed(entries):
        if entry.get("step") == "cleanup" and entry.get("result") == "ok":
            return None
        if entry.get("step") == CHECKOUT and entry.get("result") == "ok" and (entry.get("data") or {}).get("folder"):
            return entry["data"]
    return None


def choose(engine, ref, epic):
    """The epic's `(target, branch)`: the recorded pair, else made now, under the lock, from the repository's target and `epic_branch_name`, and journalled.
    `NoTarget` when the target cannot be known."""
    with lock(engine, epic):
        chosen = pair(engine, epic)
        if chosen:
            return chosen
        loaded = engine.loaded
        target = targets.of_settings(loaded, engine.repository, ref.workflow, engine.git, engine.host)
        name = loaded.repository_value(engine.repository, "epic_branch_name").format(number=epic, slug=slug(engine.tracker.epic(epic).title))
        journal(engine, epic).append({"target": target, "epic_branch": name, "source": "engine"})
        return target, name


def flow_of(engine):
    """A `Flow` of the repository's settings, to ask the tags of a step."""
    from . import run, refs      # run imports this module
    name = engine.workflow.name if engine.workflow is not None else next(iter(refs.enabled(engine.loaded, engine.repository)))
    return run.workflow_of(engine, refs.Ref(engine.repository, name, ""))


def delivering(flow, entry):
    """Whether `entry` is the finished delivery of a delivering step of `flow`."""
    return bool("delivers" in flow.tags(entry.get("step")) and entry.get("result") == "ok")


def delivered_into(engine, entries, branch, local):
    """Whether the journal `entries` holds a delivery into `branch`: `ok` of a delivering step with `data.target` the branch and, in a local workflow, `data.merged`
    in the local branch (a host merge made the commit on the remote: the entry is its read-back)."""
    flow = flow_of(engine)
    for entry in entries:
        data = entry.get("data") or {}
        if delivering(flow, entry) and data.get("target") == branch and (not local or not data.get("merged") or engine.git.contains(data["merged"], branch, False)):
            return True
    return False


def epic_delivered(engine, epic, chosen, local):
    """The epic is delivered: its journal has the `ok` of a delivering step, or (killed before it) the head its delivering step started with is in the target."""
    entries, flow = journal(engine, epic).read(), flow_of(engine)
    if any(delivering(flow, e) for e in entries):
        return True
    if not chosen:
        return False
    base_from = "local" if local else "remote"
    ref = targets.ref_of(engine.loaded.repository_value(engine.repository, "remote"), chosen[0], base_from)
    return any("delivers" in flow.tags(e.get("started")) and e.get("head") and engine.git.contains(e["head"], ref, False) for e in entries)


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
        flow = flow_of(self.engine)
        return any(delivering(flow, e) and (e.get("data") or {}).get("merged") and self.engine.git.contains(e["data"]["merged"], e["data"]["target"], False)
                   for e in self._entries(number))

    def earlier_pending(self, number):
        """An earlier member of the epic (blockers first, ties by number) is open and not in the epic branch."""
        from .works_on import dependency_order      # works_on imports this module
        order = dependency_order(self.engine.tracker, list(self.members))
        return number in order and any(not self.delivered(n) for n in order[:order.index(number)])

    def ready(self):
        """The epic branch exists where the workflow reads its base from."""
        return bool(self.branch) and self.engine.git.branch_head(self.branch, "local" if self.local else "remote") is not None


def in_queue(engine, ref, number, epic, chosen):
    """Whether the task goes with its epic: a task that already works against the epic's branch does, whatever the take or the order became since;
    another one when the queue takes the epic: it is named (`queue.take = "order"`), else it is in the queue status."""
    from . import take
    if chosen and any((e.get("data") or {}).get("epic_branch") == chosen[1] for e in Journal(engine.repository, f"{ref.prefix}{number}", engine.state).read()):
        return True
    if take.mode(engine.loaded, engine.repository) == take.ORDER:
        return epic in take.named_ids(engine.loaded, engine.repository)
    return epic in {entry.epic.id for entry in engine.tracker.queue() if entry.kind == "epic"}


def route(engine, ref, number, local):
    """The `Route` of task `number`: None when `epic_branch` is off, the task has no epic, the queue does not take its epic (and the task has not begun against its branch) or the epic is delivered already."""
    if not enabled(engine):
        return None
    epic = engine.tracker.epic_of(number)
    if epic is None:
        return None
    chosen = pair(engine, epic)
    if not in_queue(engine, ref, number, epic, chosen):
        return None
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


# ---- the epic itself

def members_in(engine, branch, head, local):
    """The numbers of the tasks whose own journal holds a delivery into `branch` (`data.target`) of a commit (`data.merged`) that `head` has: the tasks of the
    epic that are in it, removed ones and closed ones included. The journals of the repository are read; nothing else records it."""
    from .refs import of_name
    flow = flow_of(engine)
    found = []
    for repository, name in Journal.all(engine.state):
        if repository != engine.repository:
            continue
        try:
            ref = of_name(engine.loaded, repository, name)
        except ValueError:
            continue
        if engine.loaded.workflow_value(repository, ref.workflow, "works_on") != "task":
            continue
        for entry in Journal(repository, name, engine.state).read():
            data = entry.get("data") or {}
            if delivering(flow, entry) and data.get("target") == branch and data.get("merged") and engine.git.contains(data["merged"], head, False):
                found.append(int(ref.id))
                break
    return tuple(sorted(found))


def open_members(engine, epic):
    """The open tasks of `epic` in the tracker, sorted; a failed read raises, and nothing is decided on it."""
    return tuple(sorted(n for n in engine.tracker.epic_tasks(epic) if engine.tracker.task(n).state == "open"))


def waiting_for(pending, found):
    """The text of a row that waits for the open tasks `pending` of an epic (`found`: the tasks in its branch)."""
    if pending:
        return "waiting for " + ", ".join(f"#{n}" for n in pending)
    return "no task of the epic is in its branch yet" if not found else ""


def recheck_own(ctx):
    """Under the epic's lock, right before the epic's own delivery: `(result, reason)` when it must not be made (`changed`: the epic branch is not at the head the
    checks and the yes were for, a task was delivered since; `wait`: a task of the epic is not in it), else None. The tracker is read last; it cannot be locked."""
    engine, branch = ctx.engine, ctx.branch
    if ctx.local():
        now = ctx.git.branch_head(branch, "local")
    else:
        pull = ctx.host.pr_for_branch(branch)
        now = pull.head if pull else ctx.host.branch_head(branch)
    if now != ctx.facts.head:
        return "changed", f"the epic branch is at {now}, the checks and the yes were for {ctx.facts.head}"
    pending = tuple(n for n in open_members(engine, subject_id(ctx.facts.subject)) if n not in members_in(engine, branch, now, ctx.local()))
    found = members_in(engine, branch, now, ctx.local())
    if pending or not found:
        return "wait", f"members_not_ready: {waiting_for(pending, found)}"
    return None


def kept_where(ctx):
    """Where an epic that did not end delivered keeps its work: its branch and worktree."""
    return {"branch": ctx.branch, "folder": ctx.git.worktree_of(ctx.branch)}


def finished(ctx):
    """The epic is delivered: its delivering step is `ok` and the head it merged is in the target."""
    entry = next((e for e in reversed(ctx.entries) if delivering(ctx.flow, e)), None)
    chosen = pair(ctx.engine, subject_id(ctx.facts.subject))
    if entry is None or not chosen or not entry.get("head"):
        return False
    base_from = "local" if ctx.local() else "remote"
    return ctx.git.contains(entry["head"], targets.ref_of(ctx.loaded.repository_value(ctx.engine.repository, "remote"), chosen[0], base_from), False)
