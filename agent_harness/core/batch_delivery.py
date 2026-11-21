"""The local delivery of a batch (`delivery = "local"`): the runbook's «Партия» (docs/runbooks/agent-coordination.md)
done by the harness, in Git and in the tracker, from the batch branch to the local target and no further.

- A member task is merged into the batch branch from its worktree under `integration.lock`: the old head is read, must
  be an ancestor of the task's head and, when the caller names one, must be the expected head; the merge commit is made
  with `commit-tree` and the ref moves with `update-ref <ref> <new> <old>`, so a head that moved meanwhile moves
  nothing (the fence). The status `in-batch` is written only after the readback of the ref. A member of another batch,
  the check task and a batch whose branch is checked out somewhere are refused.
- The check task is taken last (every other member `in-batch` or closed) in a worktree on the batch branch itself.
- The delivery: the final tests run on the batch head, a live check of that head is demanded where the runbook's
  table demands it (an evidence of another head, or from before a change in a delivery path, is stale), the merge
  into the target is one `--no-ff` merge of the tested SHA under the lock, with the batch ref checked again inside
  it. Then the members' statuses by the table, each read back, and the batch line goes last. A stop anywhere after
  the merge is settled from Git and the tracker: the next call finds the head merged and writes only what is left,
  never a second merge, never a second test run.
- Nothing here touches a remote: no fetch, no push, no pull request; nothing runs a scenario, takes a lease or
  starts a game (live_handoff.py hands that to the main session).
"""
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import handoff
from .git_tools import git
from .local_delivery import LOCK_WAIT, LockBusy, exclusive, merged_in, message_problems, worktrees

IN_BATCH, MERGED = "in-batch", "merged"
AWAITING_MERGE, AWAITING_LIVE, VERIFIED = "awaiting-merge", "awaiting-live-check", "verified-live"
FINAL = {"plain": MERGED, "before": VERIFIED, "after": AWAITING_LIVE}

# The runbook's table of deliveries: a change touches one when it changes a path of it; `*.md` never does.
DELIVERIES = {
    "addon": ("addon/", "container/firmware/", "unlocker/", "node/lib/addon-exclude.txt"),
    "server": ("server/", "web/", "contract/", "package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml",
               ".dockerignore", "docker-compose.yml", "stand/runtime/legacy/product-compose.yaml.in",
               "stand/server-agent/agent.py", "stand/server-agent/agent.json", "stand/server-agent/reconcile.sql",
               "stand/server-agent/server-release", "stand/server-agent/copy-dump", "stand/observability/"),
}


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


class EvidenceMissing(Refused):
    """The live check the table demands is missing, failed, unfinished or of another head."""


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
    phase: str                  # PAUSED (waits for the owner's word), LIVE_PENDING (merged, live check awaited), MERGED
    mode: str                   # plain, before, after
    merged: str | None = None


def require_local(project):
    """Only a project that delivers locally; production `acme` is a preview and stays one."""
    if project.delivery != "local":
        raise Refused(f"project {project.name}: delivery is {project.delivery!r}; a batch is delivered by a project "
                      "that delivers locally, and nothing else stands in for it")


# -- paths and evidence --------------------------------------------------------------------------------------


def delivery_of(paths):
    """The deliveries the paths touch, by the runbook's table."""
    found = set()
    for path in paths:
        if path.endswith(".md"):
            continue
        for name, prefixes in DELIVERIES.items():
            if any(path == prefix or (prefix.endswith("/") and path.startswith(prefix)) for prefix in prefixes):
                found.add(name)
    return found


def changed(repo, base, head):
    return git(repo, "diff", "--name-only", base, head).splitlines()


def is_ancestor(repo, old, new):
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", old, new],
                          capture_output=True).returncode == 0


def evidence_valid(repo, evidence, head, exact=False):
    """A live check counts for `head` when it passed with its cleanup done and is of that head, or (unless `exact`)
    of an ancestor of it with no change in a delivery path since: a changed head or path voids a check (the
    runbook's table)."""
    if evidence is None or not evidence.passed or not evidence.cleanup_complete:
        return False
    if evidence.sha == head:
        return True
    if exact:
        return False
    try:
        return is_ancestor(repo, evidence.sha, head) and not delivery_of(changed(repo, evidence.sha, head))
    except subprocess.CalledProcessError:
        return False


def classify(members, touches):
    """`plain`: no card has a live step. `before`: a live step and a change in a delivery path: checked on the batch
    head before the merge. `after`: a live step and no delivery touched: the merge waits for the owner's word, the
    check follows it."""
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


def state_path(repo, branch):
    return common_dir(repo) / "harness" / "batch" / (re.sub(r"[^A-Za-z0-9._-]+", "_", branch) + ".json")


def save_state(repo, branch, **fields):
    path = state_path(repo, branch)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields, indent=1))


def load_state(repo, branch):
    path = state_path(repo, branch)
    return json.loads(path.read_text()) if path.exists() else {}


def deliver(repo, port, number, *, branch, target, worktree, executor, run_tests, evidence=None, identity=None,
            utc=False, wait=LOCK_WAIT):
    """The check task's delivery of the batch. `run_tests(worktree)` is the final run on the batch head (True on a
    pass). `evidence` is the live check's result for the head (live_handoff.Evidence). A batch whose live check
    follows the merge waits for the owner's word, which is read from the tracker (`port.owner_word`), bound to this
    head, never passed in. Returns `Delivered`; raises a `BatchError`."""
    view = batch_of(port, number, branch)
    if view.members[-1].number != number:
        raise Foreign(f"#{number} is not the check task of {branch}")
    head = ref_of(repo, branch)
    merged = merged_in(repo, target, head)
    if merged:      # settled from Git: what the merge brought decides the mode, whatever the state file says
        touches = delivery_of(changed(repo, f"{merged}^1", merged))
    else:
        touches = delivery_of(changed(repo, git(repo, "merge-base", target, head), head))
    mode = classify(view.members, touches)
    if not merged:
        merged = pre_merge(repo, port, view, branch, target, worktree, run_tests, evidence, mode, touches, executor,
                           identity, utc, wait, head)
        if merged is None:
            return Delivered("PAUSED", mode)
    save_state(repo, branch, mode=mode, merged=merged, target=target, checker=number,
               members=[m.number for m in view.members])
    settle_members(port, number, branch, view.members, FINAL[mode], executor, merged)
    after = port.batch(number)
    if after is not None and after.branch == branch:
        try:
            port.drop_batch(after.holder)
        except handoff.HandoffError as error:
            raise StatusPending(f"the statuses are written, the batch line of #{after.holder} is not: {error}",
                                merged) from error
    return Delivered("LIVE_PENDING" if mode == "after" else "MERGED", mode, merged)


def pre_merge(repo, port, view, branch, target, worktree, run_tests, evidence, mode, touches, executor, identity,
              utc, wait, head):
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
    if mode == "before" and not evidence_valid(repo, evidence, head):
        raise EvidenceMissing(f"{branch}: the batch changes a delivery path ({', '.join(sorted(touches))}): a live "
                              f"check of the head {head[:9]} that passed with its cleanup done is needed before the "
                              "merge; a check of another head or from before a change in a delivery path does not count")
    if not run_tests(worktree):
        raise TestsFailed(f"the final tests failed on {head[:9]}")
    if ref_of(repo, branch) != head or git(worktree, "rev-parse", "HEAD") != head or not clean(worktree):
        raise Stale(f"{branch} moved while the tests ran; the run was on {head[:9]}")
    if mode == "after":
        checker = view.members[-1]
        port.ask_word(checker.number, head)
        if not port.owner_word(checker.number, head):
            port.settle(checker.number, AWAITING_MERGE, executor)
            return None
    return locked(repo, wait, lambda: merge_into_target(repo, branch, target, head, view.members[-1], identity, utc))


def commit_problems(worktree, target, head, members):
    """Every commit above the target carries a `Task:` line of a member (merge commits of the batch have none)."""
    wanted = {f"Task: {m.reference}" for m in members}
    problems = []
    for sha in git(worktree, "rev-list", "--no-merges", f"{target}..{head}").splitlines():
        lines = {line.rstrip() for line in git(worktree, "log", "-1", "--format=%B", sha).splitlines()}
        if not lines & wanted:
            problems.append(f"{sha[:9]}: no `Task:` line of a member of the batch")
    return problems


def merge_into_target(repo, branch, target, head, checker, identity, utc):
    """Under the lock: the batch ref is still the tested head, the main tree is clean and on the target, and the
    tested SHA (not the name) is merged `--no-ff`."""
    found = merged_in(repo, target, head)
    if found:
        return found
    if ref_of(repo, branch) != head:
        raise Stale(f"{branch} is not at the tested head {head[:9]} any more: nothing is merged")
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
        if status_of(port, number, branch, member.number) == status:
            continue
        try:
            port.settle(member.number, status, executor)
        except handoff.HandoffError as error:
            raise StatusPending(f"merged ({merged[:9]}); the status of {member.reference} is not written: {error}",
                                merged) from error
        after = status_of(port, number, branch, member.number)
        if after is not None and after != status:
            raise StatusPending(f"{member.reference}: the status did not read back as {status}", merged)


def finish_live(repo, port, number, *, branch, executor, evidence):
    """After the owner's word and the merge (`after` mode): the live check of the merged head passed with its
    cleanup done, then every member is `verified-live`. A repeat writes nothing."""
    state = load_state(repo, branch)
    merged = state.get("merged")
    if not merged or state.get("mode") != "after" or state.get("checker") != number:
        raise Refused(f"{branch}: no merged batch awaits a live check for #{number}")
    target = state["target"]
    current = ref_of(repo, target)
    if not evidence_valid(repo, evidence, merged, exact=True) or not is_ancestor(repo, merged, current) \
            or delivery_of(changed(repo, merged, current)):
        raise EvidenceMissing(f"{branch}: a live check of the merged head {merged[:9]} that passed with its cleanup "
                              f"done is needed, and {target} must not have changed a delivery path since "
                              f"({current[:9]})")
    for member_number in state["members"]:
        try:
            port.settle(member_number, VERIFIED, executor)
        except handoff.HandoffError as error:
            raise StatusPending(f"#{member_number} is not written as {VERIFIED}: {error}", merged) from error
