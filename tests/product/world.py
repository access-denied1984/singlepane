"""The shared fake world: one `World` holds several tasks, their branches and PRs; `Tracker`, `Host`, `Git` and `Agent` are the fakes over it."""
from dataclasses import dataclass, field

from singlepane.engine.agent import FINISHED, UNKNOWN
from singlepane.engine.ports import Pr, Task
from tests.engine.numbered import Numbered


@dataclass
class World:
    """Tasks 1 and 2 of one epic 9; 2 is blocked by 1. `prs` {branch: Pr}, `prepared` the bases worktrees started from."""
    states: dict = field(default_factory=lambda: {1: "open", 2: "open", 9: "open"})
    blockers: dict = field(default_factory=lambda: {1: [], 2: [1], 9: []})
    members: dict = field(default_factory=lambda: {9: [1, 2]})
    remote: dict = field(default_factory=dict)
    prs: dict = field(default_factory=dict)
    prepared: list = field(default_factory=list)
    merged_bases: list = field(default_factory=list)
    retargets: list = field(default_factory=list)
    created: list = field(default_factory=list)
    ahead: dict = field(default_factory=dict)
    queued: list | None = None      # the plain queue; None: the epic 9 alone
    unreadable: str = ""            # the blockers cannot be read: why


class Tracker(Numbered):
    def __init__(self, w): self.w = w

    def task(self, number):
        return Task(number, f"task {number}", self.w.states.get(number, "open"), "queue", f"https://t/{number}", "body")

    def queue_candidates(self):
        if self.w.queued is not None:
            return [self.task(n) for n in self.w.queued if self.w.states[n] == "open"]
        return [self.task(9)] if self.w.states[9] == "open" else []

    def blockers(self, number):
        if self.w.unreadable:
            raise RuntimeError(self.w.unreadable)
        return [b for b in self.w.blockers[number] if self.w.states[b] == "open"]

    def blocking(self, number): return []
    def epic_tasks(self, number): return self.w.members.get(number, [])
    def mentions(self, me, since): return []
    statuses = {"queue": "queue"}

    def set_status(self, number, event): return True
    def add_blocker(self, number, blocker):
        self.w.blockers.setdefault(number, []).append(blocker)
        self.w.states.setdefault(number, "open")
        return True

    def closing_reference(self, number): return f"Closes #{number}"

    def close(self, number, reason):
        self.w.states[number] = "closed"
        return True

    def split(self, number, tasks):
        self.w.created += [(number, t["title"]) for t in tasks]
        return [100 + i for i, _ in enumerate(tasks)]


class Host:
    def __init__(self, w): self.w = w

    def pr_for_branch(self, branch): return self.w.prs.get(branch)
    def pr(self, number): return next(found for found in self.w.prs.values() if found.number == number)
    def branch_head(self, branch): return self.w.remote.get(branch)
    def default_branch(self): return "main"
    def me(self): return "me"
    def checks(self, head): return "passed"
    def me(self): return "me"
    def threads(self, pr): return []
    def open_prs(self): return []

    def open_pr(self, branch, base, title, body):
        self.w.prs[branch] = Pr(len(self.w.prs) + 10, "open", self.w.remote[branch], base, branch, "https://pr")
        return self.w.prs[branch]

    def retarget(self, pr, base):
        for branch, found in self.w.prs.items():
            if found.number == pr:
                self.w.retargets.append((pr, base))
                self.w.prs[branch] = Pr(pr, found.state, found.head, base, branch, found.url)
        return True

    def merge(self, pr, head):
        for branch, found in self.w.prs.items():
            if found.number == pr:
                self.w.prs[branch] = Pr(pr, "merged", found.head, found.base, branch, found.url)
        return True


class Git:
    def __init__(self, w, tmp): self.w, self.tmp = w, tmp

    def branch(self, task): return f"feat/sp-{task.number}/x"
    def folder(self, task): return str(self.tmp / f"sp-{task.number}")
    def conflict(self, branch): return False
    def cleanup(self, task): pass
    def outgoing(self, folder, expected_remote_head): return []
    def base_ahead(self, branch, base=None, *_): return self.w.ahead.get((branch, base), 0)
    def commit(self, branch): return f"local-{branch}"
    def status_outside(self, folder, keep): return []

    def prepare(self, task, base=None, *_):
        self.w.prepared.append((task.number, base))
        (self.tmp / f"sp-{task.number}").mkdir(exist_ok=True)
        import subprocess
        subprocess.run(["git", "init", "-q", self.folder(task)], check=True)
        return self.folder(task)

    def merge_base(self, folder, base=None, *_):
        self.w.merged_bases.append((folder.rsplit("/", 1)[1], base))
        self.w.ahead = {key: 0 for key in self.w.ahead}
        return "merged"

    def push(self, folder, expected_remote_head):
        number = int(folder.rsplit("sp-", 1)[1])
        self.w.remote[f"feat/sp-{number}/x"] = f"head-{number}"
        return True


class Agent:
    def __init__(self, w, verdicts=None):
        self.w, self.done, self.verdicts = w, {}, verdicts or {}
        self.starts = []        # (role, task number, handle), one per start

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        number = int(folder.rsplit("sp-", 1)[1])
        self.starts.append((role, number, handle))
        verdict, data = self.verdicts.get((role, number), ("done" if role == "worker" else "go", {}))
        self.done[handle] = {"verdict": verdict, "data": data, "session": "s"}
        self.prompt = prompt

    def poll(self, handle): return FINISHED if handle in self.done else UNKNOWN
    def result(self, handle): return self.done[handle]
