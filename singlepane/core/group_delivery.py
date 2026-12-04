"""Delivery grouping (`delivery.grouping`, `[grouping] order`; settings/workflow.py): the cards of one epic are delivered
as a group, each card of it merged into the epic's group branch.

- `delivery.grouping = "none"`: one card per delivery. There is no group, no group branch is made and `merge_member`
  merges nothing.
- `delivery.grouping = "epic"` (the default): a member attempt is merged into the group branch from its worktree under
  the group's lock (`lock_path`, one file per group branch): the old head is read, must be an ancestor of the member's
  head and, when the caller names one, must be the expected head; the merge commit is made with `commit-tree` and the ref
  moves with `update-ref <ref> <new> <old>`, so a head that moved meanwhile moves nothing (the fence). That the member is
  in the group is read back from the ref (`in_group`); no status is written and the member stays with its run.
  A member of another group and a group whose branch is checked out in a worktree are refused.
- `[grouping] order`: members merge into the branch in the order of the epic (its blockers, ties by number) or by card
  number. A member whose earlier member is open and not in the group yet waits (`NotReady`); a closed one does not hold it.
- A group head that went ahead of the member (`Stale`) goes back to the member's worker as a merge of the group branch
  into the member's branch; local_delivery.merge_into_group routes it.

Nothing here touches a remote and no status of a card is written. The group head is delivered by its last card through
`kanban_run.deliver` (local_delivery.group_condition, `integrate`).
"""
import os
import re
import subprocess
from pathlib import Path

from . import handoff, qa_step
from .local_delivery import LOCK_WAIT, LockBusy, exclusive, merged_in, message_problems, worktrees
from ..adapters.github.git_tools import git

# -- the exceptions and the Git helpers of the group delivery ------------------------------------------------------


class BatchError(Exception):
    """A failure of the delivery; `Refused` and its kin changed nothing."""


class Refused(BatchError):
    pass


class Foreign(Refused):
    """The card or the branch is not of this batch, or not the card this step is for."""


class RefMoved(Refused):
    """The batch ref is not the head the caller expected (or moved under the fence): nothing moved."""


class Stale(Refused):
    """The head the work was made on is not the head any more."""


class CheckerOpen(Refused):
    """The batch branch is checked out in a worktree: the batch does not change while it is."""


class NotReady(Refused):
    """A member is not in the batch or closed yet."""


class Waiting(BatchError):
    """A condition that clears by itself: the lock is busy, the main tree is dirty or off the target."""


def common_dir(repo):
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def ref_of(repo, branch):
    return git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")


def env_of(identity, utc):
    found = re.fullmatch(r"\s*(?P<name>.+?)\s*<(?P<email>[^>]+)>\s*", identity or "")
    env = dict(os.environ)
    if utc:
        env["TZ"] = "UTC"
    if found:
        env.update(GIT_AUTHOR_NAME=found["name"], GIT_AUTHOR_EMAIL=found["email"],
                   GIT_COMMITTER_NAME=found["name"], GIT_COMMITTER_EMAIL=found["email"])
    return env


def branch_worktrees(repo, branch):
    return [path for path, name in worktrees(repo).items() if name == branch]


def clean(path):
    return git(path, "status", "--porcelain") == ""


def in_batch(repo, branch, target, reference):
    """Whether the card `reference` ("<ID> #<N>") is merged into the batch branch above the target, or the batch is in
    the target already. Read from Git only: the merge commit `integrate_member` makes names the card."""
    ref = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"],
                         capture_output=True, text=True)
    if ref.returncode:
        return False
    if merged_in(repo, target, ref.stdout.strip()):
        return True
    log = subprocess.run(["git", "-C", str(repo), "log", "--first-parent", "--format=%s", f"{target}..{branch}"],
                         capture_output=True, text=True)
    return any(line.startswith(f"Merge {reference}: ") for line in log.stdout.splitlines())


def is_ancestor(repo, old, new):
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", old, new],
                          capture_output=True).returncode == 0


def in_order(members, order="epic"):
    """The members in the merge order: the epic's own, or by card number."""
    return tuple(sorted(members, key=lambda member: member.number)) if order == "number" else tuple(members)


def require_order(view, order="epic"):
    """The number order is a merge order only when it keeps every blocker before the card it blocks, that is, when it is
    the epic's own order among the open cards: a card that waits for a higher open number cannot be taken before that
    card is in the batch, while the higher number waits for it as the last card. The setting then is a refusal, not a
    batch that never starts. A closed card holds nobody (the guards allow a closed blocker), so it is not compared."""
    pending = tuple(member for member in view.members if member.open)
    if order == "number" and in_order(pending, order) != pending:
        raise Refused(f"{view.branch}: the number order puts a card before its blocker (the epic's order is "
                      + ", ".join(m.task_id for m in view.members) + "): use the epic order or remove the blocker")


GROUPINGS = ("epic", "none")
ORDERS = ("epic", "number")
DEFAULT_GROUPING, DEFAULT_ORDER = "epic", "epic"


def settings(project):
    """`(grouping, order)` of a project's workflow; the defaults for a project object that carries no workflow."""
    document = getattr(project, "workflow", None)
    if document is None:
        return DEFAULT_GROUPING, DEFAULT_ORDER
    return document.delivery.grouping, document.grouping.order


def lock_key(branch):
    """The name of a group's lock: its branch, in a form that is one file name."""
    return "group-" + re.sub(r"[^A-Za-z0-9._-]+", "-", branch).strip("-") + ".lock"


def lock_path(repo, branch):
    return common_dir(repo) / "group-locks" / lock_key(branch)


def locked(repo, branch, wait, action):
    try:
        with exclusive(lock_path(repo, branch), wait):
            return action()
    except LockBusy:
        raise Waiting(f"the lock of the group {branch} is taken by another merge") from None


def ordered(members, order):
    """The members in the merge order: the epic's own, or by card number."""
    return in_order(members, order)


def view_of(port, number, grouping, branch=None, order="epic"):
    """The group view of a card, or None when grouping is `none` or the card is in no epic; the group is the one named
    when the caller names its branch."""
    if grouping == "none":
        return None
    view = port.batch(number)
    if branch is not None and (view is None or view.branch != branch):
        raise Foreign(f"#{number} is not a card of the group {branch}"
                      + (f" (its group is {view.branch})" if view else " (it is in no group)"))
    if view is not None:
        require_order(view, order)
    return view


def in_group(repo, branch, target, reference):
    """Whether the card `reference` (\"<ID> #<N>\") is merged into the group branch above the target, read from Git only:
    the merge commit `merge_member` makes names the card."""
    return in_batch(repo, branch, target, reference)


def waiting_before(repo, view, member, order, target):
    """The members that come before `member` in the merge order, are open and are not in the group yet."""
    line = ordered(view.members, order)
    before = line[:[m.number for m in line].index(member.number)]
    return [m for m in before if m.open and not in_group(repo, view.branch, target, m.reference)]


def merge_member(repo, port, number, worktree, *, grouping, order, target, branch=None, expected=None, identity=None,
                 utc=False, wait=LOCK_WAIT):
    """Merges the head of the member's worktree into the group branch and reads it back from the ref. Returns the merge
    commit, or None when grouping is `none` or the card is in no epic (it is delivered alone). A repeat after a complete
    merge finds the head in the branch and makes no second merge."""
    view = view_of(port, number, grouping, branch, order)
    if view is None:
        return None
    member = next((m for m in view.members if m.number == number), None)
    if member is None:
        raise Foreign(f"#{number} is not a card of the group {view.branch}")
    if not clean(worktree):
        raise Refused(f"{worktree} has uncommitted changes")
    head = git(worktree, "rev-parse", "HEAD")
    base = view.branch if ref_exists(repo, view.branch) else target      # the branch is made from the target at the merge
    if not merged_in(repo, base, head):
        problems = message_problems(Path(worktree), base, head, member.reference)
        if problems:
            raise Refused("the commits are not ready to be merged: " + "; ".join(problems))
    merge = locked(repo, view.branch, wait,
                   lambda: merge_into_group(repo, view, member, head, order, target, expected, identity, utc))
    if not in_group(repo, view.branch, target, member.reference):
        raise BatchError(f"the readback of {view.branch} does not show the merge of {member.reference}")
    return merge


def merge_into_group(repo, view, member, head, order, target, expected, identity, utc):
    """Under the group's lock: the order, the ref and its fence."""
    branch = view.branch
    exists = ref_exists(repo, branch)
    old = ref_of(repo, branch) if exists else git(repo, "rev-parse", f"{target}^{{commit}}")
    found = merged_in(repo, branch, head) if exists else None
    if found:       # a repeat: the expected head is the one the merge was made on
        if expected is not None and git(repo, "rev-parse", f"{found}^1") != expected:
            raise RefMoved(f"{branch} holds the merge of {member.reference} on a head other than the expected "
                           f"{expected[:9]}")
        return found
    if expected is not None and old != expected:      # before anything changes, the branch not yet made included
        raise RefMoved(f"{branch} is at {old[:9]}, not at the expected {expected[:9]}")
    if branch_worktrees(repo, branch):
        raise CheckerOpen(f"{branch} is checked out in {', '.join(branch_worktrees(repo, branch))}: the group "
                          "does not change while a worktree is open on it")
    waiting = waiting_before(repo, view, member, order, target)
    if waiting:
        raise NotReady(f"{branch}: not in the group yet, merges before {member.reference} in the {order} order: "
                       + ", ".join(m.task_id for m in waiting))
    if not exists:
        made = subprocess.run(["git", "-C", str(repo), "branch", branch, target], capture_output=True, text=True)
        if made.returncode:
            raise Refused(f"the group branch {branch} cannot be made from {target}: {made.stderr.strip()[-200:]}")
    if not is_ancestor(repo, old, head):
        raise Stale(f"{branch} went ahead of the card ({old[:9]} is not in its history): merge {branch} into the card's "
                    "branch first, then merge it here again")
    made = subprocess.run(["git", "-C", str(repo), "commit-tree", "-p", old, "-p", head, "-m",
                           f"Merge {member.reference}: {member.title}", f"{head}^{{tree}}"],
                          capture_output=True, text=True, env=env_of(identity, utc))
    if made.returncode:
        raise Refused(f"commit-tree refused: {made.stderr.strip()[-200:]}")
    new = made.stdout.strip()
    moved = subprocess.run(["git", "-C", str(repo), "update-ref", f"refs/heads/{branch}", new, old],
                           capture_output=True, text=True)
    if moved.returncode:
        raise RefMoved(f"{branch} moved while the merge was made; nothing was changed: {moved.stderr.strip()[-200:]}")
    if ref_of(repo, branch) != new or git(repo, "rev-parse", f"{new}^1", f"{new}^2").split() != [old, head]:
        raise BatchError(f"the readback of {branch} does not show the merge {new[:9]}")
    return new


def ref_exists(repo, branch):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"],
                          capture_output=True).returncode == 0


# -- the check of the group head and the statuses of its cards ------------------------------------------------------

MERGED = "merged"


class QaFailed(Refused):
    """The QA's verdict for this head is `fail`: `merged` is the merge when the check came after it, else None."""

    def __init__(self, text, merged=None, evidence=""):
        super().__init__(text)
        self.merged, self.evidence = merged, evidence


class QaLeaseLost(Refused):
    """The Allocation of the step ran out: its result is void; the next call asks for a new step."""


class CheckPending(Refused):
    """The step's Allocation is not closed on the server yet (a refused or unreachable DELETE): the delivery waits and
    the next pass deletes it again; no result is taken before."""


class QaBroken(BatchError):
    """The step cannot answer (no QA, no server, a task without a verdict): the owner looks at it."""


class StatusPending(BatchError):
    """The Git side is done (`merge`); a status write stopped. The same call again writes the rest."""

    def __init__(self, text, merge=None):
        super().__init__(text)
        self.merge = merge


def delivery_of(paths, deliveries):
    """The deliveries (names in the project's table) the paths touch: a path equal to a prefix, or under one that ends
    in `/`; a `*.md` file never does."""
    found = set()
    for path in paths:
        if path.endswith(".md"):
            continue
        for name, prefixes in deliveries.items():
            if any(path == prefix or (prefix.endswith("/") and path.startswith(prefix)) for prefix in prefixes):
                found.add(name)
    return found


def changed(repo, base, head):
    return git(repo, "diff", "--name-only", base, head).splitlines()


def untested_paths(repo, target, head, deliveries):
    """The delivery paths the target changed since `head` forked from it: the merge would put them next to the tested
    head, a combination no check has seen (a change of the paths voids the check)."""
    base = git(repo, "merge-base", target, head)
    return [path for path in changed(repo, base, target) if delivery_of([path], deliveries)]


def locked_integration(repo, wait, action):
    """`action` under the repository's `integration.lock`, the lock every merge into the target takes."""
    try:
        with exclusive(common_dir(repo) / "integration.lock", wait):
            return action()
    except LockBusy:
        raise Waiting("integration.lock is taken by another merge") from None


def checker_of(view, order="epic"):
    """The last open card in the merge order delivers the group; a closed card cannot be taken, so it never does (when
    every member is closed, the last one stands)."""
    line = in_order(view.members, order)
    return next((member for member in reversed(line) if member.open), line[-1])


def waiting_members(repo, view, branch, target, order="epic"):
    last = checker_of(view, order)
    return [m for m in view.members if m is not last and m.open and not in_batch(repo, branch, target, m.reference)]


def add_checker(repo, branch, path):
    """The worktree of the last card, on the group branch itself (no `-b`). Only one worktree can hold the branch."""
    if branch_worktrees(repo, branch):
        raise CheckerOpen(f"{branch} is already checked out in {', '.join(branch_worktrees(repo, branch))}")
    made = subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(path), branch], capture_output=True,
                          text=True)
    if made.returncode:
        raise CheckerOpen(f"git refused the checker worktree: {made.stderr.strip()[-200:]}")


def commit_problems(worktree, target, head, members):
    """Every commit above the target carries a `Task:` line of a member (merge commits of the group have none)."""
    wanted = {f"Task: {m.reference}" for m in members}
    problems = []
    for sha in git(worktree, "rev-list", "--no-merges", f"{target}..{head}").splitlines():
        lines = {line.rstrip() for line in git(worktree, "log", "-1", "--format=%B", sha).splitlines()}
        if not lines & wanted:
            problems.append(f"{sha[:9]}: no `Task:` line of a member of the group")
    return problems


def qa_of(repo, branch, head, qa, stage, merged=None):
    """The verdict of the step for this head and stage, or None while it runs. A result of another head or stage, a
    head that moved meanwhile and a lease that ran out are refusals: nothing is taken from them."""
    if ref_of(repo, branch) != head:
        raise Stale(f"{branch} is not at {head[:9]} any more: the check is not asked for a head that is gone")
    try:
        verdict = qa(head, stage)
    except qa_step.LeaseLost as error:
        raise QaLeaseLost(f"the lease of the check of {head[:9]} ran out ({error}): its result is void; the next "
                          "call asks for a new step") from error
    except qa_step.AllocationOpen as error:
        raise CheckPending(str(error)) from error
    except qa_step.QaError as error:
        raise QaBroken(f"the check of {head[:9]} cannot be made: {error}") from error
    if ref_of(repo, branch) != head:
        raise Stale(f"{branch} moved while the check ran; the result is for {head[:9]}")
    if verdict is None:
        return None
    if verdict.sha != head or verdict.stage != stage:
        raise Stale(f"the check brought a result for {verdict.stage} {verdict.sha[:9]}, not for {stage} {head[:9]}: "
                    "nothing is taken from it")
    if verdict.outcome != "pass":
        raise QaFailed(f"the check of {head[:9]} failed: {verdict.evidence}", merged, verdict.evidence)
    return verdict


def open_of(port, number, branch, member_number):
    view = port.batch(number)
    if view is None or view.branch != branch:
        return None
    return next((m.open for m in view.members if m.number == member_number), None)


def settle_members(port, number, branch, members, status, executor, merged, write=None):
    """The members' statuses in the group's order (the last card last), each read back; the first that fails stops the
    call with `StatusPending` and the repeat starts where it stopped. A member is released by the executor that holds it.
    `write(member, status, holder)` makes a member's write when the caller keeps a journal of it (default
    `port.settle`); a `HandoffError` from it is a stopped write."""
    for member in members:
        view = port.batch(number)
        if view is None or view.branch != branch:
            return          # the epic is closed: every status was written
        current = next((m for m in view.members if m.number == member.number), member)
        if not current.open:
            continue
        try:
            (write or (lambda m, st, holder: port.settle(m.number, st, holder)))(member, status, current.holder or executor)
        except handoff.HandoffError as error:
            raise StatusPending(f"merged ({merged[:9]}); the status of {member.reference} is not written: {error}",
                                merged) from error
        if open_of(port, number, branch, member.number):
            raise StatusPending(f"{member.reference}: the status did not read back as {status}", merged)
