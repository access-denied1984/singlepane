"""A card the tracker confirmed deleted (`card.deleted`): what its runs leave (the run, the board tasks, the worktree and
the branch) and what happens to them, as the project's settings say.

`reconcile.orphans = remove` checks the whole set below for each run of the card; when every check holds the run is
cleaned up in stages, `cleanup {archive_board, run_end, remove_worktree, delete_branch}`, each recorded in the run
(`cleanup.done`), so a repeat of the event or a reconcile pass goes on from the first stage that is missing. Any failed
check deletes nothing and routes the run to `orphans.on_unsafe` (core/orphan_route.py); so does `reconcile.orphans =
ask`. The checks are invariants, never settings: nothing is deleted that is not present elsewhere.

    clean worktree              no uncommitted or untracked file
    no unpushed commits         the branch is not ahead of its upstream
    branch head reachable       from the project's target or from a remote ref (refs the cleanup keeps)
    board task not active       every board task of the run is done, archived, blocked or in triage
    no dependent run            no run that is not over was started from this one
"""
import fnmatch
import json
import subprocess
from pathlib import Path

from . import kanban_run, orphan_route, run_end, run_steps

REMOVED = "REMOVED"
READ_ERRORS = (subprocess.SubprocessError, OSError, ValueError, KeyError, kanban_run.KanbanError)


def runs_of(state_dir, number):
    """The runs of the card that are not removed yet."""
    found = []
    for path in kanban_run.run_files(state_dir):
        s = json.loads(path.read_text())
        if s.get("card") == number and s.get("phase") != REMOVED:
            found.append(kanban_run.load(state_dir, s.get("id") or path.stem))
    return found


def worktree_of(s):
    path = Path(s["worktree"]) if s.get("worktree") else None
    return path if path is not None and path.exists() else None


def branch_head(project, s):
    """The commit of the run's local branch, None when the branch is gone."""
    try:
        return kanban_run.git(project.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{s['branch']}")
    except subprocess.CalledProcessError:
        return None


def check_clean_worktree(project, state_dir, s):
    tree = worktree_of(s)
    if tree is not None and kanban_run.git(tree, "status", "--porcelain"):
        return ["the worktree is dirty (uncommitted or untracked files)"]
    return []


def check_unpushed(project, state_dir, s):
    head = branch_head(project, s)
    if head is None:
        return []
    try:
        ahead = int(kanban_run.git(project.repo, "rev-list", "--count", f"{s['branch']}@{{upstream}}..{s['branch']}"))
    except subprocess.CalledProcessError:       # no upstream: the reachability check decides
        return []
    return [f"{ahead} unpushed commit(s) on {s['branch']}"] if ahead else []


def kept_refs(project, s, head):
    """The refs that hold `head` and stay after the cleanup: remote-tracking refs and the local branches of the
    project's target (a pattern allowed); the run's own branch is what is deleted."""
    listed = kanban_run.git(project.repo, "for-each-ref", "--contains", head, "--format=%(refname)",
                            "refs/remotes", "refs/heads").splitlines()
    kept = []
    for ref in listed:
        if ref.startswith("refs/remotes/"):
            if not ref.endswith("/HEAD"):
                kept.append(ref)
        elif ref != f"refs/heads/{s['branch']}" and fnmatch.fnmatchcase(ref[len("refs/heads/"):], project.target):
            kept.append(ref)
    return kept


def check_reachable(project, state_dir, s):
    head = branch_head(project, s)
    if head is None or kept_refs(project, s, head):
        return []
    return [f"{s['branch']} is unpushed: its head {head[:9]} is not reachable from {project.target} or from a remote ref"]


def check_board_tasks(project, state_dir, s):
    tasks = [*(s.get("tasks") or [])]
    waiting = (s.get("route_wait") or {}).get("task")
    reasons = []
    for task in dict.fromkeys([*tasks, *([waiting] if waiting else [])]):
        try:
            status = kanban_run.board_task(task)["task"]["status"]
        except READ_ERRORS as error:
            reasons.append(f"the board task {task} cannot be read ({error})")
            continue
        if status not in kanban_run.ENDED:
            reasons.append(f"the board task {task} is {status}")
    return reasons


def check_dependent_runs(project, state_dir, s):
    reasons = []
    for path in kanban_run.run_files(state_dir):
        other = json.loads(path.read_text())
        if other.get("parent_run") == s["id"] and other.get("phase") not in run_steps.OVER:
            reasons.append(f"the run {other.get('id') or path.stem} depends on this run")
    return reasons


CHECKS = (check_clean_worktree, check_unpushed, check_reachable, check_board_tasks, check_dependent_runs)


def unsafe(project, state_dir, s):
    """What forbids removing the run: one reason per failed check (empty: nothing does). A check that cannot be made is
    a failed check."""
    reasons = []
    for check in CHECKS:
        try:
            reasons.extend(check(project, state_dir, s))
        except READ_ERRORS as error:
            reasons.append(f"{check.__name__.removeprefix('check_').replace('_', ' ')} could not be checked ({error})")
    return reasons


# ─── the stages of the cleanup; each returns False when the cleanup has to wait for the next pass ────────────────

def archive_board(project, state_dir, s, pick):
    for task in dict.fromkeys(s.get("tasks") or []):
        if kanban_run.board_task(task)["task"]["status"] != "archived":
            kanban_run.kanban("archive", task)
    return True


def end_run(project, state_dir, s, pick):
    record = run_end.step(project, state_dir, s, pick)
    return record.get("state") == "done" and not record.get("failed")


def remove_worktree(project, state_dir, s, pick):
    if worktree_of(s) is not None:
        kanban_run.discard_worktree(project.repo, s["worktree"])
    return True


def delete_branch(project, state_dir, s, pick):
    if branch_head(project, s) is not None:
        kanban_run.git(project.repo, "branch", "-D", s["branch"])
    return True


STAGES = {"archive_board": archive_board, "run_end": end_run, "remove_worktree": remove_worktree,
          "delete_branch": delete_branch}


def cleanup(project, state_dir, s, pick=None):
    """Goes on from the first stage the run has no record of; a stage that is not done (the end of the run is tried
    again by the next pass) leaves the rest for it. The run is `REMOVED` when all four are done."""
    s = kanban_run.load(state_dir, s["id"], project)
    done = list((s.get("cleanup") or {}).get("done") or [])
    for name, stage in STAGES.items():
        if name in done:
            continue
        if not stage(project, state_dir, s, pick):
            return
        done.append(name)
        s = kanban_run.load(state_dir, s["id"], project)         # a stage writes the run too (the record of its end)
        kanban_run.write(state_dir, s, cleanup={"done": done})
    kanban_run.write(state_dir, s, phase=REMOVED, step="run_end")


def settle(project, state_dir, s, pick=None):
    """One run of a deleted card: checked, then cleaned up or routed."""
    if project.workflow.reconcile.orphans != "remove":
        orphan_route.route(project, state_dir, s, ["reconcile.orphans is ask: the card is deleted, the run is kept"], pick)
        return
    reasons = unsafe(project, state_dir, s)
    if reasons:
        orphan_route.route(project, state_dir, s, reasons, pick)
        return
    cleanup(project, state_dir, s, pick)


def card_deleted(project, state_dir, number, pick=None):
    """The runs of the deleted card `number`, one after the other. A run already routed is not routed again; one whose
    cleanup is on the way goes on."""
    for s in runs_of(state_dir, number):
        if (s.get("orphan") or {}).get("state") == "routed" and not s.get("cleanup"):
            continue
        settle(project, state_dir, s, pick)


def continuing(s):
    """A cleanup that began and is not finished: the reconcile pass goes on with it."""
    return bool(s.get("cleanup")) and s.get("phase") != REMOVED
