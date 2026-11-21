"""The local delivery strategy (`delivery = "local"`): one allowed single card, no live step, delivered into the local
target branch, and the Git remote is never touched.

The harness does the Git and the tracker side of the runbook's «Вливание результата» (docs/runbooks/
agent-coordination.md) itself, in this order:

- start: the card is read, must be open, free and without a live step, and is claimed for the executor
  `harness:<run>` before any worktree, branch or board task exists. Two starts of one card (a tick and a manual
  start) meet at a per-run lock; a claim lost to another executor (a `/task` session) leaves no trace. A failed
  worktree gives the claim back to the pool; a started run keeps it.
- deliver: the board task is done, the worktree is clean, every commit above the target carries `Task: <ID> #<N>`
  and passes the repository's `commit-msg` hook, the project check passed on that head; then, under the runbook's
  `integration.lock`, `git merge --no-ff` into the target in the main tree, which must be clean and on the target.
  A conflict is aborted at once and goes back to the worker as a merge of the target into the task branch (the
  check runs again on the new head); a refused merge (the hook) and a card that changed under the run (a live step,
  another holder) stop with the owner. Nothing is fetched, pushed or opened: no pull request stands in for the base.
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

from . import handoff, kanban_run
from .git_tools import git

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


def take(project, number, run_id, port):
    """Reads the card and claims it for the run's executor; returns the `Look`. Every refusal is a `KanbanError`
    raised before anything exists: no worktree, no branch, no board task."""
    executor = executor_of(run_id)
    try:
        look = port.look(number)
    except handoff.HandoffError as error:
        raise kanban_run.KanbanError(f"{run_id}: the card cannot be read: {error}") from error
    if not look.open:
        raise kanban_run.KanbanError(f"{run_id} is closed in the tracker")
    if look.live:
        raise kanban_run.KanbanError(f"{run_id} has a live step: a live check stays on the manual boundary, the local "
                                     "delivery does not take such a card")
    if look.holder not in (None, executor):
        raise kanban_run.KanbanError(f"{run_id} is held by {look.holder}: not taken")
    if look.holder is None and not look.takeable:
        raise kanban_run.KanbanError(f"{run_id} is not takeable now (status or form): not taken")
    try:
        port.claim(number, executor)
    except handoff.HandoffError as error:
        raise kanban_run.KanbanError(f"{run_id}: not claimed: {error}") from error
    return look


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
            raise kanban_run.KanbanError(f"{run_id} already has a kanban run; see `harness kanban show {run_id}`")
        look = take(project, number, run_id, port)
        made = {}              # filled by `worktree add` itself, once it succeeded: the only proof of ownership
        try:
            return make(trailer=look.reference, executor=executor_of(run_id), made=made)
        except BaseException as failure:
            give_back(project, state_dir, run_id, number, port, made, failure)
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
        subprocess.run(["git", "-C", str(project.repo), "worktree", "remove", "--force", made["path"]],
                       capture_output=True)
        subprocess.run(["git", "-C", str(project.repo), "branch", "-D", made["branch"]], capture_output=True)
    try:
        port.release(number, executor_of(run_id))
    except handoff.HandoffError as error:
        raise kanban_run.KanbanError(f"{run_id}: {failure}; and the claim could not be given back ({error}): release "
                                     "it by hand") from failure


# -- deliver -------------------------------------------------------------------------------------------------


def stop(state_dir, s, notify, why, text):
    """The run leaves the sweep for the owner: nothing was merged or written, nothing is turned into READY or DONE."""
    s.update(phase="WAITING_OWNER", error=why)
    kanban_run.save(state_dir, s)
    notify(f"⛔ {s['ref']} «{s['title']}»: {text} Что сделать: скажи Hermes в чате «разберись с {s['id']}».")
    return s["phase"]


def wait(state_dir, s, notify, why):
    """A condition that clears by itself (a dirty main tree, a busy lock): the run stays `RUNNING`, the next pass
    tries again, the owner hears each reason once."""
    if s.get("waiting") != why:
        s["waiting"] = why
        kanban_run.save(state_dir, s)
        notify(f"⏸ {s['ref']} «{s['title']}»: вливание ждёт: {why}. Пройдёт само, когда это уйдёт.")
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
    """The card is no longer the run's to merge (a live step appeared, it was released or retaken): the phase to stop
    with, else None."""
    executor = s.get("executor") or executor_of(s["id"])
    if look.live:
        return stop(state_dir, s, notify, "live step", "у карточки появился живой шаг; живая проверка остаётся на "
                    "ручной границе, не вливаю.")
    if not look.open or look.holder != executor:
        return stop(state_dir, s, notify, f"held by {look.holder}", f"карточку держит {look.holder or 'никто'}, а не "
                    f"{executor}; не вливаю.")
    return None


def precheck(project, state_dir, s, tracker, notify, head):
    """Before the project check: the card is still the run's and the commits are in order. Returns the phase to stop
    with, or None to go on. A card that cannot be read raises `HandoffError`: nothing changes."""
    port = handoff.build(tracker, project)
    look = port.look(s["number"])
    stopped = changed_under_the_run(state_dir, s, notify, look)
    if stopped:
        return stopped
    problems = message_problems(Path(s["worktree"]), s["target"], head, look.reference)
    if problems:
        return kanban_run.verify_failed(project, state_dir, s, "The commits are not ready to be merged:\n- "
                                        + "\n- ".join(problems) + f"\n\nEvery commit above {s['target']} carries the line "
                                        f"`Task: {look.reference}` and passes the repository's commit-msg hook (no "
                                        "attribution lines, no closing words before #N). Reword the messages (a "
                                        "`git rebase` with `reword`, or `git commit --amend` for the last one), then run "
                                        "the check again.",
                                        notify)
    s["trailer"] = look.reference
    return None


def identity_args(project):
    found = re.fullmatch(r"\s*(?P<name>.+?)\s*<(?P<email>[^>]+)>\s*", project.identity or "")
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


def merge_locked(project, s, head, title, reference):
    """Under the lock: `("merged", sha)`, `("wait", why)`, `("conflict", files)` or `("refused", text)`."""
    repo, target = Path(project.repo), s["target"]
    found = merged_in(repo, target, head)
    if found:
        return "merged", found
    if git(repo, "status", "--porcelain"):
        return "wait", "в основном дереве есть незакоммиченное (оно должно быть чистым)"
    branch = git(repo, "branch", "--show-current")
    if branch != target:
        return "wait", f"основное дерево на {branch or 'отсоединённой голове'}, а не на {target}"
    before = git(repo, "rev-parse", target)
    env = {**os.environ, **({"TZ": "UTC"} if project.utc else {})}
    merge = subprocess.run(["git", "-C", str(repo), *identity_args(project), "merge", "--no-ff", "-m",
                            f"Merge {reference}: {title}", head], capture_output=True, text=True, env=env)
    if merge.returncode == 0:
        return "merged", git(repo, "rev-parse", target)
    files = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", "--diff-filter=U"], capture_output=True,
                           text=True).stdout.split()
    subprocess.run(["git", "-C", str(repo), "merge", "--abort"], capture_output=True)
    if git(repo, "status", "--porcelain") or git(repo, "rev-parse", target) != before:
        raise kanban_run.KanbanError(f"{project.name}: a refused merge left {repo} not as it was; look at it before "
                                     f"anything else: {(merge.stderr or merge.stdout).strip()[-300:]}")
    return ("conflict", files) if files else ("refused", (merge.stderr or merge.stdout).strip()[-300:])


def integrate(project, state_dir, s, tracker, notify, head):
    """The merge of the checked head, then its status. Returns the run's phase."""
    port = handoff.build(tracker, project)
    look = port.look(s["number"])
    if not merged_in(project.repo, s["target"], head):      # the check ran long: the card may have moved meanwhile
        stopped = changed_under_the_run(state_dir, s, notify, look)
        if stopped:
            return stopped
    common = git(project.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    try:
        with exclusive(Path(common) / "integration.lock", LOCK_WAIT):
            outcome, detail = merge_locked(project, s, head, look.title, look.reference)
    except LockBusy:
        return wait(state_dir, s, notify, "integration.lock занят другим вливанием")
    if outcome == "wait":
        return wait(state_dir, s, notify, detail)
    s.pop("waiting", None)            # the next wait is a new one, told again (saved by whatever follows)
    if outcome == "conflict":
        return kanban_run.verify_failed(
            project, state_dir, s, f"Merging {head[:9]} into {s['target']} conflicts in {', '.join(detail)}; the merge was "
            f"aborted and {s['target']} is untouched. In {s['worktree']} run `git merge {s['target']}`, give the merge "
            f"commit the line `Task: {look.reference}`, resolve the conflicts so both changes keep their intent, run "
            "the project check again and show the resolution to the reviewer.", notify)
    if outcome == "refused":
        return stop(state_dir, s, notify, detail, f"git отказал во вливании в {s['target']} (hook или состояние репозитория): "
                    f"{detail}")
    s.pop("waiting", None)
    s.update(phase=PENDING, merged=detail, merged_head=head)
    kanban_run.save(state_dir, s)
    return settle(project, state_dir, s, tracker, notify)


def settle(project, state_dir, s, tracker, notify):
    """The status of a merged run. A stopped write leaves `STATUS_PENDING` and tells the owner once; the same call
    again finishes it. Never READY, never DONE by a guess."""
    port = handoff.build(tracker, project)
    try:
        port.finish(s["number"], s.get("executor") or executor_of(s["id"]))
    except handoff.HandoffError as error:
        if s.get("status_error") != str(error):
            s["status_error"] = str(error)
            kanban_run.save(state_dir, s)
            notify(f"⛔ {s['ref']} «{s['title']}»: влито в {s['target']} ({s['merged'][:9]}), а статус карточки не записан: "
                   f"{error}. Повторю сам; второго вливания не будет.")
        return s["phase"]
    s.pop("status_error", None)
    s["phase"] = "MERGED"
    kanban_run.save(state_dir, s)
    notify(f"✅ {s['ref']} «{s['title']}»: влито в локальный {s['target']} ({s['merged'][:9]}), статус записан. "
           "Remote не тронут; master отправляешь ты.")
    return s["phase"]
