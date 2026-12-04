"""What the engine needs from the outside: a tracker (tasks), a code host (branches' PRs, checks, merge), and the facts
it reads from them before every decision.

Nothing is kept between decisions: `read_facts` asks again each time. Every action that changes the outside first
looks whether it is already done (a status already set, a PR already open, a PR already merged at that head).
"""
from dataclasses import dataclass
from typing import Protocol

CHECKS = ("passed", "failed", "pending", "none")


class StaleHead(Exception):
    """A merge was asked for a head that is no longer the PR's head; nothing was merged."""


class RemoteMoved(Exception):
    """A push was asked over a remote head that is not the expected one; nothing was pushed."""


@dataclass(frozen=True)
class Task:
    number: int
    title: str
    state: str                  # open | closed
    status: str | None          # the tracker status of an open task (e.g. ready), None when it has none
    url: str = ""
    body: str = ""              # the task's text


@dataclass(frozen=True)
class Pr:
    number: int
    state: str                  # open | closed | merged
    head: str                   # the head commit
    base: str                   # the base branch
    branch: str
    url: str = ""


@dataclass(frozen=True)
class Facts:
    task: Task
    head: str | None            # the head commit of the task's PR, else of its branch; None without a branch
    base: str                   # the PR's base branch, else the repository's
    pr: int | None              # the PR's number
    checks: str                 # one of CHECKS, for `head`
    task_closed: bool
    base_ahead: int = 0         # commits the base has that the branch has not (0 without git or branch)
    conflict: bool = False      # the branch's worktree holds an unfinished base merge with conflicts


class Tracker(Protocol):
    def task(self, number: int) -> Task: ...
    def queue_candidates(self) -> list[Task]: ...
    def set_status(self, number: int, event: str) -> bool: ...       # to the status the settings map `event` to; False when already there
    def blockers(self, number: int) -> list[int]: ...                # the numbers of the tasks that still block this one
    def close(self, number: int, reason: str) -> bool: ...           # close the task with `reason` (the setting close_reason); False when already closed
    def closing_reference(self, number: int) -> str: ...             # the words for a PR body that make the tracker close the task on merge ("" when it has none)


class CodeHost(Protocol):
    def pr_for_branch(self, branch: str) -> Pr | None: ...
    def open_pr(self, branch: str, base: str, title: str, body: str) -> Pr: ...   # the open PR of the branch; created only when there is none
    def merge(self, pr: int, head: str) -> bool: ...   # only if the PR's head is `head` (else StaleHead); False when merged at it already
    def checks(self, head: str) -> str: ...
    def branch_head(self, branch: str) -> str | None: ...
    def default_branch(self) -> str: ...


class Git(Protocol):
    def branch(self, task: Task) -> str: ...                          # the name of the task's branch
    def folder(self, task: Task) -> str: ...                          # the folder of the task's worktree
    def prepare(self, task: Task) -> str: ...                         # the folder of the task's worktree on its branch; created only when missing
    def base_ahead(self, branch: str) -> int: ...                     # how many commits the base has that `branch` has not
    def merge_base(self, folder: str) -> str: ...                     # merged | conflict (the conflict is left in the folder for an agent)
    def push(self, folder: str, expected_remote_head: str | None) -> bool: ...   # never forces; RemoteMoved when the remote head differs
    def cleanup(self, task: Task) -> None: ...                        # removes the worktree and the local branch
    def conflict(self, branch: str) -> bool: ...
    def outgoing(self, folder: str, expected_remote_head: str | None) -> list[str]: ...   # the texts a push would publish (branch, commit messages)


def read_facts(tracker, host, number, branch, base=None, git=None):
    """The facts of task `number` and of the PR of `branch` (None: the task has no branch yet), read now."""
    task = tracker.task(number)
    pr = host.pr_for_branch(branch) if branch else None
    head = pr.head if pr else (host.branch_head(branch) if branch else None)
    return Facts(task=task, head=head, base=pr.base if pr else (base or host.default_branch()),
                 pr=pr.number if pr else None, checks=host.checks(head) if head else "none",
                 task_closed=task.state == "closed",
                 base_ahead=git.base_ahead(branch) if git and branch else 0,
                 conflict=git.conflict(branch) if git and branch else False)
