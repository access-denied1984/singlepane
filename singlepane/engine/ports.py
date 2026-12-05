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


class IncompleteRead(Exception):
    """A paged read could not be finished: what was read is not the whole, so no decision is made on it."""


class RemoteMoved(Exception):
    """A push was asked over a remote head that is not the expected one; nothing was pushed."""


class PushRefused(Exception):
    """The remote refuses the push whatever the head (a protected branch); nothing was pushed."""


class LockTimeout(Exception):
    """The integration lock stayed held for the whole wait; nothing was done."""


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
    title: str = ""
    author: str = ""
    draft: bool = False
    head_repo: str = ""         # owner/name of the repository the head branch lives in ("" when it is gone)
    updated: str = ""           # the code host's last-change mark of the PR
    requested: tuple = ()       # logins of the requested reviewers (teams are not counted)
    merge_commit: str = ""      # the commit a merged PR left on its base ("" while it is not merged or the host does not say)
    commits: int = 0            # how many commits the PR has (0: not read)


@dataclass(frozen=True)
class Comment:
    id: str
    author: str
    body: str
    updated: str
    bot: bool


@dataclass(frozen=True)
class Thread:
    id: str                     # "conversation" is the PR's general comments
    path: str | None
    line: int | None
    resolved: bool
    comments: tuple             # Comment values, oldest first


@dataclass(frozen=True)
class Mention:
    id: str                     # "<where>-<comment id>"
    where: str                  # issue | review
    number: int                 # the issue or PR the comment is on
    author: str
    body: str
    url: str
    updated: str


@dataclass(frozen=True)
class Facts:
    task: Task | None           # None for a reference that is no task (a PR, a mention)
    head: str | None            # the head commit of the task's PR, else of its branch; None without a branch
    base: str                   # the PR's base branch, else the repository's
    pr: int | None              # the PR's number
    checks: str                 # one of CHECKS, for `head`
    closed: bool                # the task is closed
    base_ahead: int = 0         # commits the base has that the branch has not (0 without git or branch)
    conflict: bool = False      # the branch's worktree holds an unfinished base merge with conflicts
    wanted: str = ""            # the base the task should be on now: its blocker's branch while that has an open PR, else the repository's ("": not read)
    blocked: tuple = ()         # what holds the task back: the open blockers with no open PR (numbers), or why they cannot be read (text)
    threads: tuple = ()         # Thread values of the PR's unresolved threads, all of them
    needs_work: tuple = ()      # sorted (thread id, comment id, updated) of the comments needing work
    reviewed: bool = False      # a review of this head is there already: mine by hand, or the owner's no for it
    commit: str | None = None   # the local HEAD of the reference's worktree (None without one)
    title: str = ""              # what the reference is called (the task's title)
    url: str = ""                # where to see it
    mention: "Mention | None" = None    # the comment a mention reference is about (None once it is deleted)
    target: str = ""            # the repository's target for this task: the branch its step `branch` journalled ("": not resolved yet, or not read)
    checkout_busy: bool = False     # the checkout a local merge updates is not on the target or has changes (read only for a workflow with a step that waits on it)

    @property
    def checks_pending(self) -> bool:
        return self.checks == "pending"

    @property
    def unreviewed(self) -> bool:
        return not self.reviewed


@dataclass(frozen=True)
class MergePlan:
    """What `Git.prepare_merge` found under the integration lock."""
    old: str                    # the target head read under the lock
    new: str | None             # the built merge commit (None unless `outcome` is "ready")
    outcome: str                # ready | already | behind | conflict | busy


class NotifyError(Exception):
    """A notification was not sent; the message says why. Nothing is marked sent."""


@dataclass(frozen=True)
class Tap:
    qid: str
    option: str
    user: int


class Notify(Protocol):
    def send(self, item: dict, open_url: str) -> list[dict]: ...      # item: ItemJson; [{chat, message}] per owner; NotifyError when it fails
    def taps(self, timeout: int) -> list[Tap]: ...                    # the owner's button taps; [] for an adapter without taps
    def close(self, qid: str, sent: list[dict], text: str) -> None: ...   # remove the buttons of the messages `sent`, show `text`


class Tracker(Protocol):
    def task(self, number: int) -> Task: ...
    def queue_candidates(self) -> list[Task]: ...
    def set_status(self, number: int, event: str) -> bool: ...       # to the status the settings map `event` to; False when already there
    def blockers(self, number: int) -> list[int]: ...                # the numbers of the tasks that still block this one
    def close(self, number: int, reason: str) -> bool: ...           # close the task with `reason` (the setting close_reason); False when already closed
    def closing_reference(self, number: int) -> str: ...             # the words for a PR body that make the tracker close the task on merge ("" when it has none)
    def epic_tasks(self, number: int) -> list[int]: ...              # the numbers of the tasks an epic groups, open or closed; [] for a task that is not an epic
    def epic_of(self, number: int) -> int | None: ...                # the epic the task is a sub-task of; None for a task in none; TrackerError on a failed read
    def split(self, number: int, tasks: list[dict]) -> list[int]: ...   # create `tasks` ({title, body}) as sub-tasks of `number`; one already there (same title) is not made again; their numbers
    def mentions(self, me: str, since: str) -> list[Mention]: ...     # the comments changed since `since` that name `@me`, not mine, not bots'
    def mention(self, id: str) -> Mention | None: ...                 # None when deleted; TrackerError on a failed read


class CodeHost(Protocol):
    def pr_for_branch(self, branch: str) -> Pr | None: ...
    def open_pr(self, branch: str, base: str, title: str, body: str) -> Pr: ...   # the open PR of the branch; created only when there is none
    def edit_pr(self, pr: int, body: str) -> bool: ...                # set the PR's body; False when it has this text already
    def merge(self, pr: int, head: str) -> bool: ...   # only if the PR's head is `head` (else StaleHead); False when merged at it already
    def retarget(self, pr: int, base: str) -> bool: ...                # move the PR onto `base`; False when it is there already
    def checks(self, head: str) -> str: ...
    def branch_head(self, branch: str) -> str | None: ...
    def default_branch(self) -> str: ...
    def me(self) -> str: ...                                          # the login the engine acts as
    def pr(self, number: int) -> Pr: ...
    def open_prs(self) -> list[Pr]: ...
    def threads(self, pr: int) -> list[Thread]: ...                   # IncompleteRead on any page failure
    def reviews_by(self, pr: int, me: str) -> list[dict]: ...         # [{id, commit, body, state}] of my reviews, all pages
    def post_review(self, pr: int, head: str, draft: dict, marker: str) -> str: ...   # the review id; my review holding `marker` is returned without posting; ValueError for an invalid draft before any call
    def reply(self, pr: int, thread_id: str, body: str, marker: str) -> str: ...   # the new comment's id; my comment holding `marker` already in the thread is returned without posting
    def resolve(self, pr: int, thread_id: str) -> bool: ...           # False when the thread is resolved already (nothing is called)
    def first_parents(self, sha: str, count: int) -> list[str]: ...  # `sha`, then its first parents, `count` commits back at most (the host's history: no fetch needed)


class Git(Protocol):
    def branch(self, task: Task) -> str: ...                          # the name of the task's branch
    def folder(self, task: Task) -> str: ...                          # the folder of the task's worktree
    def prepare(self, task: Task, base: str | None = None, base_from: str = "remote", fetch: bool = True) -> str: ...   # the folder of the task's worktree on its branch (started from `base`; `base_from` remote | local; `git fetch` only when `fetch`); created only when missing
    def branches(self, pattern: str, where: str, fetch: bool) -> list[tuple[str, int]]: ...   # (name, commit unix time) of the branches matching `pattern` on the remote or the local ones
    def branch_head(self, branch: str, where: str) -> str | None: ...   # the commit of a local or remote-tracking branch, no worktree involved
    def commit(self, branch: str) -> str | None: ...                  # the local HEAD of the branch's worktree; None without a worktree
    def base_ahead(self, branch: str, base: str | None = None, base_from: str = "remote", fetch: bool = True) -> int: ...   # how many commits the base has that `branch` has not
    def merge_base(self, folder: str, base: str | None = None, base_from: str = "remote", fetch: bool = True) -> str: ...   # merged | conflict (the conflict is left in the folder for an agent)
    def push(self, folder: str, expected_remote_head: str | None) -> bool: ...   # never forces; RemoteMoved when the remote head differs
    def cleanup(self, task: Task) -> None: ...                        # removes the worktree and the local branch
    def conflict(self, branch: str) -> bool: ...
    def outgoing(self, folder: str, expected_remote_head: str | None) -> list[str]: ...   # the texts a push would publish (branch, commit messages)
    def main_checkout(self) -> str: ...                               # the repository's own checkout: where a local merge into the target is shown
    def integration_lock(self, wait: float): ...                      # a context manager: the lock of every write to a target (LockTimeout after `wait` seconds)
    def checkout_busy(self, target: str, checkout: str) -> bool: ...  # `checkout` is not on `target` or has changes
    def prepare_merge(self, target: str, head: str, message: str, up_to_date: bool, checkout: str) -> MergePlan: ...   # under the lock; writes no ref
    def apply_merge(self, target: str, old: str, new: str, checkout: str) -> str: ...      # applied | moved | checkout not updated
    def recover_merge(self, target: str, old: str, new: str, checkout: str) -> str: ...    # applied | not applied | checkout not updated
    def checkout_state(self, target: str, checkout: str) -> bool | None: ...   # None: `checkout` is not on `target`; else whether its files are the target's head
    def contains(self, ancestor: str, head: str, fetch: bool) -> bool: ...       # `head` has the commit `ancestor` in its history (`git fetch` first only when `fetch`)
    def fetch(self, *refs: str) -> None: ...                          # `git fetch <remote> <refs>`
    def build_merge(self, base: str, head: str, message: str) -> str | None: ...   # a merge commit of exactly `base` and `head`, written to no ref; None on conflict
    def push_merge(self, target: str, expected: str, new: str) -> bool: ...   # `new` over the remote `target` that holds exactly `expected`; RemoteMoved, PushRefused
    def push_branch(self, name: str, source: str, expected: str | None) -> bool: ...   # the commit `source` as the remote branch `name`, over exactly `expected`; False when it is there; RemoteMoved, PushRefused
    def merge_outgoing(self, target: str, new: str) -> list[str]: ...         # the texts `push_merge` would publish (branch, messages of the commits the remote lacks)


def stacking(tracker, host, git, number, default, stack=True, wait=True):
    """`(the base task `number` should be on, what it waits for)`: the branch of the first open blocker whose PR is open
    (the task is stacked on it; `stack`), else `default`; the wait (`wait`) is the open blockers with no open PR, as numbers,
    and a reason (text) when the blockers or their PRs cannot be read: the task does not start on a guess."""
    if not stack and not wait:
        return default, ()
    try:
        blockers = sorted(tracker.blockers(number))
        offered = {}
        for blocker in blockers:
            pr = host.pr_for_branch(git.branch(tracker.task(blocker)))
            if pr is not None and pr.state == "open":
                offered[blocker] = pr.branch
    except Exception as error:      # an unreadable blocker (another repository, a failed read) is not "no blocker"
        return default, ((f"blockers unreadable: {error}",) if wait else ())
    waiting = tuple(b for b in blockers if b not in offered) if wait else ()
    return (offered[min(offered)] if offered and stack else default), waiting


def read_facts(tracker, host, number, branch, base=None, git=None, stack=False, host_checks=True, wait=None,
               target=None, base_from="remote", fetch=True):
    """The facts of task `number` and of the PR of `branch` (None: the task has no branch yet), read now. `stack`: a task
    whose blocker has an open PR is based on that PR's branch (the setting `stack_on_blockers`); `wait` (default: as `stack`)
    holds a task back while a blocker has no open PR (the setting `wait_for_blockers`). `target`: the task's target branch as its
    journal holds it ("" when not resolved yet); None reads the repository's `base`, else the code host's default branch as before.
    `base_from` and `fetch` go to every git call that reads the base."""
    task = tracker.task(number)
    if base_from == "local":
        return local_facts(tracker, task, branch, base, git, target)
    pr = host.pr_for_branch(branch) if branch else None
    head = pr.head if pr else (host.branch_head(branch) if branch else None)
    default = target if target is not None else (base or host.default_branch())
    wanted, blocked = stacking(tracker, host, git, number, default, stack, stack if wait is None else wait) \
        if (stack or wait) and git is not None else (default, ())
    own = pr.base if pr else wanted
    return Facts(task=task, head=head, base=own,
                 pr=pr.number if pr else None, checks=host.checks(head) if head and host_checks else "none",
                 closed=task.state == "closed",
                 base_ahead=git.base_ahead(branch, own, base_from, fetch) if git and branch and own else 0,
                 conflict=git.conflict(branch) if git and branch else False, wanted=wanted, blocked=blocked,
                 commit=git.commit(branch) if git and branch else None, target=default or "")


def local_facts(tracker, task, branch, base, git, target):
    """The facts of a task of a workflow with `base_from = "local"`: no code host is asked. The head is the local branch's (None before it exists),
    there is no PR and the checks come from the command; the target is the journalled one, else the repository's `base` ("" when none is known)."""
    default = target if target is not None else (base or "")
    head = git.branch_head(branch, "local") if branch else None
    return Facts(task=task, head=head, base=default, pr=None, checks="none", closed=task.state == "closed",
                 base_ahead=git.base_ahead(branch, default, "local", False) if branch and default else 0,
                 conflict=git.conflict(branch) if branch else False, wanted=default, blocked=(),
                 commit=git.commit(branch) if branch else None, target=default)
