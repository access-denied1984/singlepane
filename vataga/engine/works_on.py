"""What a workflow works on and where it finds work (C13): two registries, named by the settings of a workflow.

- `WORKS_ON[<works_on>]` (`WorksOn`): how the engine reads the `Facts` of one reference, what a role is told it works on, which branch
  it uses, which facts the daemon watches, and the upkeep it does before it decides (`before`).
- `SOURCES[<starts_from>]` (`Source`): where the references of a workflow come from; its `yields` is the `WORKS_ON` key of the
  workflows it can feed (the settings refuse another).
The engine knows no workflow by name: a workflow's settings pick one of each.
"""
from dataclasses import dataclass, replace
from typing import Callable, NamedTuple

from . import epics, findings, queue_tree, remainders, targets
from .flow import tagged
from .journal import Journal
from .ports import Facts, IncompleteRead, read_facts
from .refs import Ref, of_name
from .settings import EVERYONE
from .vocabulary import TOUCHED


@dataclass(frozen=True)
class WorksOn:
    facts: Callable             # (engine, ref, journal entries) -> Facts, read now; IncompleteRead propagates
    describe: Callable          # (engine, facts) -> the "what you work on" block of the role prompt
    branch: Callable            # (engine, facts) -> the branch the reference works on, or None
    fingerprint: Callable       # (facts) -> what the daemon compares to see that something changed
    before: Callable | None = None      # (ctx) -> Outcome | None: upkeep run before every decision (the task's PR body)
    folder: Callable | None = None      # (engine, facts) -> the worktree folder of the reference's branch; None: the git adapter's own (the task's)
    sync: Callable | None = None        # (ctx, folder) -> Done | None: run by `merge base` first, brings the worktree to what the branch is where it is kept
    recheck: Callable | None = None     # (ctx) -> (result, reason) | None: under the delivery lock, right before the reference's own delivery
    exact_head: bool = False            # command checks run only on a worktree that is exactly at the head the facts read
    subject: Callable | None = None     # (engine, facts) -> the Task or Epic the reference works on, as the facts read it
    set_status: Callable | None = None  # (engine, facts, event) -> bool: the tracker status of the subject
    close: Callable | None = None       # (engine, facts, reason) -> bool: close the subject; False when it is closed already
    branchless_target: bool = False     # with `needs_epic_branch` false its target is journalled at the first step of a run (`{target}`)
    needs_host: tuple = ()              # the `CodeHost` methods reading its facts calls beyond the steps': a repository whose host lacks one cannot run the workflow


@dataclass(frozen=True)
class Source:
    yields: str                 # the WORKS_ON key of what it finds
    find: Callable              # (engine, workflow, since) -> [(Ref, version)]; version: a cheap mark of a change ("" when there is none)
    reads_queue: bool = False   # `find` takes the poll's `QueueRead` as a fourth argument


class QueueRead(NamedTuple):
    """The queue as the daemon read it this poll: the tree kept for the repository and the entries of that read (an epic row typed as an epic)."""
    tree: object
    entries: list


class Found(list):
    """What a source finds, `[(Ref, version)]`; `groups` maps the text of a reference that stands for several (an epic) to the texts of its members, in order; `marks`, to its tracker id and the mark of its list entry."""

    def __init__(self, items=(), groups=None, marks=None, tasks=None):
        super().__init__(items)
        self.tasks = tasks or {}        # the text of a reference -> the `Task` the list showed for it
        self.groups = groups or {}
        self.marks = marks or {}        # the same keys -> (the tracker's id of the epic, the mark of its entry in the list)


# ---- the task

def journalled_target(flow, entries):
    """The target the node tagged `target_journal` journalled for this task (`data.target` of its latest `ok`), else None."""
    return next(((e.get("data") or {}).get("target") for e in reversed(tagged(flow, entries, "target_journal", "ok"))
                 if (e.get("data") or {}).get("target")), None)


def known_target(loaded, repository, workflow, entries, flow):
    """The target before the step `branch` has resolved a glob: the journalled one, else the repository's `base` when it is a name,
    "" for a glob (resolved by the step) or an unset `base` of a local workflow, None for an unset `base` of a remote one (the code host's default)."""
    journalled = journalled_target(flow, entries)
    if journalled:
        return journalled
    base = loaded.value(f"repositories.{repository}.base")
    if base:
        return "" if any(c in base for c in "*?[") else base
    return None if loaded.workflow_value(repository, workflow, "base_from", "remote") == "remote" else ""


def task_facts(engine, ref, entries):
    """The facts of task `ref`: the tracker's task, the PR of its branch, git; stacked on the PR of its blocker when the setting says so."""
    from .run import checks_from, workflow_of        # run imports this module
    loaded, repository = engine.loaded, engine.repository
    flow = workflow_of(engine, ref)
    number = int(ref.id)
    task = engine.tracker.task(number)
    base_from = loaded.workflow_value(repository, ref.workflow, "base_from", "remote")
    route = epics.route(engine, ref, number, base_from == "local")
    found = read_facts(engine.tracker, engine.host, number, engine.git.branch(task), loaded.value(f"repositories.{repository}.base"),
                       engine.git, loaded.repository_value(repository, "stack_on_blockers"),
                       checks_from(loaded, repository, ref.workflow) != "command",
                       loaded.repository_value(repository, "wait_for_blockers"),
                       target=known_target(loaded, repository, ref.workflow, entries, flow),
                       base_from=base_from, fetch=loaded.workflow_value(repository, ref.workflow, "fetch", True), epic=route,
                       stack_in_epic=loaded.repository_value(repository, "stack_in_epic"))
    found = replace(found, title=found.task.title, url=found.task.url)
    if route is not None:
        found = replace(found, epic=route.epic, in_epic_branch=bool(route.branch) and found.wanted == route.branch, epic_branch_ready=route.ready(),
                        earlier_members_pending=route.earlier_pending(number))
    delivered_to = found.wanted or found.target
    if delivered_to and flow.reads("checkout_busy"):
        checkout = (epics.checkout_of(engine, found.wanted) or "") if found.in_epic_branch else engine.git.main_checkout()
        found = replace(found, checkout_busy=bool(checkout) and engine.git.checkout_busy(delivered_to, checkout))
    found = with_changed_paths(engine, flow, found, delivered_to or found.base, base_from)
    if found.pr is not None and flow.reads("needs_work"):
        found = replace(found, needs_work=needs_work(engine, found.pr))     # the merge waits for what it names; a task not waiting reads no threads
    return found


def with_changed_paths(engine, flow, found, base, base_from):
    """`found` with the paths its head changes against `base`, read only when the flow reads `touched` (and there is a head and a base)."""
    head = found.commit or found.head
    if not (flow.reads(TOUCHED) and base and head):
        return found
    ref = targets.ref_of(engine.loaded.repository_value(engine.repository, "remote"), base, base_from)
    return replace(found, changed_paths=tuple(engine.git.changed_paths(ref, head)))


def task_describe(engine, facts):
    return f"Task #{facts.task.number}: {facts.task.title}\n{facts.task.url}\n{facts.task.body}"


def task_fingerprint(facts):
    return (facts.task.state, facts.task.status, facts.head, facts.pr, facts.checks, facts.base_ahead, facts.conflict,
            facts.base, facts.wanted, facts.blocked) + ((True,) if facts.checkout_busy else ()) \
        + ((facts.epic, facts.in_epic_branch, facts.earlier_members_pending) if facts.epic is not None else ())


def subject_of(engine, facts):
    return facts.subject


def task_status(engine, facts, event):
    return engine.tracker.set_status(facts.task.number, event)


def task_close(engine, facts, reason):
    if engine.tracker.task(facts.task.number).state == "closed":      # the code host closed it with the merge
        return False
    return engine.tracker.close(facts.task.number, reason)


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


def row_mark(task):
    """The mark of change of a task's list row: its update time, state and status."""
    return f"{task.updated}|{task.state}|{task.status}"


def tracker_queue(engine, workflow, since, queue):
    """The tasks of the tracker's queue as references of `workflow`, in the order of the queue, and its epics as groups; the version of a task is the mark of its entry in the list (its update time, state and status).
    `queue` is what the daemon read this poll (`QueueRead`): the order comes from its tree, no read is made here; None (the read failed) finds nothing."""
    if queue is None:
        return Found()
    prefix = engine.loaded.workflow_value(engine.repository, workflow, "prefix") or ""
    text = lambda id: Ref(engine.repository, workflow, str(id), prefix).text()
    entries = queue.entries
    marks = {entry.task.number: row_mark(entry.task) for entry in entries if entry.kind == "task"}
    numbers, epics = queue_tree.ordered(queue.tree)
    ids = {str(queue_tree.key(entry.epic.id)): entry.epic.id for entry in entries if entry.kind == "epic"}
    epic_marks = {text(entry.epic.id): (entry.epic.id, entry.epic.updated) for entry in entries if entry.kind == "epic"}
    return Found([(Ref(engine.repository, workflow, str(number), prefix), marks.get(number, "")) for number in numbers],
                 {text(ids[epic]): [text(n) for n in members] for epic, members in epics.items() if epic in ids}, epic_marks,
                 {text(entry.task.number): entry.task for entry in entries if entry.kind == "task"})


def member_text(engine, number):
    """The reference text of task `number` as the workflow that reads the tracker's queue names it, or None when no workflow does."""
    loaded = engine.loaded
    for workflow in loaded.repository_value(engine.repository, "workflows"):
        if loaded.workflow_value(engine.repository, workflow, "starts_from") == "tracker queue":
            prefix = loaded.workflow_value(engine.repository, workflow, "prefix") or ""
            return Ref(engine.repository, workflow, str(number), prefix).text()
    return None


# ---- a PR and its comment threads

UNREADABLE = (("?", "unreadable", ""),)     # what `needs_work` holds when the threads cannot be read to the end: the PR is looked at, never skipped


def handled_comments(engine, pr):
    """`{thread id: {comment id: updated}}`: what every journal of a reference to PR `pr` (a workflow that works on a PR) recorded as handled."""
    handled = {}
    for repository, name in Journal.all(engine.state):
        if repository != engine.repository:
            continue
        try:
            ref = of_name(engine.loaded, repository, name)
        except ValueError:
            continue
        if ref.id != str(pr) or engine.loaded.workflow_value(repository, ref.workflow, "works_on") != "pr":
            continue
        for entry in Journal(repository, name, engine.state).read():
            for thread, comments in ((entry.get("data") or {}).get("handled") or {}).items():
                handled.setdefault(thread, {}).update(comments)
    return handled


def comments_needing_work(engine, pr, threads):
    """The sorted `(thread id, comment id, updated)` of the comments of `threads` that someone but me wrote, that are no bot's, and that
    neither a journal handled nor a comment of mine in the same thread answered (mine is later than their last edit)."""
    me, handled = engine.host.me().lower(), handled_comments(engine, pr)
    found = []
    for thread in threads:
        answered = max((c.updated for c in thread.comments if c.author.lower() == me), default="")
        for comment in thread.comments:
            if comment.author.lower() == me or comment.bot or comment.updated < answered:
                continue
            if handled.get(thread.id, {}).get(comment.id) != comment.updated:
                found.append((thread.id, comment.id, comment.updated))
    return tuple(sorted(found))


def needs_work(engine, pr):
    """The comments of PR `pr` that need work now (the C6 rule); a read that could not be finished counts the PR as needing work."""
    try:
        threads = [t for t in engine.host.threads(pr) if not t.resolved]
    except IncompleteRead:
        return UNREADABLE
    return comments_needing_work(engine, pr, threads)


# ---- the epic

def epic_facts(engine, ref, entries):
    """The facts of epic `ref`: the epic as a task, its branch (the pair its journal recorded) read where the workflow reads its base from, and its tasks:
    the open ones from the tracker (a failed read raises: nothing is decided on it) and the ones in its branch from their journals."""
    from .run import checks_from, workflow_of        # run imports this module
    loaded, repository = engine.loaded, engine.repository
    flow = workflow_of(engine, ref)
    number = ref.id
    base_from = loaded.workflow_value(repository, ref.workflow, "base_from", "remote")
    fetch, local = loaded.workflow_value(repository, ref.workflow, "fetch", True), base_from == "local"
    chosen = epics.pair(engine, number)
    branch = chosen[1] if chosen else None
    epic = engine.tracker.epic(number)
    members = tuple(sorted((n, engine.tracker.task(n).state) for n in engine.tracker.epic_tasks(number)))     # one read for the open ones and the set
    opened = tuple(n for n, state in members if state == "open")
    if fetch and not local and chosen:
        engine.git.fetch()          # the tasks delivered by others since are read from their commits
    target = chosen[0] if chosen else epics.recorded_target(entries) or ""        # an epic without its own branch: the target journalled at its first step
    found = read_facts(engine.tracker, engine.host, number, branch, None, engine.git, False, checks_from(loaded, repository, ref.workflow) != "command", False,
                       target=target, base_from=base_from, fetch=fetch, subject=epic)
    if not chosen and (checked := epics.checkout_entry(entries)):        # no branch pair: the head of the run's checkout of the target
        found = replace(found, head=checked["head"], commit=checked["head"])
    inside = epics.members_in(engine, branch, found.head, local) if branch and found.head else ()
    pending = tuple(n for n in opened if n not in inside)
    found = replace(found, title=epic.title, url=epic.url, members_open=opened, members_in=inside,
                    members_set=",".join(f"{n}:{state}" for n, state in members),
                    epic_branch_ready=bool(branch) and engine.git.branch_head(branch, "local" if local else "remote") is not None,
                    wait_note=epics.waiting_for(pending, inside))
    delivered_to = found.wanted or found.target
    if delivered_to and flow.reads("checkout_busy"):
        found = replace(found, checkout_busy=engine.git.checkout_busy(delivered_to, engine.git.main_checkout()))
    return with_changed_paths(engine, flow, found, delivered_to, base_from)


def epic_describe(engine, facts):
    return f"Epic {facts.subject.id}: {facts.subject.title}\n{facts.subject.url}\n{facts.subject.body}"


def epic_fingerprint(facts):
    return (facts.subject.state, facts.head, facts.pr, facts.checks, facts.base_ahead, facts.conflict, facts.base, facts.members_open, facts.members_in,
            facts.members_set, facts.checkout_busy)


def epic_branch_of(engine, facts):
    chosen = epics.pair(engine, facts.subject.id)
    return chosen[1] if chosen else None


def epic_folder(engine, facts):
    return engine.loaded.repository_value(engine.repository, "epic_folder").format(number=facts.subject.id)


def epic_status(engine, facts, event):
    return engine.tracker.set_epic_status(facts.subject.id, event)


def epic_close(engine, facts, reason):
    if engine.tracker.epic(facts.subject.id).state == "closed":
        return False
    return engine.tracker.close_epic(facts.subject.id, reason)


def epic_sync(ctx, folder):
    """The worktree of the epic is brought to the exact head of the epic branch where members are delivered: for a remote workflow the remote branch (fetched
    when the workflow fetches; its tracking ref as it is otherwise), by a fast-forward of the clean worktree; a local workflow delivers into the worktree itself."""
    from .run import Done
    if ctx.local():
        return None
    found = ctx.git.sync_branch(folder, ctx.branch, ctx.source()[1])
    if found == "missing":
        return Done("no remote branch", {"branch": ctx.branch}, head=ctx.facts.head,
                    note=f"the remote has no {ctx.branch} (or it was not fetched): set fetch = true for the workflow")
    if found == "diverged":
        return Done("diverged", {"branch": ctx.branch, "folder": str(folder)}, head=ctx.facts.head,
                    note=f"the worktree {folder} has changes, or {ctx.branch} was rewritten on the remote: nothing was touched")
    return None


def epics_in_queue(engine, workflow, since, queue):
    """The epics of the tracker's queue, ready or not: an unready one has a reference and a row. A workflow that `needs_epic_branch` finds those not
    delivered, while `epic_branch` is on; one that does not finds every open one. The epics are those of the poll's read of the queue (`QueueRead`); None (the read failed) finds nothing."""
    loaded, repository = engine.loaded, engine.repository
    if queue is None:
        return Found()
    prefix = loaded.workflow_value(repository, workflow, "prefix") or ""
    local = loaded.workflow_value(repository, workflow, "base_from", "remote") == "local"
    needs_branch = loaded.workflow_value(repository, workflow, "needs_epic_branch", True)
    if needs_branch and not epics.enabled(engine):
        return Found()
    wanted = ((lambda epic: not epics.epic_delivered(engine, epic.id, epics.pair(engine, epic.id), local)) if needs_branch
              else (lambda epic: epic.state == "open"))
    return Found([(Ref(repository, workflow, entry.epic.id, prefix), "") for entry in queue.entries if entry.kind == "epic" and wanted(entry.epic)])


def pr_facts(engine, ref, entries):
    """The facts of the PR `ref` names: its head and base, whether it is closed or merged, its unresolved threads and what needs work in them,
    and whether this head is `reviewed` already: a review of mine at the head (the setting `review_reviewed_by_owner_counts`),
    or the owner's `no` for it in the journal."""
    number = int(ref.id)
    pr = engine.host.pr(number)
    threads = tuple(t for t in engine.host.threads(number) if not t.resolved)      # IncompleteRead: no decision is made on half a read
    git, branch = engine.git, pr.branch
    by_hand = engine.loaded.repository_value(engine.repository, "review_reviewed_by_owner_counts") and any(
        review["commit"] == pr.head for review in engine.host.reviews_by(number, engine.host.me()))
    refused = any(e.get("source") == "owner" and e.get("result") == "no" and e.get("head") == pr.head for e in entries)
    return Facts(task=None, head=pr.head, base=pr.base, pr=number, checks="none", closed=pr.state != "open",
                 base_ahead=git.base_ahead(branch, pr.base, *source(engine, ref)) if pr.state == "open" else 0,
                 conflict=git.conflict(branch) if pr.state == "open" else False,
                 threads=threads, needs_work=comments_needing_work(engine, number, threads), reviewed=bool(by_hand or refused),
                 title=pr.title, url=pr.url, commit=git.commit(branch))


def source(engine, ref):
    """`(base_from, fetch)` of the workflow of `ref`: where it reads the base from and whether it fetches."""
    loaded, repository = engine.loaded, engine.repository
    return (loaded.workflow_value(repository, ref.workflow, "base_from", "remote"), loaded.workflow_value(repository, ref.workflow, "fetch", True))


def pr_describe(engine, facts):
    pull = engine.host.pr(facts.pr)
    fork = f"\nFrom the fork {pull.head_repo}" if pull.head_repo != engine.repository else ""
    wanted = {thread_id for thread_id, _, _ in facts.needs_work}
    lines = [f"PR #{facts.pr}: {facts.title}", facts.url, f"by {pull.author}{fork}"]
    for thread in facts.threads:
        if thread.id not in wanted:
            continue
        where = f"{thread.path}:{thread.line}" if thread.path else "the conversation"
        lines += ["", f"Thread {thread.id} ({where})"]
        lines += [f"- {c.author} ({c.id}): {c.body}" for c in thread.comments]
    return "\n".join(lines)


def pr_fingerprint(facts):
    return (facts.head, facts.base, facts.pr, facts.closed, facts.base_ahead, facts.conflict, facts.commit, facts.needs_work,
            tuple(t.id for t in facts.threads), facts.reviewed)


# ---- the open PRs

def task_branches(engine):
    """The branches of the references that have a journal and work on a task (read from the registry entry `task`, so no step name is involved)."""
    loaded, found = engine.loaded, set()
    for repository, name in Journal.all(engine.state):
        if repository != engine.repository:
            continue
        try:
            ref = of_name(loaded, repository, name)
            if loaded.workflow_value(repository, ref.workflow, "works_on") != "task":
                continue
            task = engine.tracker.task(int(ref.id))
            found.add(WORKS_ON["task"].branch(engine, Facts(task=task, head=None, base="", pr=None, checks="none", closed=False)))
        except Exception:       # a journal that is no task's or a task that cannot be read now names no branch
            continue
    return found


def our_prs(engine, workflow, since):
    """The open PRs of this repository's own branches that `pr_comments_on` says to look after, as references of `workflow`;
    the version of one is the code host's mark of its last change with its head. One listing, whatever the number of PRs."""
    loaded, repository = engine.loaded, engine.repository
    prefix = loaded.workflow_value(repository, workflow, "prefix") or ""
    prs = [pr for pr in engine.host.open_prs() if pr.state == "open" and pr.head_repo == repository]
    if prs and loaded.repository_value(repository, "pr_comments_on") == "mine":
        me = engine.host.me()
        prs = [pr for pr in prs if pr.author == me]
    elif prs:
        branches = task_branches(engine)
        prs = [pr for pr in prs if pr.branch in branches]
    return Found([(Ref(repository, workflow, str(pr.number), prefix), f"{pr.updated}|{pr.head}") for pr in prs])


def prs_to_review(engine, workflow, since):
    """The open PRs of others the settings take for review, as references of `workflow`; the version is the update time with the head."""
    loaded, repository = engine.loaded, engine.repository
    prefix = loaded.workflow_value(repository, workflow, "prefix") or ""
    authors = loaded.repository_value(repository, "review_authors")
    skip_drafts = loaded.repository_value(repository, "review_skip_drafts")
    me = engine.host.me()
    wanted = lambda pull: pull.author != me and not (skip_drafts and pull.draft) and (
        authors == EVERYONE or pull.author in authors or me in pull.requested)
    return Found([(Ref(repository, workflow, str(pull.number), prefix), f"{pull.updated}|{pull.head}") for pull in engine.host.open_prs() if wanted(pull)])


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


# ---- a finding

def finding_facts(engine, ref, entries):
    """The facts of finding `ref`: the record its journal holds (ValueError when it holds none: nothing is decided on it)."""
    found = findings.record_of(entries)
    return Facts(task=None, head=None, base=engine.loaded.value(f"repositories.{engine.repository}.base"), pr=None, checks="none", closed=False,
                 title=found.location, finding=findings.text(found), origin=findings.origin_of(entries))


def finding_describe(engine, facts):
    return facts.finding


def finding_fingerprint(facts):
    return (facts.closed, facts.finding)


# ---- a remainder

def remainder_facts(engine, ref, entries):
    """The facts of remainder `ref`: the record its journal holds (ValueError when it holds none: nothing is decided on it)."""
    found = remainders.record_of(entries)
    return Facts(task=None, head=None, base=engine.loaded.value(f"repositories.{engine.repository}.base"), pr=None, checks="none", closed=False,
                 title=found.text.strip().splitlines()[0], remainder=found.text, origin=found.task, origin_epic=found.epic if found.epic_read else None)


def remainder_describe(engine, facts):
    return f"Remainder of task #{facts.origin}:\n{facts.remainder}"


def remainder_fingerprint(facts):
    return (facts.closed, facts.remainder)


def pr_branch(engine, facts):
    """The branch of a PR of mine; a colleague's PR has none (it is read at exactly its head in a detached worktree)."""
    pr = engine.host.pr(facts.pr)
    return pr.branch if pr.author == engine.host.me() else None



WORKS_ON = {"task": WorksOn(task_facts, task_describe, lambda engine, facts: engine.git.branch(facts.task), task_fingerprint, task_before,
                            subject=subject_of, set_status=task_status, close=task_close),
            "epic": WorksOn(epic_facts, epic_describe, epic_branch_of, epic_fingerprint, folder=epic_folder, sync=epic_sync, recheck=epics.recheck_own, exact_head=True,
                            branchless_target=True, subject=subject_of, set_status=epic_status, close=epic_close),
            "pr": WorksOn(pr_facts, pr_describe, pr_branch, pr_fingerprint, needs_host=("threads", "reviews_by")),
            "mention": WorksOn(mention_facts, mention_describe, lambda engine, facts: None, mention_fingerprint),
            "finding": WorksOn(finding_facts, finding_describe, lambda engine, facts: None, finding_fingerprint),
            "remainder": WorksOn(remainder_facts, remainder_describe, lambda engine, facts: None, remainder_fingerprint)}
SOURCES = {"tracker queue": Source("task", tracker_queue, True), "epics": Source("epic", epics_in_queue, True), "our PRs": Source("pr", our_prs), "PRs to review": Source("pr", prs_to_review),
           "mentions": Source("mention", mentions_of_me), "command": Source("finding", findings.of_command), "file": Source("finding", findings.of_file),
           "tracker label": Source("finding", findings.of_label), "remainders": Source("remainder", remainders.of_journals)}
