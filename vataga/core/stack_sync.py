"""Keeping our PR stacks up to date (the owner's job switch `stack_sync`): a PR of ours whose base branch moved on gets
its base merged in when it matters (needs: a conflict, an update GitHub requires, or new commits of the PR below), lowest PRs first, so the PR above
sees the new head in the same pass. An ordinary merge commit, the project check, a fast-forward push; no
rebase, no force. A conflict or a failed check goes to a worker once (`kanban_run.sync_pr`); a conflict only in
generated files is finished by the project's `regenerate_on_conflict` commands first (regenerate.py). A PR on the
release is left alone unless GitHub needs it updated (behind a base that requires it, or in conflict).

`git` is the work on the repository (RealGit; a fake in the tests); the state file remembers which PRs a worker
has and the head each had then, so a conflict is handed over once per head.
"""
import fcntl
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path

from . import kanban_run, merge_condition, regenerate
from .language import say
from ..adapters.github.git_tools import git as run_git


def bottom_up(prs):
    """PRs whose base is not another one's head first, then the ones on top of them, level by level."""
    heads = {p["headRefName"] for p in prs}
    placed, out = set(), []
    remaining = list(prs)
    while remaining:
        level = [p for p in remaining if p["baseRefName"] not in heads or p["baseRefName"] in placed]
        if not level:                      # a cycle of bases cannot happen on GitHub; keep the rest as listed
            level = remaining
        level.sort(key=lambda p: p["number"])
        out += level
        placed |= {p["headRefName"] for p in level}
        remaining = [p for p in remaining if p not in level]
    return out


def needs(pr, behind, stacked=False):
    """Whether to merge the base in now: GitHub needs it (a conflict, or behind a base that requires being up to
    date), or the base is a PR of ours that moved on, approved or not: the approved code is not what would be
    merged otherwise, and the project check fails at delivery. A release that moved on does not touch every PR of
    ours: that would push to all of them for nothing."""
    if not behind or pr.get("isDraft"):
        return False
    if pr.get("mergeStateStatus") in ("BEHIND", "DIRTY"):
        return True
    return stacked


@contextmanager
def one_pass(state_path):
    """Yields whether this process holds the pass: passes share one scratch tree, so a pass that starts while
    another runs does nothing (the next tick repeats it). The lock is released when the process ends."""
    state_path = Path(state_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with open(state_path.with_name(state_path.name + ".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def run(prs, git, notify, state_path, busy=frozenset()):
    """One pass over our open PRs; returns `{number: "synced" | "task"}` for what it did, `{}` while another pass runs."""
    with one_pass(state_path) as held:
        return run_pass(prs, git, notify, state_path, busy) if held else {}


def run_pass(prs, git, notify, state_path, busy):
    state_path = Path(state_path)
    handed = json.loads(state_path.read_text()) if state_path.exists() else {}
    ours = {p["headRefName"] for p in prs}
    done = {}
    for pr in bottom_up(prs):
        key = str(pr["number"])
        if pr["headRefName"] in busy:
            continue
        behind = git.is_behind(pr)
        if not behind:
            handed.pop(key, None)          # a worker's merge landed (or the base came back): free again
            continue
        if key in handed and handed[key] != pr.get("headRefOid"):
            del handed[key]                # the head moved since the hand-over: a new conflict is a new task
        if not needs(pr, behind, stacked=pr["baseRefName"] in ours) or key in handed:
            continue
        result, detail = git.merge_and_check(pr)
        if result == "ok":
            git.push(pr)
            done[pr["number"]] = "synced"
            notify(say("stack_sync", number=pr["number"], title=pr["title"], base=pr["baseRefName"]))
            continue
        git.start_task(pr, result, detail)
        handed[key] = pr.get("headRefOid")       # the head the worker was handed
        done[pr["number"]] = "task"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(handed))
    return done


class RealGit:
    """The merges in one scratch worktree of the project (`.worktrees/stack-sync`, its node_modules kept between
    passes); `start_task(pr, why, detail)` is the caller's (a worker on the board)."""

    def __init__(self, project, start_task):
        self.project, self.repo = project, Path(project.repo)
        self.tree = kanban_run.worktree_path(self.repo, "stack-sync")
        self.start_task = start_task
        self.checked = {}              # PR number -> the commit that passed the check
        self.merges = {}               # PR number -> the record of the base merge that made it (merge_condition.py)

    def is_behind(self, pr):
        run_git(self.repo, "fetch", "-q", "origin", pr["baseRefName"], pr["headRefName"])
        return subprocess.run(["git", "-C", str(self.repo), "merge-base", "--is-ancestor", f"origin/{pr['baseRefName']}",
                               f"origin/{pr['headRefName']}"], capture_output=True).returncode != 0

    def merge_and_check(self, pr):
        if not self.tree.exists():
            run_git(self.repo, "worktree", "add", "-q", "--detach", str(self.tree), f"origin/{pr['headRefName']}")
        run_git(self.tree, "checkout", "-q", "--force", "--detach", f"origin/{pr['headRefName']}")
        run_git(self.tree, "clean", "-qfd", "-e", "node_modules")
        base_head = run_git(self.tree, "rev-parse", f"origin/{pr['baseRefName']}")
        merged = subprocess.run(["git", "-C", str(self.tree), "merge", "-q", "--no-edit", f"origin/{pr['baseRefName']}"],
                                capture_output=True, text=True)
        resolved = False
        if merged.returncode:
            resolved, files = regenerate.resolve(self.tree, getattr(self.project, "regenerate_on_conflict", ()))
            if not resolved:
                subprocess.run(["git", "-C", str(self.tree), "merge", "--abort"], capture_output=True)
                return "conflict", ", ".join(files) or merged.stderr.strip()[-300:]
        for command in (self.project.prepare,
                        (self.project.verify or "").replace("{base}", f"origin/{pr['baseRefName']}")):
            if command:
                code, tail = kanban_run.shell(command, self.tree)
                if code:
                    return "check", tail[-1500:]
        self.checked[pr["number"]] = run_git(self.tree, "rev-parse", "HEAD")
        record = merge_condition.merge_record(self.tree, pr["baseRefName"], base_head, bool(merged.returncode),
                                              bool(resolved), kanban_run.stamp())
        if record:
            self.merges[pr["number"]] = record
        return "ok", ""

    def push(self, pr):
        """Pushes the commit that passed the check, never `HEAD`: the tree is shared and may have moved on."""
        pushed = self.checked.pop(pr["number"])
        run_git(self.tree, "push", "-q", "origin", f"{pushed}:refs/heads/{pr['headRefName']}")
        record = self.merges.pop(pr["number"], None)
        if record and record["commit"] == pushed:        # the approval of the first parent may carry to this head
            kanban_run.store_base_merge(kanban_run.state_dir_of(self.repo), pr["headRefName"], record, self.project)
