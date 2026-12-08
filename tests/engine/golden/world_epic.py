"""The world of the scenarios of `epic local` and `epic` (the same epic with a code host): an epic with two open members whose journals are delivered into its branch (what `epics.py` reads), a tracker whose
status and close writes can fail, and the epic's own journal `epic-9`. The fakes are those of `world.py` (a local merge, the command check) with an epic added."""
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import subprocess

from singlepane.engine import run
from singlepane.engine.journal import Journal
from singlepane.engine.ports import RemoteMoved, Task
from singlepane.engine.refs import Ref
from tests.engine.golden import world
from tests.engine.golden.world import Recorded, REPOSITORY
from tests.engine.numbered import Numbered
from tests.engine.test_run import Crash

EPIC = world.EPIC
MEMBERS = (11, 12)
BRANCH = f"epic/{EPIC}-the-epic"            # `epic_branch_name` of the title below
TITLE = "the epic"
BASE = {"epic local": world.BASE + '[repository_defaults]\nworkflows = ["task local", "epic local"]\n[repositories.demo]\nbase = "master"\ncheck = "true"\nepic_branch = true\n',
        "epic": world.BASE + '[repository_defaults]\nworkflows = ["task", "epic"]\n[repositories.demo]\nbase = "master"\ncheck = "true"\nchecks_from = "both"\nepic_branch = true\n'}


class Down(Exception):
    """The tracker does not take a write."""


class World(world.World):
    def __init__(self, tmp_path, host=False):
        super().__init__(tmp_path)
        self.line, self.made, self.in_target = ["e0"], False, set()      # the commits of the epic branch, oldest first; whether it exists; what the target has
        self.state = {EPIC: "open", **{n: "open" for n in MEMBERS}}
        self.tstatus, self.fail_status, self.fail_close = {}, set(), set()
        self.branch = BRANCH
        self.host = host                                     # `epic`: a code host with a PR, else `epic local`
        self.pushed, self.moved = None, False                # the head of the epic branch on the code host; somebody else pushed to it meanwhile
        self.late, self.off = None, False                    # the epic branch moves under the merge after this many more reads; the worktree is not at the head

    def deliver(self, number):
        """The member's own journal gets its delivery into the epic branch, and the branch gets the commit."""
        commit = f"e{len(self.line)}"
        self.line.append(commit)
        Journal(REPOSITORY, str(number), self.tmp / "state", first={"workflow": "task" if self.host else "task local"}).append(
            {"step": "merge" if self.host else "merge locally", "result": "ok", "head": f"t{number}", "data": {"target": BRANCH, "merged": commit}, "source": "engine"})


class Tracker(Recorded, Numbered):
    kind = "Tracker"

    def __init__(self, w): self.w = w

    def task(self, number):
        return Task(number, TITLE if number == EPIC else f"task {number}", self.w.state[number], self.w.tstatus.get(number, "queue"), f"https://t/{number}", "")

    def epic_tasks(self, number): return list(MEMBERS) if number == EPIC else []
    def blockers(self, number): return []
    def closing_reference(self, number): return f"Closes #{number}"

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


class Host(world.Host):
    """The code host of `epic`: the PR of the epic branch is at what was pushed; the target `main` is where the PR is merged."""
    kind = "Host"

    def branch_head(self, branch):
        return self.w.pushed if branch == BRANCH else self.w.target_head

    def pr(self, number):
        return self.w.pr(BRANCH)

    def pr_for_branch(self, branch):
        if branch == BRANCH and self.w.late is not None:
            self.w.late -= 1
            if self.w.late < 0:
                self.w.late = None
                self.w.line.append(f"e{len(self.w.line)}")      # somebody delivered another task and the branch was pushed meanwhile
                self.w.pushed = self.w.remote[BRANCH] = self.w.line[-1]
        return super().pr_for_branch(branch)


class Git(world.Git):
    kind = "Git"

    def fetch(self, *_): pass
    def sync_branch(self, folder, branch, fetch): return "current"          # the worktree is at the remote head

    def push(self, folder, expected_remote_head):
        if self.w.moved:
            raise RemoteMoved("the branch moved on the code host")
        self.w.pushed = self.w.remote[BRANCH] = self.w.line[-1]
        return True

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
        if self.w.host and ancestor == self.w.target_head:        # the target of the PR: whether the branch has its head
            return self.w.contained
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
        if found == "merged" and self.w.host and not self.w.contained:
            self.w.contained = True                             # the target's head the code host sees moved: the merge brings it in
            self.w.line.append(f"e{len(self.w.line)}")
        return found

    def apply_merge(self, target, old, new, checkout):
        self.w.in_target |= set(self.w.line)
        return super().apply_merge(target, old, new, checkout)


class Fakes(world.Fakes):
    """One epic world with its tracker, git and agent, and the engine over them."""

    def __init__(self, tmp_path, workflow="epic local"):
        self.world = World(tmp_path, workflow == "epic")
        self.workflow = workflow
        self.tmp, self.repository, self.name, self.Crash = tmp_path, REPOSITORY, f"epic-{EPIC}", Crash
        self.ref = Ref(REPOSITORY, workflow, str(EPIC), "epic-")
        self.agent = world.Agent(self.world, {})
        self.engine = run.Engine(load(tmp_path, "", workflow), REPOSITORY, Tracker(self.world), Host(self.world), Git(self.world), self.agent,
                                 state=tmp_path / "state", choose=lambda role, loaded, now: world.providers.Pick("claude:sonnet"))
        self.engine.command = world.Command(self.world)

    def settings(self, text):
        self.engine.loaded = load(self.tmp, text, self.workflow)


def load(tmp_path, text, workflow="epic local"):
    (tmp_path / "engine.toml").write_text(BASE[workflow] + text)
    return world.settings.load(None, machine_file=tmp_path / "machine.toml")
