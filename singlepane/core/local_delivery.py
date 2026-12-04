"""The local delivery strategy (`delivery = "local"`): one allowed single card (a live step included: its live check is
the step `qa`, qa_step.py), delivered into the local target branch, and the Git remote is never touched.

The harness does the Git and the tracker side of the runbook's «Вливание результата» (docs/runbooks/
agent-coordination.md) itself, in this order:

- start: the card is read, must be open and free, and is claimed for the executor
  `harness:<run>` before any worktree, branch or board task exists. Two starts of one card (a tick and a manual
  start) meet at a per-run lock; a claim lost to another executor (a `/task` session) leaves no trace. A failed
  worktree gives the claim back to the pool; a started run keeps it.
- deliver: the board task is done, the worktree is clean, every commit above the target carries `Task: <ID> #<N>`
  and passes the repository's `commit-msg` hook, the project check passed on that head; then, under the runbook's
  `integration.lock`, `git merge --no-ff` into the target in the main tree, which must be clean and on the target.
  A conflict is aborted at once and goes back to the worker as a merge of the target into the task branch (the
  check runs again on the new head); a refused merge (the hook) and a card that changed under the run (another holder) stop with the owner. A card with a live step follows the runbook's table (batch_delivery.py,
  `classify`): the step `qa` before the merge, or the owner's Yes (`approvals.gate`) before it and the step after. Nothing is fetched, pushed or opened: no pull request stands in for the base.
- the status: after the merge the run is `STATUS_PENDING` and the card is finished through the handoff port
  (handoff.py). A stop between the merge and the status is settled from Git: the next pass finds the head in the
  target and finishes the status without a second merge. A failed write never frees the card (READY) or finishes
  it (DONE); the run stays `STATUS_PENDING` and the next pass repeats the same call.
"""
import fcntl
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import handoff, item_gate, kanban_run, status_journal
from .language import say
from ..adapters.github.git_tools import git
from ..settings import config

LOCK_WAIT = 600          # seconds a merge waits for `integration.lock`, as the runbook's `flock -w 600`
POLL = 0.1
PENDING = "STATUS_PENDING"


class LockBusy(Exception):
    """The lock stayed taken for the whole wait."""


def executor_of(run_id):
    return f"harness:{run_id}"


@contextmanager
def exclusive(path, wait):
    """An exclusive `flock` on `path`, polled for at most `wait` seconds (the lock the runbook's `flock` takes)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockBusy(str(path)) from None
                time.sleep(POLL)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# -- start ---------------------------------------------------------------------------------------------------


def worktrees(repo):
    """`{path: branch or None}` of the repository's worktrees."""
    found, path = {}, None
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = os.path.realpath(line.removeprefix("worktree "))      # one spelling of a path, as Git prints it
            found[path] = None
        elif line.startswith("branch ") and path:
            found[path] = line.removeprefix("branch refs/heads/")
    return found


def batch_of(project, number, run_id, port):
    """`{"branch", "checker"}` when the card belongs to an open batch (the port's `batch`), else None. `checker` is the
    last card of the batch: it delivers it. The batch branch is made from the target when the first card of the batch is
    taken. The last card before every other card is in the batch or closed is a refusal: the run waits for the tick or
    the owner to start it later."""
    from . import batch_delivery, group_delivery       # they build on this module's lock and Git helpers
    if group_delivery.settings(project)[0] == "none":      # one card per delivery: no group, no group branch
        return None
    read = getattr(port, "batch", None)
    try:
        view = read(number) if read else None
    except handoff.HandoffError as error:
        raise kanban_run.KanbanError(f"{run_id}: the batch of the card cannot be read: {error}") from error
    if view is None:
        return None
    if subprocess.run(["git", "-C", str(project.repo), "rev-parse", "--verify", "--quiet",
                       f"refs/heads/{view.branch}^{{commit}}"], capture_output=True).returncode:
        made = subprocess.run(["git", "-C", str(project.repo), "branch", view.branch, project.target],
                              capture_output=True, text=True)
        if made.returncode:
            raise kanban_run.KanbanError(f"{run_id}: the batch branch {view.branch} cannot be made from {project.target}: "
                                         f"{made.stderr.strip()[-200:]}")
    order = group_delivery.settings(project)[1]
    try:
        group_delivery.require_order(view, order)
    except group_delivery.Refused as error:
        raise kanban_run.KanbanError(f"{run_id}: {error}") from error
    checker = batch_delivery.checker_of(view, order).number == number      # the last card in the merge order
    waiting = batch_delivery.waiting_members(project.repo, view, view.branch, project.target, order) if checker else []
    if waiting:
        raise kanban_run.KanbanError(f"{run_id} is the last card of {view.branch}: it is not taken before every other "
                                     "card is in the batch or closed: " + ", ".join(m.task_id for m in waiting))
    return {"branch": view.branch, "checker": checker}


def require_checkpoints(port, number, run_id, *, head=None):
    checkpoint_blockers = getattr(port, "checkpoint_blockers", None)
    if checkpoint_blockers is not None:
        try:
            waiting = checkpoint_blockers(number, head=head) if head else checkpoint_blockers(number)
        except handoff.HandoffError as error:
            raise kanban_run.KanbanError(f"{run_id}: checkpoint prerequisites cannot be read: {error}") from error
        if waiting:
            refs = ", ".join(f"#{blocker}" for blocker in waiting)
            raise kanban_run.KanbanError(f"{run_id}: no verified QA checkpoint for {refs}: not taken")


def take(project, number, run_id, port, before_claim=None):
    """Reads the card and claims it for the run's executor; returns the `Look` and its batch (None for a single
    card). Every refusal is a `KanbanError` raised before anything exists: no worktree, no branch, no board task."""
    executor = executor_of(run_id)
    try:
        look = port.look(number)
    except handoff.HandoffError as error:
        raise kanban_run.KanbanError(f"{run_id}: the card cannot be read: {error}") from error
    if not look.open:
        raise kanban_run.KanbanError(f"{run_id} is closed in the tracker")
    if look.holder not in (None, executor):
        raise kanban_run.KanbanError(f"{run_id} is held by {look.holder}: not taken")
    if look.holder is None and not look.takeable:
        raise kanban_run.KanbanError(f"{run_id} is not takeable now (status or form): not taken")
    require_checkpoints(port, number, run_id)
    batch = batch_of(project, number, run_id, port)
    try:
        if before_claim is not None:
            before_claim()          # the marker of the write, stored before the claim writes
        port.claim(number, executor)
    except handoff.HandoffError as error:
        raise kanban_run.KanbanError(f"{run_id}: not claimed: {error}") from error
    return look, batch


def start(project, number, state_dir, tracker, *, make, on=None, on_prs=()):
    """The claim, then `make(trailer)`: kanban_run's own start with the card's trailer. Under a per-run lock, so a
    tick and a manual start of one card make one run and one claim."""
    run_id = f"{project.key}-{number}"
    if on or on_prs:
        raise kanban_run.KanbanError(f"{run_id}: a local delivery has no stack: it branches from the local "
                                     f"{project.target} and never fetches")
    try:
        port = handoff.build(tracker, project)
    except handoff.HandoffError as error:
        raise kanban_run.KanbanError(str(error)) from error
    with exclusive(kanban_run.runs_dir(state_dir) / f"{run_id}.start.lock", LOCK_WAIT):
        if (kanban_run.runs_dir(state_dir) / f"{run_id}.json").exists():
            raise kanban_run.KanbanError(f"{run_id} already has a kanban run; see `singlepane kanban show {run_id}`")
        # before the claim moves the card: the status to give back, and the marker of the claim's write
        intent, store_marker = status_journal.before_claim(project, state_dir, run_id, tracker, number)
        look, batch = take(project, number, run_id, port, store_marker)
        made = {}              # filled by `worktree add` itself, once it succeeded: the only proof of ownership
        try:
            return make(trailer=look.reference, executor=executor_of(run_id), made=made, batch=batch, intent=intent)
        except BaseException as failure:
            give_back(project, state_dir, run_id, number, port, made, failure)
            status_journal.drop_claim_marker(state_dir, run_id)
            raise


def still_made(made):
    """Whether the worktree at the path is still the one our add made. A changed stamp (someone re-made it, or even
    touched its `.git` file) means «leave it»: a stale worktree is left for the owner, never a foreign one removed."""
    try:
        stamp = (Path(made["path"]) / ".git").stat()
    except OSError:
        return False
    return (stamp.st_ino, stamp.st_ctime_ns) == tuple(made["stamp"])


def give_back(project, state_dir, run_id, number, port, made, failure):
    """A start that failed before a board task took the card over leaves nothing behind and gives the claim back to
    the pool. A run file (a failed `prepare`) stays, with its worktree, for the owner to look at."""
    path = kanban_run.runs_dir(state_dir) / f"{run_id}.json"
    run = json.loads(path.read_text()) if path.exists() else None
    if run and run.get("tasks"):
        return
    # only what this start's own `worktree add` reported as made (a refused add proves nothing: nothing is removed),
    # and only while Git still lists that path on that branch and its `.git` file is the one the add wrote
    if run is None and made and worktrees(project.repo).get(os.path.realpath(made["path"])) == made["branch"] \
            and still_made(made):
        kanban_run.stop_processes_in(made["path"])      # an Nx daemon of the failed `prepare` blocks the removal
        subprocess.run(["git", "-C", str(project.repo), "worktree", "remove", "--force", made["path"]],
                       capture_output=True)
        if not made.get("keep_branch"):         # the check task's branch is the batch's own: never deleted
            subprocess.run(["git", "-C", str(project.repo), "branch", "-D", made["branch"]], capture_output=True)
    try:
        port.release(number, executor_of(run_id))
    except handoff.HandoffError as error:
        raise kanban_run.KanbanError(f"{run_id}: {failure}; and the claim could not be given back ({error}): release "
                                     "it by hand") from failure


# -- deliver -------------------------------------------------------------------------------------------------


def stop(state_dir, s, notify, why, text, *, project=None, wake_stopped=None):
    """The run leaves the sweep for the owner: nothing was merged or written, nothing is turned into READY or DONE."""
    s.update(phase="WAITING_OWNER", error=why)
    kanban_run.write(state_dir, s)
    if project is not None:
        from . import language
        notify = language.run_notifier(notify, project, s, wake_stopped)
    notify(say("ld_stop", ref=s["ref"], title=s["title"], text=text, id=s["id"]))
    return s["phase"]


def wait(state_dir, s, notify, why):
    """A condition that clears by itself (a dirty main tree, a busy lock): the run stays `RUNNING`, the next pass
    tries again, the owner hears each reason once."""
    if s.get("waiting") != why:
        s["waiting"] = why
        kanban_run.write(state_dir, s)
        notify(say("ld_wait", ref=s["ref"], title=s["title"], why=why))
    return s["phase"]


def hook_path(worktree):
    path = git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "hooks/commit-msg")
    return path if os.access(path, os.X_OK) and Path(path).is_file() else None


def message_problems(worktree, target, head, reference):
    """What is wrong with the messages of the commits above the target: no `Task: <reference>` line, a `Task:` line
    of another card, or a refusal of the repository's `commit-msg` hook (the one that runs on `git commit`)."""
    hook, wanted, problems = hook_path(worktree), f"Task: {reference}", []
    for sha in git(worktree, "rev-list", "--reverse", f"{target}..{head}").splitlines():
        message = subprocess.run(["git", "-C", str(worktree), "log", "-1", "--format=%B", sha], check=True,
                                 capture_output=True, text=True).stdout
        lines = [line.rstrip() for line in message.splitlines()]
        if wanted not in lines:
            problems.append(f"{sha[:9]}: no line `{wanted}`")
        elif [line for line in lines if line.startswith("Task:") and line != wanted]:
            problems.append(f"{sha[:9]}: a `Task:` line other than `{wanted}`")
        if hook:
            with tempfile.NamedTemporaryFile("w", suffix=".msg", delete=False) as handle:
                handle.write(message)
            try:
                done = subprocess.run([hook, handle.name], cwd=str(worktree), capture_output=True, text=True)
            finally:
                Path(handle.name).unlink(missing_ok=True)
            if done.returncode:
                problems.append(f"{sha[:9]}: the commit-msg hook refuses it: {(done.stderr or done.stdout).strip()[-200:]}")
    return problems


def changed_under_the_run(state_dir, s, notify, look):
    """The card is no longer the run's to merge (it was released or retaken): the phase to stop with, else None."""
    executor = s.get("executor") or executor_of(s["id"])
    if not look.open or look.holder != executor:
        return stop(state_dir, s, notify, f"held by {look.holder}",
                    say("ld_held", holder=look.holder or say("ld_nobody"), executor=executor))
    return None


def precheck(project, state_dir, s, tracker, notify, head):
    """Before the project check: the card is still the run's and the commits are in order. Returns the phase to stop
    with, or None to go on. A card that cannot be read raises `HandoffError`: nothing changes."""
    port = handoff.build(tracker, project)
    look = port.look(s["number"])
    stopped = changed_under_the_run(state_dir, s, notify, look)
    if stopped:
        return stopped
    batch = s.get("batch")
    if batch and batch["checker"]:        # the commits of the whole group carry a member's `Task:`
        waiting, problems = group_problems(project, port, s, head)
        if waiting:
            return wait(state_dir, s, notify, waiting)
        if problems:
            return kanban_run.verify_failed(
                project, state_dir, s, f"The commits above {s['target']} are not in order:\n- " + "\n- ".join(problems)
                + "\n\nEvery commit of the group carries the `Task:` line of one of its cards. Reword the messages, "
                + kanban_run.RERUN + ".", notify)
        problems = []
    else:                                 # a member's commits above its batch branch, a single card's above the target
        problems = message_problems(Path(s["worktree"]), batch["branch"] if batch else s["target"], head,
                                    look.reference)
    if problems:
        return kanban_run.verify_failed(project, state_dir, s, "The commits are not ready to be merged:\n- "
                                        + "\n- ".join(problems) + f"\n\nEvery commit above {s['target']} carries the line "
                                        f"`Task: {look.reference}` and passes the repository's commit-msg hook (no "
                                        "attribution lines, no closing words before #N). Reword the messages (a "
                                        "`git rebase` with `reword`, or `git commit --amend` for the last one); no test run is "
                                        "needed for a reword.",
                                        notify)
    s["trailer"] = look.reference
    return None


def group_problems(project, port, s, head):
    """`(waiting, problems)` of the group head before its delivery: `waiting` names the members not in the group yet
    (text, or None), `problems` the commits above the target that carry no `Task:` line of a member. A group that is
    gone (its epic closed) has neither."""
    from . import batch_delivery, group_delivery
    view = port.batch(s["number"])
    if view is None:
        return None, []
    branch, order = s["batch"]["branch"], group_delivery.settings(project)[1]
    behind = batch_delivery.waiting_members(project.repo, view, branch, s["target"], order)
    if behind:
        return f"{branch}: not in the group yet: " + ", ".join(m.task_id for m in behind), []
    return None, batch_delivery.commit_problems(Path(s["worktree"]), s["target"], head, view.members)


def author_of(project):
    """Who the harness commits and merges as: the project's `commit_author`, else the machine's `identity`."""
    return project.commit_author or project.identity


def identity_args(project):
    found = re.fullmatch(r"\s*(?P<name>.+?)\s*<(?P<email>[^>]+)>\s*", author_of(project) or "")
    return ["-c", f"user.name={found['name']}", "-c", f"user.email={found['email']}"] if found else []


def merged_in(repo, target, head):
    """The merge commit on the target's first-parent line that brought `head` in, or None. Read from Git only: what a
    crashed pass did is found, not remembered. A head that is merely an ancestor of the target (a card with no commit
    of its own, a fast-forward by someone else) is not a merge of ours and is never taken for one."""
    if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", head, target],
                      capture_output=True).returncode:
        return None
    for line in git(repo, "log", target, "--first-parent", "--merges", "--format=%H %P").splitlines():
        sha, *parents = line.split()
        if head in parents[1:]:
            return sha
    return None


def main_tree_dirty(repo):
    """Ignore only untracked files inside registered worktrees under the worktree folder."""
    root = Path(os.path.realpath(repo))
    folder = root / ".worktrees"
    listing = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain", "-z"],
                             check=True, capture_output=True).stdout
    trees = [Path(os.path.realpath(os.fsdecode(item[9:]))) for item in listing.split(b"\0")
             if item.startswith(b"worktree ")]
    trees = [tree for tree in trees if tree != folder and tree.is_relative_to(folder)]
    status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                            check=True, capture_output=True).stdout
    for entry in status.split(b"\0"):
        if not entry:
            continue
        if not entry.startswith(b"?? "):
            return True
        path = root / os.fsdecode(entry[3:])
        if not any(path.is_relative_to(tree) and (path != tree or entry.endswith(b"/")) for tree in trees):
            return True
    return False


def merge_locked(project, s, head, title, reference):
    """Under the lock: `("merged", sha)`, `("wait", why)`, `("conflict", files)`, `("refused", text)` or `("stale",
    paths)`: a check before the merge was made for a head the target has since gone away from in a delivery path."""
    repo, target = Path(project.repo), s["target"]
    found = merged_in(repo, target, head)
    if found:
        return "merged", found
    batch = s.get("batch")
    if batch and batch["checker"]:        # the group ref is read again inside the lock: only the checked head is merged
        from . import group_delivery
        now = group_delivery.ref_of(repo, batch["branch"])
        if now != head:
            return "moved", now
    if s.get("live_mode") == "before":
        from . import batch_delivery
        moved = batch_delivery.untested_paths(repo, target, head, project.deliveries)
        if moved:
            return "stale", moved
    if main_tree_dirty(repo):
        return "wait", say("ld_dirty")
    branch = git(repo, "branch", "--show-current")
    if branch != target:
        return "wait", say("ld_wrong_branch", branch=branch or say("ld_detached"), target=target)
    before = git(repo, "rev-parse", target)
    env = {**os.environ, **({"TZ": "UTC"} if project.utc else {})}
    merge = subprocess.run(["git", "-C", str(repo), *identity_args(project), "merge", "--no-ff", "-m",
                            f"Merge {reference}: {title}", head], capture_output=True, text=True, env=env)
    if merge.returncode == 0:
        return "merged", git(repo, "rev-parse", target)
    files = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", "--diff-filter=U"], capture_output=True,
                           text=True).stdout.split()
    subprocess.run(["git", "-C", str(repo), "merge", "--abort"], capture_output=True)
    if main_tree_dirty(repo) or git(repo, "rev-parse", target) != before:
        raise kanban_run.KanbanError(f"{project.name}: a refused merge left {repo} not as it was; look at it before "
                                     f"anything else: {(merge.stderr or merge.stdout).strip()[-300:]}")
    return ("conflict", files) if files else ("refused", (merge.stderr or merge.stdout).strip()[-300:])


def choose_qa(taken, machine=None, read=None, now=None, busy=None, role="qa"):
    """The profile that runs the role `qa` of the step (or another role of a project's roles, `role`): an open pool of
    this machine chosen like the reviewer's (assign.pick_qa), a pool that wrote or reviewed nothing of the work first. Pools whose limits cannot be read are
    not chosen; with none open the step cannot be made (`QaError`). A pool at its `concurrency` is not chosen: `busy` lists the profile of every task running on the
    machine (by default read from the machine's runs, `kanban_run.held_profiles`)."""
    from datetime import datetime, timezone
    from . import alarms, qa_step
    from ..accounts import assign, usage
    from ..settings import config
    try:
        machine = machine or config.load()
        read, now = read or usage.read_pool, now or datetime.now(timezone.utc)
        used = {}
        for name, pool in machine.pools.items():
            if pool.profile:
                try:
                    used[name] = read(pool, now)
                except (usage.UsageError, OSError, ValueError) as error:
                    alarms.report(f"limits of {name} not read, it is not chosen for the QA: {error}")
        if busy is None:
            files = []
            for project in machine.projects.values():
                try:
                    files += kanban_run.run_files(kanban_run.state_dir_of(project.repo))
                except (subprocess.CalledProcessError, OSError):    # a project whose repository is gone holds no run
                    continue
            busy = kanban_run.held_profiles(files)
        return assign.pick_qa(machine.pools, used, now, machine.limits, taken=taken, busy=busy, role=role)
    except (assign.AssignError, config.ConfigError) as error:
        raise qa_step.QaError(str(error)) from error


def step_of(project, state_dir, s, tracker, qa, *, scenario=None, workspace=None, retain=False):
    """The step `qa` of this run: the caller's factory, else the board's own (qa_step.BoardQa)."""
    if qa is not None:
        return qa(project, state_dir, s)
    from . import qa_step
    number, branch = s["number"], (s.get("batch") or {}).get("branch")
    runs = [json.loads(path.read_text()) for path in kanban_run.run_files(state_dir)]
    taken = {run.get(key) for run in runs if run["id"] == s["id"] or (branch and (run.get("batch") or {}).get("branch") == branch)
             for key in ("worker", "reviewer")}
    if scenario is None:
        scenario = handoff.build(tracker, project).scenario(number)
    return qa_step.BoardQa(project, state_dir, s, scenario=scenario, workspace=workspace, retain=retain,
                           qa=choose_qa, link=getattr(tracker, "url", lambda n: None)(number), taken=taken - {None})


def merge_question(s, head):
    return dict(title=f"Merge {s['ref']} into {s['target']}?",
                question=f"«{s['title']}»: review and the final check passed at {head[:9]}. Yes merges it into the local "
                         f"{s['target']}; its live check follows the merge.")


def check_result(project, state_dir, s, notify, head, stage, step, branch, merged=None):
    """`(verdict, None)` when the step passed for this head, else `(None, phase)`: what the run is left in. A result for
    another head, a head that moved and a lease that ran out change nothing; a failure goes back to the worker (before
    the merge) or to the owner (after it); a step that cannot answer stops with the owner."""
    from . import batch_delivery, qa_step, group_delivery
    try:
        verdict = batch_delivery.qa_of(project.repo, branch, head, step, stage, merged)
    except batch_delivery.QaFailed as error:
        if error.merged:
            return None, stop(state_dir, s, notify, "live check failed",
                    say("ld_live_failed", evidence=error.evidence))
        return None, kanban_run.verify_failed(project, state_dir, s, f"The live check of the head {head[:9]} failed. "
                                              f"Evidence:\n\n{error.evidence}\n\nFix it, " + kanban_run.RERUN + ".",
                                              notify)
    except batch_delivery.QaLeaseLost as error:
        return None, wait(state_dir, s, notify, say("ld_lease_expired", error=error))
    except batch_delivery.CheckPending as error:
        return None, wait(state_dir, s, notify, say("ld_step_unconfirmed", error=error))
    except group_delivery.Stale:
        return None, s["phase"]            # the head moved or the answer is for another one: the next pass asks again
    except batch_delivery.QaBroken as error:
        return None, stop(state_dir, s, notify, str(error), say("ld_step_broken", error=error))
    if verdict is None:
        return None, wait(state_dir, s, notify, say("ld_check_running", stage=say("ld_before" if stage == "before" else "ld_after"),
                                              head=head[:9]))
    s.pop("waiting", None)
    return verdict, None


def declined(state_dir, s, notify, head):
    s.update(phase="DECLINED")
    kanban_run.write(state_dir, s, step="run_end")
    notify(say("ld_declined", ref=s["ref"], title=s["title"], head=head[:9], branch=s["branch"]))
    return s["phase"]


def live_gate(project, state_dir, s, port, notify, head, gate, qa, tracker):
    """Before the merge of a card with a live step: the runbook's table. Returns the phase to stop with, or None when the
    merge may go on. `before` (a delivery path changed): the step `qa` first. `after`: the owner's Yes first."""
    from . import batch_delivery
    repo = project.repo
    touches = batch_delivery.delivery_of(batch_delivery.changed(repo, git(repo, "merge-base", s["target"], head), head),
                                         project.deliveries)       # a new head or new paths make the mode again
    if s.get("live_mode") != ("before" if touches else "after"):
        s["live_mode"] = "before" if touches else "after"
        kanban_run.write(state_dir, s)
    executor = s.get("executor") or executor_of(s["id"])
    if s["live_mode"] == "before":
        verdict, phase = check_result(project, state_dir, s, notify, head, "before",
                                      step_of(project, state_dir, s, tracker, qa), s["branch"])
        return phase if verdict is None else None
    answer = gate(project.name, "merge", f"{s['id']}@{head[:12]}", link=getattr(tracker, "url", lambda n: None)(s["number"]),
                  **merge_question(s, head))
    if answer == "stop":
        return declined(state_dir, s, notify, head)
    if answer != "go":
        return wait(state_dir, s, notify, say("ld_owner_word", branch=s["branch"], target=s["target"], head=head[:9]))
    return None


def integrate(project, state_dir, s, tracker, notify, head, gate=None, qa=None, pick=None):
    """The merge of the checked head, then its status. Returns the run's phase."""
    port = handoff.build(tracker, project)
    look = port.look(s["number"])
    gate = gate or kanban_run.no_gate
    if not merged_in(project.repo, s["target"], head):      # the check ran long: the card may have moved meanwhile
        stopped = changed_under_the_run(state_dir, s, notify, look) or item_gate.enforce(project, state_dir, s, notify)
        if stopped:
            return stopped
        if grouped(s):
            stopped = group_condition(project, state_dir, s, port, notify, head, pick)
            if stopped:
                return stopped
        if has_live_step(port, s, look) or s.get("live_mode"):
            stopped = live_gate(project, state_dir, s, port, notify, head, gate, qa, tracker)
            if stopped:
                return stopped
    common = git(project.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if (s.get("step") or {}).get("name") != "merging":
        kanban_run.write(state_dir, s, step="merging", expect="merge.done")
    try:
        with exclusive(Path(common) / "integration.lock", LOCK_WAIT):
            outcome, detail = merge_locked(project, s, head, look.title, look.reference)
    except LockBusy:
        return wait(state_dir, s, notify, say("ld_lock_busy"))
    if outcome == "wait":
        return wait(state_dir, s, notify, detail)
    if outcome == "moved":            # the group head is not the one that was checked: the next pass checks the new one
        return wait(state_dir, s, notify, f"{s['batch']['branch']} moved to {detail[:9]} after {head[:9]} was checked: "
                                          "nothing is merged, the new head is checked first")
    s.pop("waiting", None)            # the next wait is a new one, told again (saved by whatever follows)
    if outcome == "conflict":
        return kanban_run.verify_failed(
            project, state_dir, s, f"Merging {head[:9]} into {s['target']} conflicts in {', '.join(detail)}; the merge was "
            f"aborted and {s['target']} is untouched. In {s['worktree']} run `git merge {s['target']}`, give the merge "
            f"commit the line `Task: {look.reference}`, resolve the conflicts so both changes keep their intent, run "
            "the project check again and show the resolution to the reviewer.", notify)
    if outcome == "stale":
        return kanban_run.verify_failed(
            project, state_dir, s, f"{s['target']} changed {', '.join(detail[:5])} after the live check of {head[:9]}: "
            f"that check does not cover the merge. In {s['worktree']} run `git merge {s['target']}`, give the merge commit "
            f"the line `Task: {look.reference}`, run the project check again; the step `qa` runs on the new head.",
            notify)
    if outcome == "refused":
        return stop(state_dir, s, notify, detail, say("ld_git_refused", target=s["target"], detail=detail))
    s.pop("waiting", None)
    s.update(phase=PENDING, merged=detail, merged_head=head)
    if has_live_step(port, s, look) or s.get("live_mode"):
        s["live_mode"] = s.get("live_mode") or "after"
    kanban_run.write(state_dir, s)
    return settle(project, state_dir, s, tracker, notify, qa)


def finish(project, state_dir, s, tracker, port, executor):
    """The merge's write of the card, journaled: `port.finish` is the write and runs every time (it finishes what a
    stopped one left); a card whose status cannot be read now stays pending like any other stopped write."""
    if grouped(s):
        settle_group(project, state_dir, tracker, port, s, executor)
    merged = getattr(port, "merged", None) or config.status_event(project.statuses, "merged")
    if not merged:
        return port.finish(s["number"], executor)
    outcome = status_journal.write_status(project, state_dir, tracker, s, "merged", merged,
                                          setter=lambda _: port.finish(s["number"], executor))
    if outcome == status_journal.DEFERRED:
        raise handoff.HandoffError(f"#{s['number']}: the card's status cannot be read now, so nothing was written")


def after_merge_fields(project, s):
    """The roles of `merge.after_merge` the merge owes, written with the phase `MERGED`: they run on the merge commit."""
    due = kanban_run.after_merge_due(project, s, s["target"], s.get("merged_head"), s["merged"])
    return {"after_merge": due} if due else {}


def settle_live(project, state_dir, s, tracker, notify, qa):
    """The status of a merged card with a live step: `merged` once the step `qa` has passed: before the merge, or on
    the merged head after it. Until then the card stays with its executor."""
    port = handoff.build(tracker, project)
    executor = s.get("executor") or executor_of(s["id"])
    try:
        if s["live_mode"] == "after":
            verdict, phase = check_result(project, state_dir, s, notify, s["merged_head"], "after",
                                          step_of(project, state_dir, s, tracker, qa), s["branch"], s["merged"])
            if verdict is None:
                return phase
        finish(project, state_dir, s, tracker, port, executor)
    except handoff.HandoffError as error:
        if s.get("status_error") != str(error):
            s["status_error"] = str(error)
            kanban_run.write(state_dir, s)
            notify(say("ld_status_not_written", ref=s["ref"], title=s["title"], target=s["target"],
                       merged=s["merged"][:9], error=error))
        return s["phase"]
    s.pop("status_error", None)
    s.pop("waiting", None)
    kanban_run.write(state_dir, s, phase="MERGED", step="run_end", **after_merge_fields(project, s))
    notify(say("ld_merged_live", ref=s["ref"], title=s["title"], target=s["target"], merged=s["merged"][:9],
               head=s["merged_head"][:9]))
    return s["phase"]


def settle(project, state_dir, s, tracker, notify, qa=None):
    """The status of a merged run. A stopped write leaves `STATUS_PENDING` and tells the owner once; the same call
    again finishes it. Never READY, never DONE by a guess."""
    if s.get("live_mode"):
        return settle_live(project, state_dir, s, tracker, notify, qa)
    port = handoff.build(tracker, project)
    try:
        finish(project, state_dir, s, tracker, port, s.get("executor") or executor_of(s["id"]))
    except handoff.HandoffError as error:
        if s.get("status_error") != str(error):
            s["status_error"] = str(error)
            kanban_run.write(state_dir, s)
            notify(say("ld_status_not_written", ref=s["ref"], title=s["title"], target=s["target"],
                       merged=s["merged"][:9], error=error))
        return s["phase"]
    s.pop("status_error", None)
    kanban_run.write(state_dir, s, phase="MERGED", step="run_end", **after_merge_fields(project, s))
    notify(say("ld_merged", ref=s["ref"], title=s["title"], target=s["target"], merged=s["merged"][:9]))
    return s["phase"]


# -- the group head ------------------------------------------------------------------------------------------


def grouped(s):
    """Whether the run is the last card of its group: it works on the group branch itself, its head is the group head
    and its delivery is the group's."""
    batch = s.get("batch")
    return bool(batch and batch["checker"])


def has_live_step(port, s, look):
    """Whether the delivery has a live check to decide on: the card's own, or for the group head any card of the group
    (the epic's `## QA` block included)."""
    if grouped(s):
        view = port.batch(s["number"])
        return bool(view and (view.live or any(member.live for member in view.members)))
    return look.live


def settle_group(project, state_dir, tracker, port, s, executor):
    """The members of the group other than the head's own card finish with the group's one merge: each card's status
    is written in the group's order through the journal of the member's own run (a card with no run is written by the
    port), each read back, and the member's run ends `MERGED`. A failed write stays a stopped status write of the head's
    run: the next pass repeats it from Git and the tracker, writes only what is left and makes no second merge."""
    from . import batch_delivery
    view = port.batch(s["number"])
    if view is None:
        return
    branch = s["batch"]["branch"]
    others = tuple(member for member in view.members if member.number != s["number"])
    runs = member_runs(state_dir, branch, {member.number for member in others})
    slug = getattr(port, "merged", None) or config.status_event(project.statuses, "merged")

    def write(member, status, holder):
        run = runs.get(member.number)

        def setter(_):
            port.settle(member.number, status, holder)
        if run is None or not slug:
            return setter(status)
        if status_journal.write_status(project, state_dir, tracker, run, "merged", slug, setter=setter) \
                == status_journal.DEFERRED:
            raise handoff.HandoffError(f"#{member.number}: the card's status cannot be read now, so nothing was written")
    try:
        batch_delivery.settle_members(port, s["number"], branch, others, batch_delivery.MERGED, executor, s["merged"],
                                      write=write)
    except batch_delivery.StatusPending as error:
        raise handoff.HandoffError(str(error)) from error
    finally:        # a member whose card reads back closed has its run ended, also when a later member stopped the call
        now = port.batch(s["number"])
        holding = {m.number for m in now.members if m.open} if now is not None and now.branch == branch else set()
        for number, run in runs.items():
            if number not in holding:
                kanban_run.write(state_dir, run, phase="MERGED", merged=s["merged"], merged_head=s.get("merged_head"),
                                 step="run_end")


def member_runs(state_dir, branch, numbers):
    """The runs that hold their members in the group `branch` (`IN_BATCH`), by card number."""
    found = {}
    for path in kanban_run.run_files(state_dir):
        try:
            run = kanban_run.load(state_dir, path.stem)
        except (kanban_run.KanbanError, OSError, ValueError):
            continue
        if run.get("phase") == "IN_BATCH" and (run.get("batch") or {}).get("branch") == branch \
                and kanban_run.card_number(run) in numbers:
            found[kanban_run.card_number(run)] = run
    return found


def mark_old_path(state_dir, s):
    """Records that the run is delivered by the old batch path (`deliver_batch` with `batch_delivery.deliver` or a
    member's checkpoint), for `doctor`."""
    if not s.get("old_batch_path"):
        kanban_run.write(state_dir, s, old_batch_path=True)


def checkpointed(port, s):
    """Whether the group keeps checkpoints of retired members: such a group is still delivered by `deliver_batch`
    (the proofs, their review and their cleanup are its)."""
    view = port.batch(s["number"])
    return bool(getattr(port, "checkpoint_dependencies", lambda number: ())(s["number"])
                or (view and any(getattr(port, "checkpoint", lambda number: "")(member.number)
                                 for member in view.members if member.number != s["number"])))


def group_condition(project, state_dir, s, port, notify, head, pick=None):
    """The workflow's `[merge] requires` on the group head, read from the run's own results as for any run: a result
    counts for the head it names, a moved head gets `after_push` and `on_reset` once. Returns the phase to stop with,
    or None when the condition holds. A negative result of a role other than the writer's and the reviewer's (their
    results are routed when their board task is read) follows that role's route with the evidence of the group; the
    same result is routed once."""
    from types import SimpleNamespace
    from . import merge_condition
    flow = SimpleNamespace(**{**vars(merge_condition.effective(project)), "approver": "run"})
    info = {"headRefOid": head, "baseRefName": s["target"], "number": None}
    if kanban_run.run_condition(project, state_dir, s, info, flow, pick=pick):
        return None
    graph, chain = kanban_run.graph_of(project), {role.name for role in kanban_run.run_roles(project)}
    branch = s["batch"]["branch"]
    for pair in dict.fromkeys(pair for group in flow.requires for pair in group):
        role = pair.partition(":")[0]
        found = merge_condition.latest(s.get("results") or [], role, head)
        if role in chain or role not in graph.roles or not found or found["effect"] != "negative":
            continue
        source = f"group:{role}:{head[:12]}:{found.get('attempt') or found['at']}"
        if source in (s.get("routed") or []):
            continue
        view = port.batch(s["number"])
        cards = ", ".join(f"{member.reference} {member.title}" for member in view.members) if view else s["ref"]
        run = {"summary": f"{role} gave {found['verdict']} on the head {head} of the group {branch}",
               "metadata": {"verdict": found["verdict"], "head": head,
                            "findings": [f"{role}: {found['verdict']} on the group head {head} of {branch}, the merge "
                                         f"of the cards {cards}"]}}
        if kanban_run.apply_result(project, state_dir, s, graph.roles[role], run, source, pick, notify):
            return s["phase"]
    return wait(state_dir, s, notify, f"the merge condition does not hold for the head {head[:9]} of the group {branch} "
                                      f"(requires {' or '.join(' and '.join(g) for g in flow.requires)})")


# -- a batch -------------------------------------------------------------------------------------------------


def batch_merged(project, s, head):
    """Whether Git shows this run's work merged: a member's head in its batch branch, the batch head in the target."""
    batch = s["batch"]
    return merged_in(project.repo, batch["branch"] if not batch["checker"] else s["target"], head)


def final_check(project, state_dir, s, box):
    """The check task's final run of the project check on the batch head: once per head, the run's `verified` says so."""
    def run(path):
        head = git(path, "rev-parse", "HEAD")
        if s.get("verified") == head or not project.verify:
            return True
        code, tail = kanban_run.verified_by(state_dir, s, project.verify.replace("{base}", s["base_sha"]), path)
        s.setdefault("verify", []).append({"sha": head, "exit": code, "tail": tail[-800:]})
        if code:
            box["tail"] = tail
            kanban_run.write(state_dir, s)
            return False
        s["verified"] = head
        kanban_run.write(state_dir, s, settle={"role": "worker", "pr_head": head})
        return True
    return run


def member_checkpoint(project, state_dir, s, tracker, port, notify, scenario, qa):
    from . import batch_delivery, checkpoint, group_delivery

    branch = s["batch"]["branch"]
    head = group_delivery.ref_of(project.repo, branch)
    digest = checkpoint.scenario_digest(scenario)
    if not project.allocations:
        return wait(state_dir, s, notify, say("ld_no_allocation"))
    workspace = Path(s["worktree"]).with_name(f"{s['id']}-checkpoint-{head}")
    if not workspace.exists():
        git(project.repo, "worktree", "add", "--detach", str(workspace), head)
    if git(workspace, "rev-parse", "HEAD") != head or not group_delivery.clean(workspace):
        return wait(state_dir, s, notify, say("ld_dirty_tree", head=head[:9]))
    step = step_of(project, state_dir, s, tracker, qa, scenario=scenario, workspace=workspace, retain=True)
    if s.get("checkpoint_scenario_digest") != digest:
        if "qa" in s:
            s.setdefault("qa_history", []).append(s.pop("qa"))
        s["checkpoint_scenario_digest"] = digest
        kanban_run.write(state_dir, s)
    try:
        verdict = batch_delivery.qa_of(project.repo, branch, head, step, checkpoint.STAGE)
    except (batch_delivery.QaFailed, batch_delivery.QaLeaseLost, batch_delivery.QaBroken,
            batch_delivery.CheckPending, group_delivery.Stale) as error:
        return wait(state_dir, s, notify, f"pre-retirement QA: {error}")
    if verdict is None:
        return wait(state_dir, s, notify, say("ld_qa_running", head=head[:9]))
    record = s.get("qa") or {}
    if not (record.get("allocation") and record.get("task") and port.checkpoint(s["number"]) == scenario):
        return wait(state_dir, s, notify, say("ld_qa_no_result"))
    s["checkpoint_proof"] = {"member": s["number"], "branch": branch, "stage": checkpoint.STAGE,
                             "sha": head, "scenarioDigest": digest, "allocationId": record["allocation"],
                             "verdict": verdict.outcome, "evidenceRef": record["task"]}
    return None


def refresh_checkpoint(project, state_dir, s, tracker, notify, qa):
    from . import batch_delivery, checkpoint, group_delivery

    branch = s["batch"]["branch"]
    if group_delivery.branch_worktrees(project.repo, branch):
        return
    port = handoff.build(tracker, project)
    scenario = port.checkpoint(s["number"])
    if not scenario or port.batch(s["number"]) is None:
        return
    head = group_delivery.ref_of(project.repo, branch)
    if batch_delivery.merged_in(project.repo, s["target"], head):
        return
    proof = s.get("checkpoint_proof") or {}
    for path in kanban_run.run_files(state_dir):
        dependent = json.loads(path.read_text())
        if (dependent.get("retirement_base") == proof.get("sha")
                and (dependent.get("batch") or {}).get("branch") == branch and dependent.get("trailer")
                and dependent.get("retirement_reviewed_head")
                and group_delivery.in_batch(project.repo, branch, s["target"], dependent["trailer"])):
            return
    if not checkpoint.valid_proof(proof, s["number"], branch, head, scenario):
        s.pop("checkpoint_proof", None)
        s["phase"] = "RUNNING"
        kanban_run.write(state_dir, s)
        return
    if member_checkpoint(project, state_dir, s, tracker, port, notify, scenario, qa) is not None:
        s.pop("checkpoint_proof", None)
        s["phase"] = "RUNNING"
        kanban_run.write(state_dir, s)


def checkpoint_finalization(project, state_dir, s, port, step):
    from . import qa_step

    def finalize(head):
        if s.get("cleanup_head") != head:
            s["cleanup_head"] = head
            kanban_run.write(state_dir, s)
        view = port.batch(s["number"])
        for member in view.members:
            if member.number == s["number"] or not port.checkpoint(member.number):
                continue
            run = kanban_run.load(state_dir, f"{project.key}-{member.number}")
            client = qa_step.BoardQa(project, state_dir, run, scenario="", qa=choose_qa)
            for record in [*run.get("qa_history", []), run.get("qa", {})]:
                client.finalize(record)
        for record in [*s.get("qa_history", []), s.get("qa", {})]:
            step.finalize(record)

    def check(head, stage):
        verdict = (s.get("qa") or {}).get("verdict")
        if s.get("cleanup_head") == head and verdict and verdict.get("outcome") == "pass":
            return qa_step.Verdict(**verdict)
        return step(head, stage)

    return check, finalize


def merge_into_group(project, state_dir, s, tracker, notify, head, expected=None):
    """The member merge of a delivery group (group_delivery.merge_member) for a run: returns the merge commit, or None
    when the run is not merged and has been dealt with. A group that went ahead of the card (a conflict to resolve) goes
    to the card's worker, as the project check's failure does; a condition that clears by itself (an earlier member not
    in the group, a busy lock) keeps the run `RUNNING`; any other refusal stops the run for the owner. No status of a
    card is written."""
    from . import group_delivery
    grouping, order = group_delivery.settings(project)
    batch = s["batch"]
    try:
        merge = group_delivery.merge_member(
            project.repo, handoff.build(tracker, project), s["number"], Path(s["worktree"]), grouping=grouping,
            order=order, target=s["target"], branch=batch["branch"], expected=expected, identity=author_of(project),
            utc=project.utc, wait=LOCK_WAIT)
    except group_delivery.Stale as error:
        kanban_run.verify_failed(project, state_dir, s, f"{error}. In {s['worktree']} run `git merge {batch['branch']}`, "
                                 f"give the merge commit the line `Task: {s['trailer']}`, resolve conflicts if any, "
                                 "run the project check again.", notify)
        return None
    except (group_delivery.Waiting, group_delivery.NotReady) as error:
        wait(state_dir, s, notify, str(error))
        return None
    except group_delivery.BatchError as error:
        stop(state_dir, s, notify, str(error), say("ld_batch_refuses", error=error))
        return None
    if merge is None:       # grouping went to `none`, or the card left its epic, since the run was made
        stop(state_dir, s, notify, "the card is in no group", say("ld_batch_refuses", error="the card is in no group"))
        return None
    s.pop("waiting", None)
    return merge


def deliver_batch(project, state_dir, s, tracker, notify, head, gate=None, qa=None):
    """One pass of a batch run whose board task is done: a member is merged into its batch branch (no check of its own:
    the final run is the check task's), the check task runs the final check on the batch head, then the runbook's table:
    the step `qa` before the merge, or the owner's Yes (`approvals.gate`) before it and the step after. A refusal
    that clears by itself keeps the run `RUNNING` with `waiting`; a stop after the merge is `STATUS_PENDING` and the next
    pass finishes it from Git without a second merge (a merged batch whose check after the merge runs stays there)."""
    from . import batch_delivery, group_delivery, qa_step
    if s["phase"] != PENDING:
        stopped = item_gate.enforce(project, state_dir, s, notify)
        if stopped:
            return stopped
    port = handoff.build(tracker, project)
    batch, executor = s["batch"], s.get("executor") or executor_of(s["id"])
    gate = gate or kanban_run.no_gate
    given = dict(identity=author_of(project), utc=project.utc)
    box = {}

    def ask(at):
        return gate(project.name, "merge", f"{s['id']}@{at[:12]}", link=getattr(tracker, "url", lambda n: None)(s["number"]),
                    title=f"Merge the batch {batch['branch']} into {s['target']}?",
                    question=f"«{s['title']}»: the final check passed at {at[:9]}. Yes merges the batch into the local "
                             f"{s['target']}; its live check follows the merge.")

    try:
        retirement_base = s.get("retirement_base")
        if getattr(port, "checkpoint_dependencies", lambda number: ())(s["number"]):
            if not (retirement_base and s.get("retirement_reviewed_head") == head
                    and group_delivery.is_ancestor(project.repo, retirement_base, head)):
                raise group_delivery.Refused("retirement head is not reviewed over the proved base")
            if not batch_delivery.merged_in(project.repo, s["target"], head):
                require_checkpoints(port, s["number"], s["id"], head=retirement_base)
        if not batch["checker"]:
            kanban_run.write(state_dir, s, step="merging", expect="merge.done")
            merge = merge_into_group(project, state_dir, s, tracker, notify, head, expected=retirement_base)
            if merge is None:      # routed to the worker, waiting or stopped: the run has been dealt with
                return s["phase"]
            scenario = getattr(port, "checkpoint", lambda number: "")(s["number"])
            if scenario:
                mark_old_path(state_dir, s)
                pending = member_checkpoint(project, state_dir, s, tracker, port, notify, scenario, qa)
                if pending is not None:
                    return pending
            result = None
        else:
            mark_old_path(state_dir, s)
            checkpoint_read = getattr(port, "checkpoint", lambda number: "")
            view = port.batch(s["number"])
            retained = bool(view and any(checkpoint_read(member.number) for member in view.members
                                         if member.number != s["number"]))
            step = step_of(project, state_dir, s, tracker, qa, retain=retained)
            finalize = None
            if retained:
                step, finalize = checkpoint_finalization(project, state_dir, s, port, step)
            result = batch_delivery.deliver(project.repo, port, s["number"], branch=batch["branch"],
                                            target=s["target"], worktree=Path(s["worktree"]), executor=executor,
                                            run_tests=final_check(project, state_dir, s, box),
                                            qa=step, gate=ask, finalize=finalize, deliveries=project.deliveries,
                                            on_merge=lambda at: kanban_run.write(
                                                state_dir, s, step="merging",
                                                expect="merge.done"),
                                            order=group_delivery.settings(project)[1], **given)
            merge = result.merged
    except batch_delivery.StatusPending as error:
        s.update(phase=PENDING, merged=error.merge, merged_head=head)
        kanban_run.write(state_dir, s)
        if s.get("status_error") != str(error):
            s["status_error"] = str(error)
            kanban_run.write(state_dir, s)
            notify(say("ld_merge_failed", ref=s["ref"], title=s["title"], error=error))
        return s["phase"]
    except (group_delivery.Waiting, group_delivery.NotReady) as error:
        return wait(state_dir, s, notify, str(error))
    except batch_delivery.TestsFailed as error:
        return kanban_run.verify_failed(project, state_dir, s, f"The final check failed on the batch head: {error}\n\n"
                                        f"```\n{box.get('tail', '')}\n```", notify)
    except batch_delivery.QaFailed as error:
        if error.merged:
            s.update(phase=PENDING, merged=error.merged, merged_head=head)
            kanban_run.write(state_dir, s)
            return stop(state_dir, s, notify, "live check failed",
                        say("ld_live_failed_batch", evidence=error.evidence))
        return kanban_run.verify_failed(project, state_dir, s, f"The live check of the batch head {head[:9]} failed. "
                                        f"Evidence:\n\n{error.evidence}\n\nFix it in {s['worktree']}, run the project "
                                        "check again.", notify)
    except batch_delivery.QaLeaseLost as error:
        return wait(state_dir, s, notify, say("ld_lease_expired", error=error))
    except qa_step.CleanupBlocked as error:
        if s.get("cleanup_blocked") != str(error):
            s.update(phase=PENDING, cleanup_blocked=str(error))
            kanban_run.write(state_dir, s)
            notify(say("ld_cleanup_unconfirmed", ref=s["ref"], title=s["title"], error=error))
        return s["phase"]
    except batch_delivery.CheckPending as error:
        return wait(state_dir, s, notify, say("ld_delete_unconfirmed", error=error))
    except batch_delivery.Declined:
        return declined(state_dir, s, notify, head)
    except batch_delivery.Conflict as error:
        return kanban_run.verify_failed(project, state_dir, s, f"{error}. In {s['worktree']} run `git merge "
                                        f"{s['target']}`, give the merge commit the line `Task: {s['trailer']}`, resolve "
                                        "it, run the project check again.", notify)
    except batch_delivery.TargetMoved as error:      # the check is void: waiting would repeat the same check for ever
        return kanban_run.verify_failed(project, state_dir, s, f"{error}. In {s['worktree']} run `git merge "
                                        f"{s['target']}`, give the merge commit the line `Task: {s['trailer']}`, resolve "
                                        "conflicts if any, run the project check again.", notify)
    except group_delivery.Stale as error:
        if batch["checker"]:                  # the head moved while the final check ran: the next pass runs it again
            return s["phase"]
        return kanban_run.verify_failed(project, state_dir, s, f"{error}. In {s['worktree']} run `git merge "
                                        f"{batch['branch']}`, give the merge commit the line `Task: {s['trailer']}`, "
                                        "resolve conflicts if any, run the check again.", notify)
    except group_delivery.BatchError as error:
        return stop(state_dir, s, notify, str(error), say("ld_batch_refuses", error=error))
    s.pop("status_error", None)
    if result is not None and result.phase == "PAUSED":
        return wait(state_dir, s, notify, say("ld_owner_word_batch", branch=batch["branch"], target=s["target"], head=head[:9]))
    if result is not None and result.phase == "CHECKING":
        return wait(state_dir, s, notify, say("ld_batch_check", head=head[:9], branch=batch["branch"]))
    s.pop("waiting", None)
    if result is None:
        s.update(phase="IN_BATCH", merged=merge, merged_head=head)
        kanban_run.write(state_dir, s, step="run_end", settle={"role": "worker", "state": "done", "pr_head": head})
        notify(say("ld_in_batch", ref=s["ref"], title=s["title"], branch=batch["branch"], merge=merge[:9]))
        return s["phase"]
    if result.phase == "LIVE_PENDING":      # merged; the check after the merge runs: the batch line stays until it passed
        s.update(phase=PENDING, merged=merge, merged_head=head)
        kanban_run.write(state_dir, s, step="merging", expect="check.finished",
                         settle={"role": "worker", "state": "done", "pr_head": head})
        return wait(state_dir, s, notify, say("ld_batch_merged_waits", target=s["target"], merge=merge[:9], head=head[:9]))
    s.update(phase="MERGED", merged=merge, merged_head=head, live_mode=result.mode)
    kanban_run.write(state_dir, s, step="run_end", settle={"role": "worker", "state": "done", "pr_head": head})
    notify(say("ld_batch_done", ref=s["ref"], title=s["title"], branch=batch["branch"], target=s["target"],
               merge=merge[:9], live=say("ld_batch_live") if result.mode in ("before", "after") else ""))
    return s["phase"]
