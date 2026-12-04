"""The local delivery of a batch (`delivery = "local"`): the runbook's «Партия» (docs/runbooks/agent-coordination.md)
done by the harness, in Git and in the tracker, from the batch branch to the local target and no further.

- A member task is merged into the batch branch from its worktree under `integration.lock`: the old head is read, must
  be an ancestor of the task's head and, when the caller names one, must be the expected head; the merge commit is made
  with `commit-tree` and the ref moves with `update-ref <ref> <new> <old>`, so a head that moved meanwhile moves
  nothing (the fence). That the member is in the batch is read back from the ref (`in_batch`); no status is written
  and the member stays with its run until the batch is delivered. A member of another batch, the last card of the
  batch and a batch whose branch is checked out somewhere are refused.
- The last card of the batch (the last of its blockers' order) delivers it: it is taken once every other member is in
  the batch or closed, in a worktree on the batch branch itself.
- The delivery: the final tests run on the batch head, then the project's table decides what stands between them and
  the merge. `plain` (no QA block in the epic or a member): nothing. `before` (a QA block and a change in a path of the
  project's table of deliveries): the step `qa` (qa_step.py) on the batch head, and the merge only after its `pass` for
  that head. `after` (a QA block and no delivery path touched): the owner's Yes/No (`approvals.gate`, bound to this
  head) before the merge, the step `qa` after it. The merge into the target is one `--no-ff` merge of the tested SHA
  under the lock, with the batch ref checked again inside it. Then every member is finished (status `merged`, each read
  back; after a merge that awaits its step `qa`, only once the step has passed). A stop anywhere after the merge is
  settled from Git and the tracker: the next call finds the head merged and writes only what is left, never a second
  merge, never a second test run. The core knows no project: the table of deliveries, the gate and the step come in as
  arguments.
- Nothing here touches a remote: no fetch, no push, no pull request; the scenario is run by the step's QA, not
  here.
"""
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import qa_step, handoff
from ..adapters.github.git_tools import git
from .local_delivery import LOCK_WAIT, LockBusy, exclusive, merged_in, message_problems, worktrees

MERGED = "merged"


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


class TestsFailed(Refused):
    __test__ = False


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


class TargetMoved(Stale):
    """The target changed a delivery path after the head was checked: the check is void and the batch branch has to take
    the target in first (the worker's merge), then the new head is checked."""


class QaBroken(BatchError):
    """The step cannot answer (no QA, no server, a task without a verdict): the owner looks at it."""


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


def classify(view, touches):
    """`plain`: no QA block in the epic or a member. `before`: a QA block and a change in a delivery path: the step `qa`
    on the batch head before the merge. `after`: a QA block and no delivery touched: the merge waits for the owner's
    Yes, the step follows it."""
    if not view.live and not any(member.live for member in view.members):
        return "plain"
    return "before" if touches else "after"


# -- the lock, the ref, the target ---------------------------------------------------------------------------


def common_dir(repo):
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def ref_of(repo, branch):
    return git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")


def batch_of(port, number, branch, order="epic"):
    view = port.batch(number)
    if view is None or view.branch != branch:
        raise Foreign(f"#{number} is not a card of the batch {branch}"
                      + (f" (its batch is {view.branch})" if view else " (it is in no batch)"))
    require_order(view, order)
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


def open_of(port, number, branch, member_number):
    view = port.batch(number)
    if view is None or view.branch != branch:
        return None
    return next((m.open for m in view.members if m.number == member_number), None)


# -- a member task -------------------------------------------------------------------------------------------


def integrate_member(repo, port, number, worktree, *, branch, target, expected=None, identity=None, utc=False,
                     wait=LOCK_WAIT):
    """Merges the head of the task's worktree into the batch branch and reads it back from the ref. Returns the merge
    commit. A repeat after a complete integration finds the head merged in the branch and makes no second merge."""
    view = batch_of(port, number, branch)
    member = next((m for m in view.members if m.number == number), None)
    if member is None or member is view.members[-1]:
        raise Foreign(f"#{number} is not a task of the batch {branch}: the last card of the batch delivers it")
    if not clean(worktree):
        raise Refused(f"{worktree} has uncommitted changes")
    head = git(worktree, "rev-parse", "HEAD")
    if not merged_in(repo, branch, head):
        problems = message_problems(Path(worktree), branch, head, member.reference)
        if problems:
            raise Refused("the commits are not ready to be merged: " + "; ".join(problems))
    merge = locked(repo, wait, lambda: merge_into_batch(repo, branch, head, expected, member, identity, utc))
    if not in_batch(repo, branch, target, member.reference):
        raise BatchError(f"the readback of {branch} does not show the merge of {member.reference}")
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


def checker_of(view, order="epic"):
    """The last open card in the merge order delivers the batch; a closed card cannot be taken, so it never does (when
    every member is closed, the last one stands, as before)."""
    ordered = in_order(view.members, order)
    return next((member for member in reversed(ordered) if member.open), ordered[-1])


def waiting_members(repo, view, branch, target, order="epic"):
    last = checker_of(view, order)
    return [m for m in view.members if m is not last and m.open and not in_batch(repo, branch, target, m.reference)]


def open_checker(repo, port, number, path, *, branch, target, order="epic", wait=LOCK_WAIT):
    """The worktree of the last card, on the batch branch itself (no `-b`), once every other member is in the batch or
    closed. Only one worktree can hold the branch; with it open the batch does not change."""
    view = batch_of(port, number, branch, order)
    if checker_of(view, order).number != number:
        raise Foreign(f"#{number} is not the last card of {branch}: the last card of the batch is")
    waiting = waiting_members(repo, view, branch, target, order)
    if waiting:
        raise NotReady(f"{branch}: not in the batch yet: " + ", ".join(m.task_id for m in waiting))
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


def deliver(repo, port, number, *, branch, target, worktree, executor, run_tests, qa, gate, deliveries,
            identity=None, utc=False, wait=LOCK_WAIT, finalize=None, on_merge=None, order="epic"):
    """The check task's delivery of the batch. `run_tests(worktree)` is the final run on the batch head (True on a
    pass). `qa(head, stage)` is the step `qa` (qa_step.py): a `Verdict`, or None while the QA works.
    `gate(head)` is the owner's Yes/No for the merge of this head (`approvals.gate`): `go`, `wait` or `stop`.
    `on_merge(head)` is called just before the merge into the target. `deliveries` is the project's table of paths. None of them is a flag the caller sets: a verdict counts only for the
    head it names. Returns `Delivered`; raises a `BatchError`."""
    head = ref_of(repo, branch)
    if port.batch(number) is None and merged_in(repo, target, head):     # the epic closed: all of it was done
        return Delivered("MERGED", "settled", merged_in(repo, target, head))
    view = batch_of(port, number, branch, order)
    if checker_of(view, order).number != number:
        raise Foreign(f"#{number} is not the check task of {branch}")
    merged = merged_in(repo, target, head)
    if merged:      # settled from Git: what the merge brought decides the mode
        touches = delivery_of(changed(repo, f"{merged}^1", merged), deliveries)
    else:
        touches = delivery_of(changed(repo, git(repo, "merge-base", target, head), head), deliveries)
    mode = classify(view, touches)
    if not merged:
        merged = pre_merge(repo, port, view, branch, target, worktree, run_tests, qa, gate, mode, executor, identity,
                           utc, wait, head, deliveries, on_merge, order)
        if merged is None:
            return Delivered("PAUSED" if mode == "after" else "CHECKING", mode)
    if mode == "after":     # merged, the step `qa` follows: the members stay as they are until it has passed
        if qa_of(repo, branch, head, qa, "after", merged) is None:
            return Delivered("LIVE_PENDING", mode, merged)
    if finalize is not None:
        try:
            finalize(head)
        except qa_step.CleanupBlocked:
            raise
        except qa_step.QaError as error:
            raise CheckPending(str(error)) from error
    settle_members(port, number, branch, view.members, MERGED, executor, merged)
    return Delivered("MERGED", mode, merged)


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


def pre_merge(repo, port, view, branch, target, worktree, run_tests, qa, gate, mode, executor, identity, utc, wait,
              head, deliveries, on_merge=None, order="epic"):
    if worktrees(repo).get(os.path.realpath(worktree)) != branch:
        raise Foreign(f"{worktree} is not a worktree on the batch branch {branch}: the check runs on the branch itself")
    if not clean(worktree) or git(worktree, "rev-parse", "HEAD") != head:
        raise Stale(f"{worktree} is not clean at the batch head {head[:9]}")
    waiting = waiting_members(repo, view, branch, target, order)
    if waiting:
        raise NotReady(f"{branch}: not in the batch: " + ", ".join(m.task_id for m in waiting))
    problems = commit_problems(worktree, target, head, view.members)
    if problems:
        raise Refused("the commits above the target are not in order: " + "; ".join(problems))
    if not run_tests(worktree):
        raise TestsFailed(f"the final tests failed on {head[:9]}")
    if ref_of(repo, branch) != head or git(worktree, "rev-parse", "HEAD") != head or not clean(worktree):
        raise Stale(f"{branch} moved while the tests ran; the run was on {head[:9]}")
    if mode == "before" and qa_of(repo, branch, head, qa, "before") is None:
        return None
    if mode == "after":
        answer = gate(head)
        if answer == "stop":
            raise Declined(f"the owner said No to the merge of {branch} at {head[:9]}")
        if answer != "go":
            return None
    def merge():
        if on_merge is not None:
            on_merge(head)      # the step `merging` is stored just before the merge, whatever ran before it
        return merge_into_target(repo, branch, target, head, checker_of(view, order), identity, utc,
                                 deliveries if mode == "before" else None)
    return locked(repo, wait, merge)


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


def settle_members(port, number, branch, members, status, executor, merged, write=None):
    """The members' statuses in the batch's order (the last card last), each read back; the first that fails stops the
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
