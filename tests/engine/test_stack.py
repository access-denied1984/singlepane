"""Stacked tasks, epics and splitting a task (singlepane/engine: ports.stacking, decide, run, daemon, the GitHub adapter).

Outside is fakes: one world holds several tasks, their branches and PRs; the journals are real ones in a temporary folder.
"""
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.engine.numbered import Numbered, read_queue
from singlepane.engine import daemon, decide, queue_tree, run, settings, works_on
from singlepane.engine.agent import FINISHED, UNKNOWN
from singlepane.engine.decide import Workflow
from singlepane.engine.decisions import Ask, End, Step, Wait
from singlepane.engine.journal import Journal
from singlepane.engine.refs import Ref
from singlepane.engine.ports import Facts, Pr, Task
from tests.engine.golden import oracle

REPOSITORY = "demo"
REF1 = Ref(REPOSITORY, "task", "1", "")


def no_skills_machine():
    """A machine file whose engine.toml turns the skill set off: these tests do not depend on what this machine has installed."""
    folder = Path(tempfile.mkdtemp(prefix="engine-test-"))
    (folder / "engine.toml").write_text('[skills]\nadapter = "none"\n')
    return folder / "machine.toml"


LOADED = settings.load(None, machine_file=no_skills_machine())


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

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        number = int(folder.rsplit("sp-", 1)[1])
        verdict, data = self.verdicts.get((role, number), ("done" if role == "worker" else "go", {}))
        self.done[handle] = {"verdict": verdict, "data": data, "session": "s"}
        self.prompt = prompt

    def poll(self, handle): return FINISHED if handle in self.done else UNKNOWN
    def result(self, handle): return self.done[handle]


def build(tmp_path, verdicts=None, loaded=LOADED):
    from singlepane.engine import providers
    world = World()
    engine = run.Engine(loaded, REPOSITORY, Tracker(world), Host(world), Git(world, tmp_path), Agent(world, verdicts),
                        state=tmp_path / "state", choose=lambda role, loaded, now: providers.Pick("claude:sonnet"))
    return world, engine


def go(engine, number, until):
    """Step task `number` until the step named `until` has run (or the engine waits/asks); the steps seen."""
    seen = []
    for _ in range(40):
        outcome = run.step(engine, Ref(engine.repository, 'task', str(number), ''))
        seen.append(run.render(outcome))
        if outcome.decision in (Wait("owner yes on merge"),) or (isinstance(outcome.decision, (Wait, Ask, End))):
            break
        if until and seen[-1].startswith(f"step {until}: ") and "started" not in seen[-1]:
            break
    return seen


def say_yes(tmp_path, number, head):
    Journal(REPOSITORY, number, tmp_path / "state").append(
        {"step": "owner yes on merge", "result": "yes", "head": head, "source": "owner"})


# ---- stacking

def test_the_second_task_of_an_epic_branches_from_the_first_ones_pr_and_is_retargeted_after_its_merge(tmp_path):
    world, engine = build(tmp_path)
    first = go(engine, 1, None)
    assert first[-1] == "wait owner yes on merge" and world.prs["feat/sp-1/x"].base == "main"
    second = go(engine, 2, None)
    assert world.prepared[-1][0] == 2 and ("2", "feat/sp-1/x") in [(n.split("-")[1], b) for n, b in world.merged_bases if n == "sp-2"]
    assert {base for number, base in world.prepared if number == 2} == {"feat/sp-1/x"}      # branched from the first's branch
    assert world.prs["feat/sp-2/x"].base == "feat/sp-1/x" and second[-1] == "wait owner yes on merge"
    say_yes(tmp_path, 1, "head-1")
    assert go(engine, 1, "merge")[-1].startswith("step merge: ok")
    world.ahead[("feat/sp-2/x", "main")] = 3                  # the merge put commits on main that the branch lacks
    assert run.render(run.step(engine, Ref(engine.repository, 'task', str(2), ''))) == "step retarget: ok"
    assert world.retargets == [(world.prs["feat/sp-2/x"].number, "main")] and world.prs["feat/sp-2/x"].base == "main"
    assert run.render(run.step(engine, Ref(engine.repository, 'task', str(2), ''))) == "step merge base: ok"       # main is merged in: a new head, reviewed again
    assert world.merged_bases[-1] == ("sp-2", "main")


def test_a_task_waits_while_its_blocker_has_no_open_pr(tmp_path):
    world, engine = build(tmp_path)
    outcome = run.step(engine, Ref(engine.repository, 'task', str(2), ''))
    assert outcome.decision == Wait("blocked by #1") and Journal(REPOSITORY, 2, tmp_path / "state").read() == []


def test_plain_queued_tasks_follow_their_blockers_a_waits_then_b_stacks_on_a_pr_or_starts_from_the_base(tmp_path):
    world, engine = build(tmp_path)
    world.members, world.queued = {}, [2, 1]
    assert queue_tree.ordered(read_queue(engine.tracker).tree)[0] == [1, 2]          # the blocker first, whatever the queue's order
    assert run.step(engine, Ref(engine.repository, 'task', str(2), '')).decision == Wait("blocked by #1") and world.prepared == []
    assert run.render(run.step(engine, Ref(engine.repository, 'task', str(2), ''))) == "wait blocked by #1"
    go(engine, 1, None)                                              # A's PR opens
    assert run.step(engine, Ref(engine.repository, 'task', str(2), '')).decision == Step("take task")
    go(engine, 2, "branch")
    assert {base for number, base in world.prepared if number == 2} == {"feat/sp-1/x"}


def test_a_blocker_that_closes_before_the_task_starts_lets_it_start_from_the_base(tmp_path):
    world, engine = build(tmp_path)
    assert run.step(engine, Ref(engine.repository, 'task', str(2), '')).decision == Wait("blocked by #1")
    world.states[1] = "closed"
    go(engine, 2, "branch")
    assert {base for number, base in world.prepared if number == 2} == {"main"}


def test_blockers_that_cannot_be_read_hold_the_task_with_the_reason(tmp_path):
    world, engine = build(tmp_path)
    world.unreadable = "a blocker of #2 is in another repository"
    decision = run.step(engine, Ref(engine.repository, 'task', str(2), '')).decision
    assert decision == Wait("blockers unreadable: a blocker of #2 is in another repository")
    assert world.prepared == []


def test_a_task_is_not_held_when_wait_for_blockers_is_off(tmp_path):
    (tmp_path / "engine.toml").write_text("[skills]\nadapter = \"none\"\n[repository_defaults]\nwait_for_blockers = false\n")
    world, engine = build(tmp_path, loaded=settings.load(None, machine_file=tmp_path / "machine.toml"))
    assert run.step(engine, Ref(engine.repository, 'task', str(2), '')).decision == Step("take task")


def test_the_shipped_setting_waits():
    assert LOADED.repository_value(REPOSITORY, "wait_for_blockers") is True


def test_a_task_is_not_stacked_when_the_setting_is_off(tmp_path):
    (tmp_path / "engine.toml").write_text("[skills]\nadapter = \"none\"\n[repository_defaults]\nstack_on_blockers = false\n")
    world, engine = build(tmp_path, loaded=settings.load(None, machine_file=tmp_path / "machine.toml"))
    go(engine, 1, None)
    assert run.step(engine, Ref(engine.repository, 'task', str(2), '')).decision == Step("take task")        # no stacking, so no waiting for the blocker's PR either
    assert world.prs["feat/sp-1/x"].base == "main"


def test_the_shipped_setting_stacks():
    assert LOADED.repository_value(REPOSITORY, "stack_on_blockers") is True


# ---- decide

def facts(**kw):
    base = dict(task=Task(1, "t", "open", None), head="h1", base="main", pr=None, checks="none", closed=False)
    return Facts(**{**base, **kw})


WORKFLOW = Workflow.from_settings(oracle.settings(), "task", run.STEPS)


def e(step, result, head=None, source="role", **extra):
    return {"step": step, "result": result, "head": head, "source": source, **extra}


EARLY = [e("take task", "ok"), e("branch", "ok"), e("merge base", "ok"), e("worker", "done", "h1"), e("push", "ok", "h1")]
CHECKED = EARLY + [e("reviewer", "go", "h1"), e("checks", "passed", "h1"), e("open PR", "ok", "h1")]
SPLIT = e("worker", "split", "h1", data={"tasks": ["a", "b"]})


@pytest.mark.parametrize("found, journal, expected", [
    (facts(blocked=(1,), wanted="main"), [], Wait("blocked by #1")),
    (facts(blocked=(1,), wanted="main"), EARLY[:1], Step("branch")),                        # begun: not stopped any more
    (facts(pr=7, base="feat/x", wanted="main"), CHECKED, Step("retarget")),
    (facts(pr=7, base="feat/x", wanted="feat/x"), CHECKED, Wait("owner yes on merge")),
    (facts(pr=7, base="feat/x", wanted="main"), CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1")],
     Step("task status: done")),                                                          # merged: no retarget any more
    (facts(pr=7, base="main", wanted="main"), CHECKED, Wait("owner yes on merge")),
    (facts(), EARLY[:3] + [SPLIT], Ask("worker: split", {"yes": "split task", "no": "worker"})),
    (facts(), EARLY[:3] + [SPLIT, {**e("worker", "split", "h1", "owner"), "answer": "yes"}], Step("split task")),
    (facts(), EARLY[:3] + [SPLIT, {**e("worker", "split", "h1", "owner"), "answer": "no"}], Step("worker")),
    (facts(), EARLY[:3] + [SPLIT, {**e("worker", "split", "h1", "owner"), "answer": "yes"}, e("split task", "ok", "h1", "engine")],
     End("split into sub-tasks")),
])
def test_decide_stacking_and_splitting(found, journal, expected):
    assert decide.decide(WORKFLOW, found, journal) == expected


# ---- split

def test_a_split_is_asked_and_on_yes_made_in_the_tracker_and_the_task_ends(tmp_path):
    from singlepane.engine import inbox
    parts = [{"title": "part one", "body": "b1"}, "part two"]
    world, engine = build(tmp_path, {("worker", 1): ("split", {"tasks": parts})})
    seen = go(engine, 1, None)
    assert seen[-1] == "ask worker: split (options: yes, no)" and world.created == []
    item = inbox.find(engine, REF1)
    assert item.step == "worker: split" and item.options == ["yes", "no", "retry", "stop"] and "part one" in item.output
    outcome = inbox.answer(engine, REF1, "yes")
    assert outcome.decision == Step("split task") and world.created == [(1, "part one"), (1, "part two")]
    entry = [x for x in Journal(REPOSITORY, 1, tmp_path / "state").read() if x.get("step") == "split task"][0]
    assert entry["result"] == "ok" and entry["data"] == {"tasks": [100, 101]}
    assert run.step(engine, Ref(engine.repository, 'task', str(1), '')).decision == End("split into sub-tasks")


def test_a_split_without_tasks_is_refused_and_creates_nothing(tmp_path):
    world, engine = build(tmp_path, {("worker", 1): ("split", {})})
    go(engine, 1, None)
    from singlepane.engine import inbox
    outcome = inbox.answer(engine, REF1, "yes")
    assert outcome.result is None and "no tasks" in outcome.note and world.created == []


def test_the_worker_is_told_the_shape_of_a_split(tmp_path):
    world, engine = build(tmp_path)
    go(engine, 1, "worker")
    assert '"tasks"' in engine.agent.prompt and "sub-tasks" in engine.agent.prompt


# ---- the daemon: an epic is its tasks in dependency order

def test_dependency_order_puts_a_blocker_first_whatever_the_numbers():
    class T:
        def blockers(self, number): return {3: [7], 7: [], 5: [3]}[number]
    assert works_on.dependency_order(T(), [3, 5, 7]) == [7, 3, 5]
    assert works_on.dependency_order(T(), [5, 3]) == [3, 5]       # an outside blocker is not this epic's order


def test_a_cycle_is_left_out():
    class T:
        def blockers(self, number): return {1: [2], 2: [1], 3: []}[number]
    assert works_on.dependency_order(T(), [1, 2, 3]) == [3]


def test_an_epic_in_the_queue_is_its_open_tasks_and_not_itself(tmp_path):
    world, engine = build(tmp_path)
    assert queue_tree.ordered(read_queue(engine.tracker).tree) == ([1, 2], {'9': [1, 2]})
    world.states[1] = "closed"
    assert queue_tree.ordered(read_queue(engine.tracker).tree) == ([2], {'9': [2]})


def test_the_daemon_knows_the_tasks_of_an_epic_and_the_owners_order_names_the_epic(tmp_path):
    world, engine = build(tmp_path)
    (tmp_path / "machine.toml").write_text("")
    (tmp_path / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.{REPOSITORY}]\nengine = "new"\ntracker = "github:a/b"\n'
                                          f'[queue]\norder = ["{REPOSITORY}#9"]\n')
    found = daemon.Daemon(tmp_path / "machine.toml", state=tmp_path / "state", connect=lambda loaded, name: engine,
                          log=lambda text: None)
    found.poll()
    assert sorted(found.known) == [f"{REPOSITORY}#1", f"{REPOSITORY}#2"]
    assert found.owner_order() == [f"{REPOSITORY}#1", f"{REPOSITORY}#2"]
    assert [r.reference for r in daemon.task_rows(found.loaded, {REPOSITORY: engine}, found.state, found.facts())] == [f"{REPOSITORY}#1", f"{REPOSITORY}#2"]
