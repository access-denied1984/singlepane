"""The local delivery of a batch (`delivery = "local"`): the runbook's «Партия» (docs/runbooks/agent-coordination.md)
done by the harness, in Git and in the tracker, from the batch branch to the local target and no further.

- A member task is merged into the batch branch from its worktree under `integration.lock`: the old head is read, must
  be an ancestor of the task's head and, when the caller names one, must be the expected head; the merge commit is made
  with `commit-tree` and the ref moves with `update-ref <ref> <new> <old>`, so a head that moved meanwhile moves
  nothing (the fence). The status `in-batch` is written only after the readback of the ref. A member of another batch,
  the check task and a batch whose branch is checked out somewhere are refused.
- The check task is taken last (every other member `in-batch` or closed) in a worktree on the batch branch itself.
- The delivery: the final tests run on the batch head, then the runbook's table decides what stands between them and
  the merge. `plain` (no live step): nothing. `before` (a live step and a change in a path of the project's table of
  deliveries): the step `check` (check_step.py) on the batch head, and the merge only after its `pass` for that head.
  `after` (a live step and no delivery path touched): the owner's Yes/No (`approvals.gate`, bound to this head) before
  the merge, the step `check` after it. The merge into the target is one `--no-ff` merge of the tested SHA under the
  lock, with the batch ref checked again inside it. Then the members' statuses by the table (`merged`; `verified-live`
  after a passed check; `awaiting-live-check` after a merge that awaits its check), each read back, and the batch line
  goes last, after the last status. A stop anywhere after the merge is settled from Git and the tracker: the next call
  finds the head merged and writes only what is left, never a second merge, never a second test run. The core knows no
  project: the table of deliveries, the gate and the step come in as arguments.
- Nothing here touches a remote: no fetch, no push, no pull request; the scenario is run by the step's tester, not
  here.
"""
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import check_step, handoff
from .git_tools import git
from .local_delivery import LOCK_WAIT, LockBusy, exclusive, merged_in, message_problems, worktrees

IN_BATCH, MERGED, VERIFIED = "in-batch", "merged", "verified-live"
AWAITING_MERGE, AWAITING_LIVE = "awaiting-merge", "awaiting-live-check"
FINAL = {"plain": MERGED, "before": VERIFIED, "after": AWAITING_LIVE}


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
    """A member is not `in-batch` or closed yet."""


class TestsFailed(Refused):
    __test__ = False


class CheckFailed(Refused):
    """The tester's verdict for this head is `fail`: `merged` is the merge when the check came after it, else None."""

    def __init__(self, text, merged=None, evidence=""):
        super().__init__(text)
        self.merged, self.evidence = merged, evidence


class CheckLeaseLost(Refused):
    """The Allocation of the step ran out: its result is void; the next call asks for a new step."""


class CheckPending(Refused):
    """The step's Allocation is not closed on the server yet (a refused or unreachable DELETE): the delivery waits and
    the next pass deletes it again; no result is taken before."""


class TargetMoved(Stale):
    """The target changed a delivery path after the head was checked: the check is void and the batch branch has to take
    the target in first (the worker's merge), then the new head is checked."""


class CheckBroken(BatchError):
    """The step cannot answer (no tester, no server, a task without a verdict): the owner looks at it."""


class Declined(Refused):
    """The owner answered No to the merge of this head."""


class Conflict(Refused):
    """The merge conflicts; it was aborted and the target is as it was."""


class Waiting(BatchError):
    """A condition that clears by itself: the lock is busy, the main tree is dirty or off the target."""


class StatusPending(BatchError):
    """The Git side is done (`merge`); a status write stopped. The same call again writes the rest."""

    def __init__(self, text, merge=None):
        super().__init__(text)
        self.merge = merge


@dataclass(frozen=True)
class Delivered:
    phase: str                  # PAUSED (waits for the owner's Yes), CHECKING (the check before the merge runs), LIVE_PENDING (merged, the check after it runs), MERGED
    mode: str                   # plain, after, settled (an earlier call finished it all)
    merged: str | None = None


# -- paths ----------------------------------------------------------------------------------------------------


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


def is_ancestor(repo, old, new):
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", old, new],
                          capture_output=True).returncode == 0


def classify(members, touches):
    """`plain`: no card has a live step. `before`: a live step and a change in a delivery path: the step `check` on
    the batch head before the merge. `after`: a live step and no delivery touched: the merge waits for the owner's Yes,
    the step follows it."""
    if not any(member.live for member in members):
        return "plain"
    return "before" if touches else "after"


# -- the lock, the ref, the target ---------------------------------------------------------------------------


def common_dir(repo):
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def ref_of(repo, branch):
    return git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")


def batch_of(port, number, branch):
    view = port.batch(number)
    if view is None or view.branch != branch:
        raise Foreign(f"#{number} is not a card of the batch {branch}"
                      + (f" (its batch is {view.branch})" if view else " (it is in no batch)"))
    return view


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


def locked(repo, wait, action):
    try:
        with exclusive(common_dir(repo) / "integration.lock", wait):
            return action()
    except LockBusy:
        raise Waiting("integration.lock is taken by another merge") from None


def status_of(port, number, branch, member_number):
    view = port.batch(number)
    if view is None or view.branch != branch:
        return None
    return next((m.status for m in view.members if m.number == member_number), None)


# -- a member task -------------------------------------------------------------------------------------------


def integrate_member(repo, port, number, worktree, *, branch, executor, expected=None, identity=None, utc=False,
                     wait=LOCK_WAIT):
    """Merges the head of the task's worktree into the batch branch and writes `in-batch` after the readback.
    Returns the merge commit. A repeat after a complete or a half-complete integration finds the head merged in the
    branch and writes only the status."""
    view = batch_of(port, number, branch)
    member = next((m for m in view.members if m.number == number), None)
    if member is None or member is view.members[-1]:
        raise Foreign(f"#{number} is not a task of the batch {branch}: the last card of the queue is its check task")
    if not clean(worktree):
        raise Refused(f"{worktree} has uncommitted changes")
    head = git(worktree, "rev-parse", "HEAD")
    if not merged_in(repo, branch, head):
        problems = message_problems(Path(worktree), branch, head, member.reference)
        if problems:
            raise Refused("the commits are not ready to be merged: " + "; ".join(problems))
    merge = locked(repo, wait, lambda: merge_into_batch(repo, branch, head, expected, member, identity, utc))
    try:
        port.settle(number, IN_BATCH, executor)
    except handoff.HandoffError as error:
        raise StatusPending(f"merged into {branch} ({merge[:9]}), the status is not written: {error}", merge) from error
    if status_of(port, number, branch, number) != IN_BATCH:
        raise StatusPending(f"{member.reference}: the status did not read back as {IN_BATCH}", merge)
    return merge


def merge_into_batch(repo, branch, head, expected, member, identity, utc):
    found = merged_in(repo, branch, head)
    if found:
        return found
    if branch_worktrees(repo, branch):
        raise CheckerOpen(f"{branch} is checked out in {', '.join(branch_worktrees(repo, branch))}: the batch does not "
                          "change while a worktree is open on it")
    old = ref_of(repo, branch)
    if expected is not None and old != expected:
        raise RefMoved(f"{branch} is at {old[:9]}, not at the expected {expected[:9]}")
    if not is_ancestor(repo, old, head):
        raise Stale(f"{branch} went ahead of the task ({old[:9]} is not in its history): merge {branch} into the "
                    "task branch first, then merge it here again")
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


# -- the check task ------------------------------------------------------------------------------------------


def waiting_members(view):
    return [m for m in view.members[:-1] if m.open and m.status != IN_BATCH]


def open_checker(repo, port, number, path, *, branch, wait=LOCK_WAIT):
    """The worktree of the check task, on the batch branch itself (no `-b`), once every other member is `in-batch` or
    closed. Only one worktree can hold the branch; with it open the batch does not change."""
    view = batch_of(port, number, branch)
    if view.members[-1].number != number:
        raise Foreign(f"#{number} is not the check task of {branch}: the last card of the queue is")
    waiting = waiting_members(view)
    if waiting:
        raise NotReady(f"{branch}: not in the batch yet: " + ", ".join(f"{m.task_id} ({m.status})" for m in waiting))
    locked(repo, wait, lambda: add_checker(repo, branch, path))
    return Path(path)


def add_checker(repo, branch, path):
    if branch_worktrees(repo, branch):
        raise CheckerOpen(f"{branch} is already checked out in {', '.join(branch_worktrees(repo, branch))}")
    made = subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(path), branch], capture_output=True,
                          text=True)
    if made.returncode:
        raise CheckerOpen(f"git refused the checker worktree: {made.stderr.strip()[-200:]}")


# -- the delivery --------------------------------------------------------------------------------------------


def deliver(repo, port, number, *, branch, target, worktree, executor, run_tests, check, gate, deliveries,
            identity=None, utc=False, wait=LOCK_WAIT):
    """The check task's delivery of the batch. `run_tests(worktree)` is the final run on the batch head (True on a
    pass). `check(head, stage)` is the step `check` (check_step.py): a `Verdict`, or None while the tester works.
    `gate(head)` is the owner's Yes/No for the merge of this head (`approvals.gate`): `go`, `wait` or `stop`.
    `deliveries` is the project's table of paths. None of them is a flag the caller sets: a verdict counts only for the
    head it names. Returns `Delivered`; raises a `BatchError`."""
    head = ref_of(repo, branch)
    if port.batch(number) is None and merged_in(repo, target, head):     # the batch line went: all of it was done
        return Delivered("MERGED", "settled", merged_in(repo, target, head))
    view = batch_of(port, number, branch)
    if view.members[-1].number != number:
        raise Foreign(f"#{number} is not the check task of {branch}")
    merged = merged_in(repo, target, head)
    if merged:      # settled from Git: what the merge brought decides the mode
        touches = delivery_of(changed(repo, f"{merged}^1", merged), deliveries)
    else:
        touches = delivery_of(changed(repo, git(repo, "merge-base", target, head), head), deliveries)
    mode = classify(view.members, touches)
    if not merged:
        merged = pre_merge(repo, port, view, branch, target, worktree, run_tests, check, gate, mode, executor, identity,
                           utc, wait, head, deliveries)
        if merged is None:
            return Delivered("PAUSED" if mode == "after" else "CHECKING", mode)
    settle_members(port, number, branch, view.members, FINAL[mode], executor, merged)
    if mode == "after":     # merged and awaiting its check: the batch line stays until the check passed
        if check_of(repo, branch, head, check, "after", merged) is None:
            return Delivered("LIVE_PENDING", mode, merged)
        settle_members(port, number, branch, view.members, VERIFIED, executor, merged)
    after = port.batch(number)
    if after is not None and after.branch == branch:
        try:
            port.drop_batch(after.holder)
        except handoff.HandoffError as error:
            raise StatusPending(f"the statuses are written, the batch line of #{after.holder} is not: {error}",
                                merged) from error
    return Delivered("MERGED", mode, merged)


def check_of(repo, branch, head, check, stage, merged=None):
    """The verdict of the step for this head and stage, or None while it runs. A result of another head or stage, a
    head that moved meanwhile and a lease that ran out are refusals: nothing is taken from them."""
    if ref_of(repo, branch) != head:
        raise Stale(f"{branch} is not at {head[:9]} any more: the check is not asked for a head that is gone")
    try:
        verdict = check(head, stage)
    except check_step.LeaseLost as error:
        raise CheckLeaseLost(f"the lease of the check of {head[:9]} ran out ({error}): its result is void; the next "
                             "call asks for a new step") from error
    except check_step.AllocationOpen as error:
        raise CheckPending(str(error)) from error
    except check_step.CheckError as error:
        raise CheckBroken(f"the check of {head[:9]} cannot be made: {error}") from error
    if ref_of(repo, branch) != head:
        raise Stale(f"{branch} moved while the check ran; the result is for {head[:9]}")
    if verdict is None:
        return None
    if verdict.sha != head or verdict.stage != stage:
        raise Stale(f"the check brought a result for {verdict.stage} {verdict.sha[:9]}, not for {stage} {head[:9]}: "
                    "nothing is taken from it")
    if verdict.outcome != "pass":
        raise CheckFailed(f"the check of {head[:9]} failed: {verdict.evidence}", merged, verdict.evidence)
    return verdict


def pre_merge(repo, port, view, branch, target, worktree, run_tests, check, gate, mode, executor, identity, utc, wait,
              head, deliveries):
    if worktrees(repo).get(os.path.realpath(worktree)) != branch:
        raise Foreign(f"{worktree} is not a worktree on the batch branch {branch}: the check runs on the branch itself")
    if not clean(worktree) or git(worktree, "rev-parse", "HEAD") != head:
        raise Stale(f"{worktree} is not clean at the batch head {head[:9]}")
    waiting = waiting_members(view)
    if waiting:
        raise NotReady(f"{branch}: not in the batch: " + ", ".join(f"{m.task_id} ({m.status})" for m in waiting))
    problems = commit_problems(worktree, target, head, view.members)
    if problems:
        raise Refused("the commits above the target are not in order: " + "; ".join(problems))
    if not run_tests(worktree):
        raise TestsFailed(f"the final tests failed on {head[:9]}")
    if ref_of(repo, branch) != head or git(worktree, "rev-parse", "HEAD") != head or not clean(worktree):
        raise Stale(f"{branch} moved while the tests ran; the run was on {head[:9]}")
    if mode == "before" and check_of(repo, branch, head, check, "before") is None:
        return None
    if mode == "after":
        answer = gate(head)
        if answer == "stop":
            raise Declined(f"the owner said No to the merge of {branch} at {head[:9]}")
        if answer != "go":
            port.settle(view.members[-1].number, AWAITING_MERGE, executor, hold=True)
            return None
    return locked(repo, wait, lambda: merge_into_target(repo, branch, target, head, view.members[-1], identity, utc,
                                                        deliveries if mode == "before" else None))


def commit_problems(worktree, target, head, members):
    """Every commit above the target carries a `Task:` line of a member (merge commits of the batch have none)."""
    wanted = {f"Task: {m.reference}" for m in members}
    problems = []
    for sha in git(worktree, "rev-list", "--no-merges", f"{target}..{head}").splitlines():
        lines = {line.rstrip() for line in git(worktree, "log", "-1", "--format=%B", sha).splitlines()}
        if not lines & wanted:
            problems.append(f"{sha[:9]}: no `Task:` line of a member of the batch")
    return problems


def untested_paths(repo, target, head, deliveries):
    """The delivery paths the target changed since `head` forked from it: the merge would put them next to the tested
    head, a combination no check has seen (the runbook: a change of the paths voids the check)."""
    base = git(repo, "merge-base", target, head)
    return [path for path in changed(repo, base, target) if delivery_of([path], deliveries)]


def merge_into_target(repo, branch, target, head, checker, identity, utc, deliveries=None):
    """Under the lock: the batch ref is still the tested head, the main tree is clean and on the target, and the
    tested SHA (not the name) is merged `--no-ff`. `deliveries` (a check before the merge) also means the target has
    not changed a delivery path since the head forked from it."""
    found = merged_in(repo, target, head)
    if found:
        return found
    if ref_of(repo, branch) != head:
        raise Stale(f"{branch} is not at the tested head {head[:9]} any more: nothing is merged")
    if deliveries:
        moved = untested_paths(repo, target, head, deliveries)
        if moved:
            raise TargetMoved(f"{target} changed {', '.join(moved[:5])} since {head[:9]} was checked: the check is void; merge "
                        f"{target} into the batch branch and check the new head")
    if git(repo, "status", "--porcelain"):
        raise Waiting("the main tree has uncommitted changes (it must be clean)")
    current = git(repo, "branch", "--show-current")
    if current != target:
        raise Waiting(f"the main tree is on {current or 'a detached head'}, not on {target}")
    before = git(repo, "rev-parse", target)
    merge = subprocess.run(["git", "-C", str(repo), "merge", "--no-ff", "-m", f"Merge {checker.reference}: "
                            f"{checker.title}", head], capture_output=True, text=True, env=env_of(identity, utc))
    if merge.returncode:
        files = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", "--diff-filter=U"],
                               capture_output=True, text=True).stdout.split()
        subprocess.run(["git", "-C", str(repo), "merge", "--abort"], capture_output=True)
        if git(repo, "status", "--porcelain") or git(repo, "rev-parse", target) != before:
            raise BatchError(f"a refused merge left {repo} not as it was; look at it first")
        if files:
            raise Conflict(f"merging {head[:9]} into {target} conflicts in {', '.join(files)}; aborted, {target} is "
                           f"untouched: merge {target} into the batch branch in a worktree")
        raise Refused(f"git refused the merge: {(merge.stderr or merge.stdout).strip()[-300:]}")
    found = merged_in(repo, target, head)
    if not found:
        raise BatchError(f"the readback of {target} does not show a merge of {head[:9]}")
    return found


def settle_members(port, number, branch, members, status, executor, merged):
    """The members' statuses in the queue's order (the check task last), each read back; the first that fails stops
    the call with `StatusPending` and the repeat starts where it stopped."""
    for member in members:
        view = port.batch(number)
        if view is None or view.branch != branch:
            return          # the batch line is gone: every status was written before it
        present = status_of(port, number, branch, member.number)
        if present == status or (status == AWAITING_LIVE and present == VERIFIED):     # never one step back
            continue
        try:
            port.settle(member.number, status, executor)
        except handoff.HandoffError as error:
            raise StatusPending(f"merged ({merged[:9]}); the status of {member.reference} is not written: {error}",
                                merged) from error
        after = status_of(port, number, branch, member.number)
        if after is not None and after != status:
            raise StatusPending(f"{member.reference}: the status did not read back as {status}", merged)
