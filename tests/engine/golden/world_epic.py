"""The world of the scenarios of `epic local`: an epic with two open members whose journals are delivered into its branch (what `epics.py` reads), a tracker whose
status and close writes can fail, and the epic's own journal `epic-9`. The fakes are those of `world.py` (a local merge, the command check) with an epic added."""
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import subprocess

from singlepane.engine import run
from singlepane.engine.journal import Journal
from singlepane.engine.ports import Task
from singlepane.engine.refs import Ref
from tests.engine.golden import world
from tests.engine.golden.world import Recorded, REPOSITORY
from tests.engine.numbered import Numbered
from tests.engine.test_run import Crash

EPIC = world.EPIC
MEMBERS = (11, 12)
BRANCH = f"epic/{EPIC}-the-epic"            # `epic_branch_name` of the title below
TITLE = "the epic"
BASE = world.BASE + '[repository_defaults]\nworkflows = ["task local", "epic local"]\n[repositories.demo]\nbase = "master"\ncheck = "true"\nepic_branch = true\n'


class Down(Exception):
    """The tracker does not take a write."""


class World(world.World):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.line, self.made, self.in_target = ["e0"], False, set()      # the commits of the epic branch, oldest first; whether it exists; what the target has
        self.state = {EPIC: "open", **{n: "open" for n in MEMBERS}}
        self.tstatus, self.fail_status, self.fail_close = {}, set(), set()
        self.late, self.off = None, False                    # the epic branch moves under the merge after this many more reads; the worktree is not at the head

    def deliver(self, number):
        """The member's own journal gets its delivery into the epic branch, and the branch gets the commit."""
        commit = f"e{len(self.line)}"
        self.line.append(commit)
        Journal(REPOSITORY, str(number), self.tmp / "state", first={"workflow": "task local"}).append(
            {"step": "merge locally", "result": "ok", "head": f"t{number}", "data": {"target": BRANCH, "merged": commit}, "source": "engine"})


class Tracker(Recorded, Numbered):
    kind = "Tracker"

    def __init__(self, w): self.w = w

    def task(self, number):
        return Task(number, TITLE if number == EPIC else f"task {number}", self.w.state[number], self.w.tstatus.get(number, "queue"), f"https://t/{number}", "")

    def epic_tasks(self, number): return list(MEMBERS) if number == EPIC else []
    def blockers(self, number): return []

    def set_status(self, number, event):
        if number in self.w.fail_status:
            raise Down(f"cannot write the status of #{number}")
        self.w.tstatus[number] = event
        return True

    def close(self, number, reason):
        if number in self.w.fail_close:
            raise Down(f"cannot close #{number}")
        self.w.state[number] = "closed"
        return True


class Git(world.Git):
    kind = "Git"

    def branch_head(self, branch, source="remote"):
        if branch != BRANCH:
            return super().branch_head(branch, source)
        if self.w.late is not None:
            self.w.late -= 1
            if self.w.late < 0:
                self.w.late = None
                self.w.line.append(f"e{len(self.w.line)}")      # somebody delivered another task meanwhile
        return self.w.line[-1] if self.w.made else None

    def commit(self, branch): return f"{self.w.line[-1]}-off" if self.w.off and branch == BRANCH else self.w.line[-1] if branch == BRANCH else super().commit(branch)

    def contains(self, ancestor, head, fetch):
        if head in self.w.line:
            return ancestor in self.w.line[:self.w.line.index(head) + 1]
        return ancestor in self.w.in_target if head == "master" else ancestor in self.w.line

    def worktree(self, branch, folder, start, fetch=True):
        path = self.w.tmp / "epic"
        if not path.exists():
            path.mkdir()
            subprocess.run(["git", "init", "-q", str(path)], check=True)
        return str(path)

    def ensure_branch(self, name, start, publish): self.w.made = True
    def remove(self, branch, folder): self.w.cleanups += 1

    def merge_base(self, folder, base=None, *_):
        found = super().merge_base(folder, base)
        if found == "merged" and self.w.ahead:
            self.w.ahead = 0
            self.w.line.append(f"e{len(self.w.line)}")          # the base is merged into the branch: a new head
        return found

    def apply_merge(self, target, old, new, checkout):
        self.w.in_target |= set(self.w.line)
        return super().apply_merge(target, old, new, checkout)


class Fakes(world.Fakes):
    """One epic world with its tracker, git and agent, and the engine over them."""

    def __init__(self, tmp_path):
        self.world = World(tmp_path)
        self.workflow = "epic local"
        self.tmp, self.repository, self.name, self.Crash = tmp_path, REPOSITORY, f"epic-{EPIC}", Crash
        self.ref = Ref(REPOSITORY, "epic local", str(EPIC), "epic-")
        self.agent = world.Agent(self.world, {})
        self.engine = run.Engine(load(tmp_path, ""), REPOSITORY, Tracker(self.world), world.Host(self.world), Git(self.world), self.agent,
                                 state=tmp_path / "state", choose=lambda role, loaded, now: world.providers.Pick("claude:sonnet"))
        self.engine.command = world.Command(self.world)

    def settings(self, text):
        self.engine.loaded = load(self.tmp, text)


def load(tmp_path, text):
    (tmp_path / "engine.toml").write_text(BASE + text)
    return world.settings.load(None, machine_file=tmp_path / "machine.toml")
