"""The fakes a scenario plays against: the world classes of `tests/engine/test_run.py`, extended where a scenario needs more (blockers, a second PR,
the epic's branch, a base that moves) and wrapped so that the calls of a scenario are known (`RECORDINGS.md` has a line per method called)."""
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from singlepane.engine import providers, run, settings
from singlepane.engine.ports import MergePlan, Pr, Task
from tests.engine import test_run as existing
from tests.engine.test_run import Crash, NUMBER, REPOSITORY, TASK

__all__ = ["Crash", "NUMBER", "REPOSITORY", "TASK", "Fakes", "build", "calls_of", "load"]

BLOCKER = 3                                 # the task that blocks the task under test
EPIC = 9                                    # the epic of the task under test, when a scenario makes one
EPIC_BRANCH = "epic/9"
DEFAULT = {"worker": ("done", {}), "reviewer": ("go", {})}
BASE = '[skills]\nadapter = "none"\n'
LOCAL_BASE = BASE + '[repository_defaults]\nworkflows = ["task local"]\n[repositories.demo]\nbase = "master"\ncheck = "true"\n'     # no code host: the checks are the command; a scenario's settings are more keys of the repository


def fake_world(fake):
    """The world a recording fake belongs to: `w` of the fakes of `test_run.py`, `f` of the flow of `test_pr_comments.py`."""
    try:
        return object.__getattribute__(fake, "w")
    except AttributeError:
        return object.__getattribute__(fake, "f")


class Recorded:
    """A fake whose public methods note that they were called: `world.called` holds `Class.method`."""
    kind = ""

    def __getattribute__(self, name):
        found = super().__getattribute__(name)
        if name.startswith("_") or not callable(found) or name in ("w", "f", "kind"):
            return found
        called, kind = fake_world(self).called, super().__getattribute__("kind")

        def note(*args, **kwargs):
            called.add(f"{kind}.{name}")
            return found(*args, **kwargs)
        return note


class World(existing.World):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.called, self.script = set(), {}
        self.pr_base, self.ahead = "main", 0
        self.blockers, self.blocker_pr = [], None           # open blockers; the state of the blocker's PR ("open" | "merged" | None)
        self.epic_members, self.epic_reads = (), None
        self.busy, self.behind, self.target_old = False, 0, "m0"        # a local merge: the main checkout is busy; the target moves under the plan this many times; its head

    def pr(self, branch):
        found = super().pr(branch)
        return found and replace(found, base=self.pr_base)

    def verdicts(self, role, *verdicts):
        """Queue the verdicts of the next runs of `role`: a name, or a `(name, data)` pair."""
        self.script.setdefault(role, []).extend(v if isinstance(v, tuple) else (v, {"findings": ["it is wrong"]} if v == "no_go" else {}) for v in verdicts)


class Tracker(Recorded, existing.Tracker):
    kind = "Tracker"
    statuses = {"queue": "queue"}       # event -> the tracker's status name, as the real trackers carry it

    def task(self, number):
        if number >= 100:                                   # a part of a split: queued, as `split task` wrote it
            return Task(number, f"part {number}", "open", "queue", f"https://t/{number}", "")
        if number == NUMBER:
            return super().task(number)
        return Task(number, f"task {number}", "open" if number in self.w.blockers else "closed", "queue", f"https://t/{number}", "")

    def blockers(self, number): return list(self.w.blockers)
    def split(self, number, tasks): return [100 + i for i, _ in enumerate(tasks)]
    def blocking(self, number): return []

    def set_status(self, number, event):
        return True if number >= 100 else super().set_status(number, event)

    # an epic that holds the task under test, in the queue
    def queue_candidates(self): return [Task(EPIC, "the epic", "open", "queue", "https://t/9", "")] if self.w.epic_members else []
    def epic_tasks(self, number): return list(self.w.epic_members) if number == EPIC else []

    def epic_of(self, number):
        if self.w.epic_reads is not None:                   # a task taken out of its epic after `epic_reads` more reads of it
            if self.w.epic_reads <= 0:
                return None
            self.w.epic_reads -= 1
        return EPIC if number in self.w.epic_members else None


class Host(Recorded, existing.Host):
    kind = "Host"

    def pr_for_branch(self, branch):
        if branch == Git.blocker_branch and self.w.blocker_pr:
            return Pr(30, self.w.blocker_pr, "bh", "main", branch, "https://pr/30")
        return super().pr_for_branch(branch)

    def open_pr(self, branch, base, title, body):
        self.w.pr_base = base
        return super().open_pr(branch, base, title, body)

    def retarget(self, pr, base):
        self.w.pr_base = base
        return True


class Git(Recorded, existing.Git):
    kind = "Git"
    blocker_branch = f"feat/sp-{BLOCKER}/blocker"

    def branch(self, task): return self.blocker_branch if task.number == BLOCKER else super().branch(task)
    def base_ahead(self, branch, base=None, *_): return self.w.ahead

    def merge_base(self, folder, base=None, *_):
        found = super().merge_base(folder, base)
        if found == "merged" and self.w.ahead:
            self.w.ahead, self.w.local = 0, f"{self.w.local}+"
        return found

    def branch_head(self, branch, source="remote"):
        if source == "local":
            return self.w.local if branch == self.w.branch else self.w.target_old
        return self.w.remote.get(branch)

    # a local merge
    def main_checkout(self): return str(self.w.tmp / "main")
    def checkout_busy(self, target, checkout): return self.w.busy
    def checkout_state(self, target, checkout): return True
    def worktree(self, branch, folder, start, fetch=True): return str(self.w.tmp / "epic")

    def prepare_merge(self, target, head, message, up_to_date, checkout):
        if self.w.busy:
            return MergePlan(self.w.target_old, None, "busy")
        if self.w.behind:
            self.w.behind -= 1
            self.w.ahead = 1                                # the target moved on: the base is ahead of the branch now
            return MergePlan(self.w.target_old, None, "behind")
        return MergePlan(self.w.target_old, f"m{self.w.merges + 1}", "ready")

    def apply_merge(self, target, old, new, checkout):
        self.w.merges, self.w.target_old = self.w.merges + 1, new
        return "applied"

    def recover_merge(self, target, old, new, checkout): return "applied"

    # the epic's branch
    @contextmanager
    def integration_lock(self, wait): yield
    def ensure_branch(self, name, start, publish): self.w.remote.setdefault(name, "e0")
    def worktree_of(self, branch): return None


class Agent(Recorded, existing.Agent):
    kind = "Agent"

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        if role == "worker":
            (self.w.tmp / "sp-7" / "left.txt").unlink(missing_ok=True)      # the worker commits what an earlier run left in the worktree
        queued = self.w.script.get(role)
        self.script = {role: [queued.pop(0) if queued else DEFAULT[role]]}
        return super().start(role, model, folder, prompt, effort, handle)


class Command(Recorded):
    """The command check: a run ends at once and exits 0 when the world's checks pass, else 1."""
    kind = "Command"

    def __init__(self, world):
        self.w = world

    def start(self, handle, folder, command): pass
    def poll(self, handle): return "finished"
    def result(self, handle): return {"exit": 0 if self.w.checks_result == "passed" else 1, "head": "", "tail": ""}


class Fakes:
    """One world with its tracker, code host, git and agent, and the engine over them (`workflow` `task local`: no code host, the checks are a command)."""

    def __init__(self, tmp_path, workflow="task"):
        self.world = World(tmp_path)
        self.workflow = workflow
        self.tmp, self.ref, self.repository, self.name, self.Crash = tmp_path, replace(TASK, workflow=workflow), REPOSITORY, str(NUMBER), Crash
        self.agent = Agent(self.world, {})
        self.engine = run.Engine(load(tmp_path, "", workflow), REPOSITORY, Tracker(self.world), Host(self.world), Git(self.world),
                                 self.agent, state=tmp_path / "state", choose=lambda role, loaded, now: providers.Pick("claude:sonnet"))
        if workflow == "task local":
            self.engine.command = Command(self.world)

    def settings(self, text):
        self.engine.loaded = load(self.tmp, text, self.workflow)


def load(tmp_path, text, workflow="task"):
    """The settings with the machine file's `engine.toml` holding `text` (skills off: a scenario does not depend on what the machine has installed)."""
    (tmp_path / "engine.toml").write_text((LOCAL_BASE if workflow == "task local" else BASE) + text)
    return settings.load(None, machine_file=tmp_path / "machine.toml")


def build(tmp_path, workflow="task"):
    """The fakes of a scenario of `workflow`: the world of `task` and `task local` here, the worlds of the other workflows in `world_pr.py`."""
    if workflow in ("epic local", "epic"):
        from tests.engine.golden import world_epic
        return world_epic.Fakes(tmp_path, workflow)
    if workflow in ("task", "task local"):
        return Fakes(tmp_path, workflow)
    from tests.engine.golden import world_pr
    return world_pr.build(tmp_path, workflow)


def calls_of(scenario):
    """The `Class.method` names the scenario's fakes were called through."""
    from tests.engine.golden import scenarios
    return scenarios.run_moves(scenario).world.called
