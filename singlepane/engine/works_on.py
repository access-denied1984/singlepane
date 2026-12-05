"""What a workflow works on and where it finds work (C13): two registries, named by the settings of a workflow.

- `WORKS_ON[<works_on>]` (`WorksOn`): how the engine reads the `Facts` of one reference, what a role is told it works on, which branch
  it uses, which facts the daemon watches, and the upkeep it does before it decides (`before`).
- `SOURCES[<starts_from>]` (`Source`): where the references of a workflow come from; its `yields` is the `WORKS_ON` key of the
  workflows it can feed (the settings refuse another).
The engine knows no workflow by name: a workflow's settings pick one of each.
"""
from dataclasses import dataclass, replace
from typing import Callable

from .ports import Facts, read_facts
from .refs import Ref
from .settings import EVERYONE


@dataclass(frozen=True)
class WorksOn:
    facts: Callable             # (engine, ref, journal entries) -> Facts, read now; IncompleteRead propagates
    describe: Callable          # (engine, facts) -> the "what you work on" block of the role prompt
    branch: Callable            # (engine, facts) -> the branch the reference works on, or None
    fingerprint: Callable       # (facts) -> what the daemon compares to see that something changed
    before: Callable | None = None      # (ctx) -> Outcome | None: upkeep run before every decision (the task's PR body)


@dataclass(frozen=True)
class Source:
    yields: str                 # the WORKS_ON key of what it finds
    find: Callable              # (engine, workflow, since) -> [(Ref, version)]; version: a cheap mark of a change ("" when there is none)


class Found(list):
    """What a source finds, `[(Ref, version)]`; `groups` maps the text of a reference that stands for several (an epic) to the texts of its members, in order."""

    def __init__(self, items=(), groups=None):
        super().__init__(items)
        self.groups = groups or {}


# ---- the task

def task_facts(engine, ref, entries):
    """The facts of task `ref`: the tracker's task, the PR of its branch, git; stacked on the PR of its blocker when the setting says so."""
    from .run import checks_from        # run imports this module
    loaded, repository = engine.loaded, engine.repository
    number = int(ref.id)
    task = engine.tracker.task(number)
    found = read_facts(engine.tracker, engine.host, number, engine.git.branch(task), loaded.value(f"repositories.{repository}.base"),
                       engine.git, loaded.repository_value(repository, "stack_on_blockers"),
                       checks_from(loaded, repository, ref.workflow) != "command",
                       loaded.repository_value(repository, "wait_for_blockers"))
    return replace(found, title=found.task.title, url=found.task.url)


def task_describe(engine, facts):
    return f"Task #{facts.task.number}: {facts.task.title}\n{facts.task.url}\n{facts.task.body}"


def task_fingerprint(facts):
    return (facts.task.state, facts.task.status, facts.head, facts.pr, facts.checks, facts.base_ahead, facts.conflict,
            facts.base, facts.wanted, facts.blocked)


def task_before(ctx):
    from .run import sync_pr_body       # run imports this module
    return sync_pr_body(ctx)


# ---- the tracker's queue

def _blockers(tracker, number):
    try:
        return tracker.blockers(number)
    except Exception:       # unreadable: the order ignores it (the task itself waits, see ports.stacking)
        return []


def dependency_order(tracker, members):
    """`members` (task numbers) with each after the members that block it, ties by number; a cycle's tasks are left out."""
    blocking = {number: {b for b in _blockers(tracker, number) if b in members} for number in members}
    ordered = []
    while True:
        ready = sorted(n for n, waits in blocking.items() if n not in ordered and waits <= set(ordered))
        if not ready:
            return ordered
        ordered.append(ready[0])


def queued_tasks(tracker):
    """`(numbers, epics)`: the tasks of the tracker's queue, an epic replaced by its open tasks in dependency order, and
    `{epic: [its tasks]}`."""
    numbers, epics, plain, slots = [], {}, [], []
    for task in tracker.queue_candidates():
        members = tracker.epic_tasks(task.number)
        if not members:
            plain.append(task.number)
            slots.append(len(numbers))
            numbers.append(None)        # a plain task keeps its place; the plain ones fill the places by dependency
            continue
        open_members = [n for n in members if tracker.task(n).state == "open"]
        epics[task.number] = dependency_order(tracker, open_members)
        numbers += [n for n in epics[task.number] if n not in numbers]
    ordered = dependency_order(tracker, plain)
    ordered += [n for n in plain if n not in ordered]       # a cycle is no reason to leave a task out
    for slot, number in zip(slots, ordered):
        numbers[slot] = number
    numbers = [n for i, n in enumerate(numbers) if n not in numbers[:i]]
    return numbers, epics


def tracker_queue(engine, workflow, since):
    """The tasks of the tracker's queue as references of `workflow`, in the order of the queue, and its epics as groups; the tracker has no cheap mark of a change."""
    prefix = engine.loaded.workflow_value(engine.repository, workflow, "prefix") or ""
    text = lambda number: Ref(engine.repository, workflow, str(number), prefix).text()
    numbers, epics = queued_tasks(engine.tracker)
    return Found([(Ref(engine.repository, workflow, str(number), prefix), "") for number in numbers],
                 {text(epic): [text(n) for n in members] for epic, members in epics.items()})


# ---- a pull request

def pr_facts(engine, ref, entries):
    """The facts of the PR `ref`: its head and state, and whether this head is `reviewed` already: a review of mine at the head
    (the setting `review_reviewed_by_owner_counts`), or the owner's `no` for it in the journal."""
    number = int(ref.id)
    pull = engine.host.pr(number)
    by_hand = engine.loaded.repository_value(engine.repository, "review_reviewed_by_owner_counts") and any(
        review["commit"] == pull.head for review in engine.host.reviews_by(number, engine.host.me()))
    refused = any(e.get("source") == "owner" and e.get("result") == "no" and e.get("head") == pull.head for e in entries)
    return Facts(task=None, head=pull.head, base=pull.base, pr=number, checks="none", closed=pull.state != "open",
                 reviewed=bool(by_hand or refused), title=pull.title, url=pull.url)


def pr_describe(engine, facts):
    pull = engine.host.pr(facts.pr)
    fork = f"\nFrom the fork {pull.head_repo}" if pull.head_repo != engine.repository else ""
    return f"PR #{facts.pr}: {facts.title}\n{facts.url}\nby {pull.author}{fork}"


def pr_fingerprint(facts):
    return (facts.closed, facts.head, facts.base, facts.reviewed, facts.needs_work)


def prs_to_review(engine, workflow, since):
    """The open PRs of others the settings take for review, as references of `workflow`; the version is the head."""
    loaded, repository = engine.loaded, engine.repository
    prefix = loaded.workflow_value(repository, workflow, "prefix") or ""
    authors = loaded.repository_value(repository, "review_authors")
    skip_drafts = loaded.repository_value(repository, "review_skip_drafts")
    me = engine.host.me()
    wanted = lambda pull: pull.author != me and not (skip_drafts and pull.draft) and (
        authors == EVERYONE or pull.author in authors or me in pull.requested)
    return Found([(Ref(repository, workflow, str(pull.number), prefix), pull.head) for pull in engine.host.open_prs() if wanted(pull)])


# ---- a mention

def mention_facts(engine, ref, entries):
    """The facts of mention `ref`: the comment now; `closed` when it was deleted. A failed read raises, and nothing is decided on it."""
    loaded, repository = engine.loaded, engine.repository
    found = engine.tracker.mention(ref.id)
    base = loaded.value(f"repositories.{repository}.base")
    if found is None:
        return Facts(task=None, head=None, base=base, pr=None, checks="none", closed=True, title=ref.id)
    return Facts(task=None, head=None, base=base, pr=None, checks="none", closed=False, mention=found,
                 title=f"{found.author} mentioned you ({found.where})", url=found.url)


def mention_describe(engine, facts):
    found = facts.mention
    return f"Mentioned in {found.where} #{found.number} by {found.author}\n{found.url}\n{found.body}"


def mention_fingerprint(facts):
    return (facts.closed, facts.mention.updated if facts.mention else None)


def mentions_of_me(engine, workflow, since):
    """The mentions of me changed since the starting point, as references of `workflow`; the version is the comment's update time."""
    prefix = engine.loaded.workflow_value(engine.repository, workflow, "prefix") or ""
    found = engine.tracker.mentions(engine.host.me(), since)
    return Found([(Ref(engine.repository, workflow, item.id, prefix), item.updated) for item in found])


WORKS_ON = {"task": WorksOn(task_facts, task_describe, lambda engine, facts: engine.git.branch(facts.task), task_fingerprint, task_before),
            "pr": WorksOn(pr_facts, pr_describe, lambda engine, facts: None, pr_fingerprint),
            "mention": WorksOn(mention_facts, mention_describe, lambda engine, facts: None, mention_fingerprint)}
SOURCES = {"tracker queue": Source("task", tracker_queue), "PRs to review": Source("pr", prs_to_review),
           "mentions": Source("mention", mentions_of_me)}
