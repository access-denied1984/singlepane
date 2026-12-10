"""The tasks of an epic are delivered into the epic's branch (vataga/engine/epics.py, run.py, works_on.py, ports.py).

Real git (a bare `origin` and a clone); the tracker and the code host are fakes that keep one world: an epic #10 with the tasks #11, #12 (blocked
by #11) and #13. The journals are real ones in a temporary folder. The workflows are the shipped schemes, or chains cut from them here (`schemes.cut`).
"""
from vataga import shipped as shipped_dir
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.engine.numbered import Numbered
from vataga.engine import epics, guard, run, settings, works_on
from vataga.engine.scheme_flow import SchemeFlow
from vataga.engine.decisions import Step, Wait
from vataga.engine.journal import Journal
from vataga.engine.ports import Comment, Facts, Pr, Task, Thread
from tests.engine import schemes
from vataga.engine.refs import Ref
from tests.engine import test_run as base
from tests.engine.test_git_adapter import commit, run as sh, world  # noqa: F401  (fixture)

EPIC_BRANCH = "epic/10-epic-ten"
REMOTE = '[skills]\nadapter = "none"\n[repositories.demo]\nbase = "master"\nepic_branch = true\n{more}\n'
LOCAL = ('[skills]\nadapter = "none"\n[repository_defaults]\nworkflows = ["task local", "pr comments", "pr review", "mention"]\n'
         '[repositories.demo]\nbase = "master"\nepic_branch = true\n{more}\n')


@dataclass
class Outside:
    """One world: the tasks and their epic, the PRs of the code host, and what was written to the tracker."""
    states: dict = field(default_factory=lambda: {10: "open", 11: "open", 12: "open", 13: "open", 20: "open"})
    blockers: dict = field(default_factory=lambda: {11: [], 12: [11], 13: []})
    epic_of: dict = field(default_factory=lambda: {11: 10, 12: 10, 13: 10})
    queue: list = field(default_factory=lambda: [10])
    prs: dict = field(default_factory=dict)         # branch -> {number, base, state, merge_commit, body}
    statuses: list = field(default_factory=list)
    closed: list = field(default_factory=list)
    bodies: list = field(default_factory=list)
    retargets: list = field(default_factory=list)
    threads: list = field(default_factory=list)     # the unresolved threads of every PR


class Tracker(Numbered):
    def __init__(self, w): self.w = w

    def task(self, number):
        return Task(number, f"epic ten" if number == 10 else f"task {number}", self.w.states[number], "queue", f"https://t/{number}", "body")

    def queue_candidates(self): return [self.task(n) for n in self.w.queue]
    def blockers(self, number): return [b for b in self.w.blockers.get(number, []) if self.w.states[b] == "open"]
    def epic_tasks(self, number): return [n for n, e in self.w.epic_of.items() if e == number]
    def epic_of(self, number): return self.w.epic_of.get(number)
    def mentions(self, me, since): return []
    def closing_reference(self, number): return f"Closes #{number}"

    def set_status(self, number, event):
        self.w.statuses.append((number, event))
        return True

    def close(self, number, reason):
        self.w.closed.append(number)
        self.w.states[number] = "closed"
        return True


class Host:
    """The code host over the real `origin`: a merge is made in the bare repository."""

    def __init__(self, w, origin):
        self.w, self.origin = w, origin

    def rhead(self, branch):
        done = subprocess.run(["git", "-C", str(self.origin), "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], capture_output=True, text=True)
        return done.stdout.strip() or None

    def _pr(self, branch):
        found = self.w.prs[branch]
        return Pr(found["number"], found["state"], self.rhead(branch), found["base"], branch, "https://pr", merge_commit=found["merge_commit"], commits=1)

    def pr_for_branch(self, branch): return self._pr(branch) if branch in self.w.prs else None
    def pr(self, number): return next(self._pr(b) for b, f in self.w.prs.items() if f["number"] == number)
    def branch_head(self, branch): return self.rhead(branch)
    def default_branch(self): return "master"
    def me(self): return "me"
    def checks(self, head): return "passed"
    def threads(self, pr): return list(self.w.threads)
    def open_prs(self): return []

    def open_pr(self, branch, base, title, body):
        self.w.prs[branch] = {"number": 100 + len(self.w.prs), "base": base, "state": "open", "merge_commit": "", "body": body}
        self.w.bodies.append((branch, body))
        return self._pr(branch)

    def edit_pr(self, number, body):
        branch = next(b for b, f in self.w.prs.items() if f["number"] == number)
        self.w.bodies.append((branch, body))
        self.w.prs[branch]["body"] = body
        return True

    def retarget(self, number, new):
        branch = next(b for b, f in self.w.prs.items() if f["number"] == number)
        self.w.retargets.append((number, new))
        self.w.prs[branch]["base"] = new
        return True

    def first_parents(self, sha, count):
        return sh(self.origin, "rev-list", "--first-parent", f"--max-count={count + 1}", sha).split()[1:count + 1]

    def merge(self, number, head):
        branch = next(b for b, f in self.w.prs.items() if f["number"] == number)
        found = self.w.prs[branch]
        old = sh(self.origin, "rev-parse", f"refs/heads/{found['base']}")
        tree = sh(self.origin, "merge-tree", "--write-tree", old, head).splitlines()[0]
        new = sh(self.origin, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", tree, "-p", old, "-p", head, "-m", f"merge {number}")
        sh(self.origin, "update-ref", f"refs/heads/{found['base']}", new, old)
        found.update(state="merged", merge_commit=new)
        return True


class Raising:
    def __getattr__(self, name):
        def call(*args, **kwargs):
            raise AssertionError(f"the code host was called: {name}")
        return call


def flow_of(scheme):
    """The flow of `scheme` over the live settings of the fakes."""
    return SchemeFlow(scheme, settings.SettingsLive(base.LOADED, "demo"), False)


def workflow(name, steps, on=None, per=None):
    return flow_of(schemes.linear(name, steps, on=on, per=per))


PR_STEPS = ["branch", "merge base", "push", "open PR", "merge", "task status: done", "close task"]
LOCAL_STEPS = ["branch", "merge base", "merge locally", "task status: done", "close task"]


def _machine_with(loaded, line):
    import tempfile
    folder = Path(tempfile.mkdtemp(prefix="engine-test-"))
    (folder / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.demo]\n{line}\n')
    return folder / "machine.toml"


DELIVERY = {"merge: behind": "merge base", "merge: changed": "merge base", "merge locally: behind": "merge base", "merge locally: changed": "merge base"}


def shipped(name, steps, per, **taken):
    """The chain of `steps` with the routes of the delivery the shipped scheme `name` has (a moved target or a changed delivery goes back to
    `merge base`) and the parts `taken` from it (`schemes.cut`)."""
    on = {key: to for key, to in DELIVERY.items() if key.split(": ")[0] in steps}
    return flow_of(schemes.cut(base.LOADED.scheme("demo", name), steps, on=on, per=per, **taken))


PR_FLOW = shipped("task", PR_STEPS, {"commit": ["push"]}, gates=("merge gate",), nodes=("retarget", "blocked"), edges=("merge: in epic", "task status: done: in epic"),
                  interrupts=("retarget", "blocked", "redo"))
LOCAL_FLOW = shipped("task local", LOCAL_STEPS, {}, gates=("merge gate", "checkout gate"), nodes=("blocked",),
                   edges=("merge locally: in epic", "task status: done: in epic"), interrupts=("blocked", "redo"))



class Harness:
    def __init__(self, tmp_path, monkeypatch, world, text, flow, host_raises=False, tracker_world=None):
        self.repo, self.origin, self.git = world
        monkeypatch.delenv("VATAGA_CONFIG", raising=False)
        (tmp_path / "engine.toml").write_text(text.format(more=""))
        self.tmp, self.w = tmp_path, tracker_world or Outside()
        self.host = Raising() if host_raises else Host(self.w, self.origin)
        loaded = settings.load("demo", tmp_path / "machine.toml", shipped=shipped_dir.DIR)
        self.engine = run.Engine(loaded, "demo", Tracker(self.w), self.host, self.git, base.Agent(base.World(tmp_path), {}),
                                 state=tmp_path / "state", choose=base.PICK, workflow=flow)
        self.workflow = "task local" if "task local" in text else "task"

    def ref(self, number):
        return Ref("demo", self.workflow, str(number), "")

    def journal(self, number):
        return Journal("demo", str(number), self.tmp / "state")

    def epic_journal(self):
        return Journal("demo", "epic-10", self.tmp / "state")

    def step(self, number):
        outcome = run.step(self.engine, self.ref(number))
        d = outcome.decision
        return (d.name if isinstance(d, Step) else getattr(d, "step", None) or d.reason, outcome.result)

    def until(self, number, wanted, limit=12):
        seen = []
        for _ in range(limit):
            seen.append(self.step(number))
            if seen[-1] == wanted or seen[-1][1] is None:
                return seen
        raise AssertionError(f"never reached {wanted}: {seen}")

    def work(self, number):
        """The worker's commit in the task's worktree."""
        folder = self.git.folder(Task(number, f"task {number}", "open", None))
        commit(folder, f"t{number}.txt", f"task {number}\n")
        return folder

    def deliver(self, number, last):
        """The task's steps up to `last` (a step, result), a commit of the worker after `branch`."""
        assert self.step(number) == ("branch", "ok")
        self.work(number)
        return self.until(number, last)


@pytest.fixture
def remote(tmp_path, monkeypatch, world):  # noqa: F811
    return Harness(tmp_path, monkeypatch, world, REMOTE, PR_FLOW)


@pytest.fixture
def local(tmp_path, monkeypatch, world):  # noqa: F811
    return Harness(tmp_path, monkeypatch, world, LOCAL, LOCAL_FLOW, host_raises=True)


# ---- the PR workflow

def test_the_first_member_makes_the_epic_branch_and_starts_from_it_and_its_pr_targets_it(remote):
    assert remote.step(11) == ("branch", "ok")
    assert remote.epic_journal().read()[-1]["epic_branch"] == EPIC_BRANCH and remote.epic_journal().read()[-1]["target"] == "master"
    assert sh(remote.origin, "rev-parse", f"refs/heads/{EPIC_BRANCH}") == sh(remote.origin, "rev-parse", "refs/heads/master")
    assert remote.git.branch_head(EPIC_BRANCH, "local") is None               # the remote is the source of truth: nothing local is made
    remote.work(11)
    assert remote.until(11, ("open PR", "ok"))[-1] == ("open PR", "ok")
    assert remote.w.prs["feat/sp-11/task-11"]["base"] == EPIC_BRANCH
    assert "Closes #11" not in remote.w.prs["feat/sp-11/task-11"]["body"]


def test_a_delivered_member_records_target_and_merge_and_skips_its_statuses_and_the_epic_journal_holds_only_the_pair(remote):
    remote.deliver(11, ("merge", "ok"))
    done = [e for e in remote.journal(11).read() if e.get("step") == "merge"][-1]["data"]
    epic_head = sh(remote.origin, "rev-parse", f"refs/heads/{EPIC_BRANCH}")
    assert done["target"] == EPIC_BRANCH and done["merged"] == epic_head
    assert remote.w.statuses == [] and remote.w.closed == []
    assert [sorted(e) for e in remote.epic_journal().read() if "step" in e] == []
    assert sh(remote.origin, "rev-parse", "refs/heads/master") != epic_head       # the target is untouched


def test_a_blocked_member_waits_while_the_blockers_pr_is_open_and_starts_from_the_epic_head_when_it_is_in(remote):
    remote.deliver(11, ("open PR", "ok"))
    assert remote.step(12)[0] == "blocked"                                 # no stacking inside an epic
    assert remote.git.branch_head("feat/sp-12/task-12", "local") is None
    assert remote.until(11, ("merge", "ok"))[-1] == ("merge", "ok")
    assert remote.step(12) == ("branch", "ok")
    folder = remote.git.folder(Task(12, "task 12", "open", None))
    assert (Path(folder) / "t11.txt").exists()


def test_a_member_starts_from_the_remote_epic_head_and_the_local_epic_branch_and_its_worktree_stay_where_they_were(remote):
    remote.step(11)
    stale = remote.git.worktree(EPIC_BRANCH, "epic-10", f"origin/{EPIC_BRANCH}")
    before = sh(stale, "rev-parse", "HEAD")
    remote.work(11)
    remote.until(11, ("merge", "ok"))
    assert sh(stale, "rev-parse", "HEAD") == before == sh(remote.repo, "rev-parse", EPIC_BRANCH)
    assert remote.step(12) == ("branch", "ok")
    folder = remote.git.folder(Task(12, "task 12", "open", None))
    assert (Path(folder) / "t11.txt").exists()
    assert sh(stale, "rev-parse", "HEAD") == before and not (Path(stale) / "t11.txt").exists()


def test_members_are_delivered_in_the_epics_order_whatever_order_they_are_ready_in(remote):
    remote.deliver(11, ("merge", "ok"))
    remote.deliver(13, ("merge gate", None))                 # #12 is earlier: #13 is ready and waits
    remote.deliver(12, ("merge", "ok"))
    assert remote.until(13, ("merge", "ok"))[-1] == ("merge", "ok")
    merged = sh(remote.origin, "log", "--first-parent", "--format=%s", EPIC_BRANCH).splitlines()
    assert [m for m in merged if m.startswith("merge ")] == [f"merge {remote.w.prs[f'feat/sp-{n}/task-{n}']['number']}" for n in (13, 12, 11)]


def test_unresolved_comments_hold_a_member_that_is_next_in_the_epics_order_through_the_shipped_waits(remote):
    remote.deliver(11, ("merge", "ok"))
    remote.w.threads = [Thread("t1", "a.py", 1, False, (Comment("c1", "someone", "fix it", "2026-01-01", False),))]
    remote.deliver(12, ("merge gate", None))                              # #12 is next, a comment needs work: the shipped waits hold it
    remote.w.threads = []
    assert remote.until(12, ("merge", "ok"))[-1] == ("merge", "ok")


def test_an_epic_that_is_delivered_sends_its_members_to_the_target_and_their_prs_are_retargeted_with_the_closing_reference(remote):
    remote.deliver(13, ("open PR", "ok"))
    remote.epic_journal().append({"step": "merge", "result": "ok", "head": "x", "data": {"target": "master", "merged": "y"}, "source": "engine"})
    assert remote.step(13) == ("retarget", "ok")
    assert remote.w.retargets == [(100, "master")]
    remote.step(13)
    assert "Closes #13" in remote.w.prs["feat/sp-13/task-13"]["body"]


def test_a_member_whose_epic_is_delivered_after_the_facts_were_read_is_changed_and_nothing_is_merged(remote, monkeypatch):
    remote.deliver(13, ("merge gate", None))
    remote.deliver(11, ("merge", "ok"))
    remote.deliver(12, ("merge", "ok"))
    remote.until(13, ("push", "ok"))
    entered = epics.lock

    def late(engine, number):
        remote.epic_journal().append({"step": "merge", "result": "ok", "head": "x", "data": {"target": "master", "merged": "y"}, "source": "engine"})
        return entered(engine, number)
    monkeypatch.setattr(epics, "lock", late)
    assert remote.until(13, ("merge", "changed"))[-1] == ("merge", "changed")
    assert remote.w.prs["feat/sp-13/task-13"]["state"] == "open"


def test_an_epic_that_is_not_in_the_queue_leaves_the_task_on_the_target(remote):
    remote.w.queue = []
    remote.deliver(11, ("open PR", "ok"))
    assert remote.w.prs["feat/sp-11/task-11"]["base"] == "master" and remote.epic_journal().read() == []


def test_epic_branch_off_is_todays_behaviour(tmp_path, monkeypatch, world):  # noqa: F811
    harness = Harness(tmp_path, monkeypatch, world, REMOTE.replace("epic_branch = true", "epic_branch = false"), PR_FLOW)
    harness.deliver(11, ("open PR", "ok"))
    assert harness.w.prs["feat/sp-11/task-11"]["base"] == "master" and harness.epic_journal().read() == []


def test_the_guard_refuses_an_epic_branch_with_a_forbidden_word_before_anything_is_pushed(remote):
    protected = guard.protect(remote.engine, terms=lambda: ["epic"])
    with pytest.raises(guard.Forbidden):
        protected.git.ensure_branch(EPIC_BRANCH, "origin/master", True)
    assert remote.host.rhead(EPIC_BRANCH) is None


# ---- the local workflow: no code host

def test_a_local_member_merges_into_the_epic_worktree_and_the_target_and_main_checkout_stay(local):
    master = sh(local.repo, "rev-parse", "master")
    local.deliver(11, ("merge locally", "ok"))
    assert sh(local.repo, "rev-parse", "master") == master and sh(local.repo, "status", "--porcelain") == ""
    epic_head = sh(local.repo, "rev-parse", EPIC_BRANCH)
    folder = local.git.worktree_of(EPIC_BRANCH)
    assert sh(folder, "rev-parse", "HEAD") == epic_head and (Path(folder) / "t11.txt").exists()
    done = [e for e in local.journal(11).read() if e.get("step") == "merge locally"][-1]["data"]
    assert done["target"] == EPIC_BRANCH and done["merged"] == epic_head
    assert local.w.statuses == [] and local.w.closed == []


def test_a_local_member_blocked_by_a_task_outside_the_epic_waits_on_its_journal_and_never_stacks(local):
    local.w.blockers[13] = [20]
    assert local.step(13) == ("blocked", None)                           # no journal: held while it is open
    local.journal(20).append({"step": "branch", "result": "ok", "head": None, "data": {"target": "master"}, "source": "engine"})
    assert local.step(13) == ("blocked", None)
    local.journal(20).append({"step": "merge locally", "result": "ok", "head": "h", "data": {"target": "master", "merged": sh(local.repo, "rev-parse", "master")}, "source": "engine"})
    assert local.step(13) == ("branch", "ok")


def test_a_local_member_waits_for_the_earlier_members_and_is_held_by_a_busy_epic_worktree(local):
    local.deliver(11, ("merge locally", "ok"))
    local.deliver(13, ("merge gate", None))
    local.deliver(12, ("merge locally", "ok"))
    folder = local.git.worktree_of(EPIC_BRANCH)
    (Path(folder) / "mine.txt").write_text("a user's file\n")
    assert local.until(13, ("checkout gate", None))[-1] == ("checkout gate", None)
    (Path(folder) / "mine.txt").unlink()
    assert local.until(13, ("merge locally", "ok"))[-1] == ("merge locally", "ok")


# ---- the shipped workflows

def shipped_flow(name, loaded=None):
    """The flow of the whole shipped scheme `name`, as the engine builds it."""
    loaded = loaded or base.LOADED
    return SchemeFlow(loaded.scheme("demo", name), settings.SettingsLive(loaded, "demo"), False)


def _ready(name, delivered=None):
    """A journal that has passed everything before the gate of the merge of `name`, and the facts of its task."""
    steps = ["take task", "branch", "merge base", "worker", *(["push"] if name == "task" else []), "reviewer", "checks"]
    if name == "task":
        steps.append("open PR")
    results = {"worker": "done", "reviewer": "go", "checks": "passed"}
    journal = [{"step": step, "result": results.get(step, "ok"), "head": "h"} for step in steps] + [{"step": "owner yes on merge", "result": "yes", "head": "h", "source": "owner"}]
    found = dict(task=Task(7, "t", "open", None), head="h", base="master", pr=7 if name == "task" else None, checks="passed", closed=False, no_setup=True)
    return journal, lambda **more: Facts(**{**found, **more})


def test_the_shipped_task_workflow_holds_the_merge_for_threads_and_for_earlier_members_and_the_setting_only_drops_the_threads():
    local = base.LOADED.scheme("demo", "task local")
    assert local.nodes["merge gate"].until == "!earlier_members_pending" and [e.to for e in local.edges_from("merge gate")] == ["checkout gate"]
    assert base.LOADED.value("workflows.task local.waits") is None
    task = base.LOADED.scheme("demo", "task")
    assert task.nodes["merge gate"].until == ("!(setting('merge_waits_for_threads') && needs_work) && !earlier_members_pending"
                                             " && (epic == null || in_epic_branch || !epic_branch_ready)")
    journal, facts = _ready("task")
    thread = (("t1", "c1", "2026-01-01"),)
    assert shipped_flow("task").decisions(facts(needs_work=thread), journal)[0] == Wait("merge gate")
    assert shipped_flow("task").decisions(facts(earlier_members_pending=True), journal)[0] == Wait("merge gate")
    assert shipped_flow("task").decisions(facts(), journal)[0] == Step("merge")
    machine = Path(tempfile.mkdtemp(prefix="engine-test-")) / "machine.toml"
    off = settings.load("demo", machine_file=machine, machine_text='[repositories.demo]\nmerge_waits_for_threads = false\n', shipped=shipped_dir.DIR)
    assert shipped_flow("task", off).decisions(facts(needs_work=thread), journal)[0] == Step("merge")
    assert shipped_flow("task", off).decisions(facts(earlier_members_pending=True), journal)[0] == Wait("merge gate")


def test_a_member_not_yet_on_the_epic_branch_does_not_merge():
    journal, facts = _ready("task")
    assert shipped_flow("task").decisions(facts(epic="10", epic_branch_ready=True, in_epic_branch=False), journal)[0] == Wait("merge gate")


def test_a_member_stacked_on_its_blockers_branch_does_not_merge_whatever_its_blocker_state():
    journal, facts = _ready("task")
    stacked = dict(epic="10", epic_branch_ready=True, in_epic_branch=False, wanted=BRANCH_11, base=BRANCH_11)
    assert shipped_flow("task").decisions(facts(earlier_members_pending=False, **stacked), journal)[0] == Wait("merge gate")
    assert shipped_flow("task").decisions(facts(earlier_members_pending=True, **stacked), journal)[0] == Wait("merge gate")


def test_a_task_outside_an_epic_route_passes_the_merge_gate():
    journal, facts = _ready("task")
    assert shipped_flow("task").decisions(facts(epic=None, in_epic_branch=False), journal)[0] == Step("merge")


def test_a_member_on_the_epic_branch_passes_the_merge_gate():
    journal, facts = _ready("task")
    assert shipped_flow("task").decisions(facts(epic="10", epic_branch_ready=True, in_epic_branch=True), journal)[0] == Step("merge")


def test_a_member_of_an_epic_whose_branch_is_not_chosen_passes_the_merge_gate():
    journal, facts = _ready("task")
    assert shipped_flow("task").decisions(facts(epic="10", epic_branch_ready=False, in_epic_branch=False), journal)[0] == Step("merge")


def test_a_shipped_merge_waits_on_the_first_fact_that_is_true():
    journal, facts = _ready("task local")
    assert shipped_flow("task local").decisions(facts(earlier_members_pending=True), journal)[0] == Wait("merge gate")
    assert shipped_flow("task local").decisions(facts(checkout_busy=True), journal)[0] == Wait("checkout gate")
    assert shipped_flow("task local").decisions(facts(), journal)[0] == Step("merge locally")


def test_the_step_epic_branch_chooses_the_pair_makes_the_branch_and_is_skipped_once_it_exists(tmp_path, monkeypatch, world):  # noqa: F811
    flow = workflow("epic", ["epic branch"])
    harness = Harness(tmp_path, monkeypatch, world, REMOTE, flow)
    assert harness.step(10) == ("epic branch", "ok")
    assert (harness.epic_journal().read()[-1]["target"], harness.epic_journal().read()[-1]["epic_branch"]) == ("master", EPIC_BRANCH)
    assert harness.host.rhead(EPIC_BRANCH) == harness.host.rhead("master")


def _entries(*pairs, head="h"):
    return [{"step": step, "result": result, "head": head} for step, result in pairs]


@pytest.mark.parametrize("name, delivering", (("task", "merge"), ("task local", "merge locally")))
def test_a_changed_delivery_in_the_shipped_tables_goes_back_through_merge_base_reviewer_checks_and_the_yes(name, delivering):
    flow = shipped_flow(name)
    journal, facts = _ready(name)
    entries = journal + _entries((delivering, "changed"))
    assert flow.decisions(facts(), entries)[0] == Step("merge base")
    entries += _entries(("merge base", "ok"), head="h2")
    again = [flow.decisions(facts(head="h2"), entries)[0]]
    again_steps = (("worker", "done"), ("push", "ok"), ("reviewer", "go"), ("checks", "passed"), ("owner yes on merge", "yes"))     # the open PR is not run again
    for step, result in (again_steps if name == "task" else [x for x in again_steps if x[0] != "push"]):
        assert again[-1] == (Wait(step) if step == "owner yes on merge" else Step(step))   # the yes is an ask: the owner is waited for
        entries += _entries((step, result), head="h2")
        again.append(flow.decisions(facts(head="h2"), entries)[0])
    assert again[-1] == Step(delivering)




def test_a_delivery_killed_after_its_head_reached_the_target_counts_the_epic_as_delivered(remote):
    remote.step(11)
    head = remote.git.branch_head("master", "local")
    remote.epic_journal().append({"started": "merge", "head": "0" * 40})
    assert epics.epic_delivered(remote.engine, 10, ("master", EPIC_BRANCH), False) is False
    remote.epic_journal().append({"started": "merge", "head": head})
    assert epics.epic_delivered(remote.engine, 10, ("master", EPIC_BRANCH), False) is True


# ---- stack_in_epic

BRANCH_11 = "feat/sp-11/task-11"


@pytest.fixture
def stacked(tmp_path, monkeypatch, world):  # noqa: F811
    return lambda **world_args: Harness(tmp_path, monkeypatch, world, REMOTE.replace("{more}", "stack_in_epic = true"), PR_FLOW,
                                        tracker_world=Outside(**world_args))


def test_with_stack_in_epic_a_member_starts_on_its_blockers_open_pr(stacked):
    h = stacked()
    h.deliver(11, ("open PR", "ok"))
    assert h.step(12)[0] != "blocked"
    assert (Path(h.git.folder(Task(12, "task 12", "open", None))) / "t11.txt").exists()


def test_with_stack_in_epic_two_undelivered_blockers_wait(stacked):
    h = stacked(blockers={11: [], 12: [11, 13], 13: []})
    h.deliver(11, ("open PR", "ok"))
    h.deliver(13, ("open PR", "ok"))
    assert h.step(12)[0] == "blocked"


def test_with_stack_in_epic_a_delivered_member_blocker_is_not_counted(stacked):
    h = stacked(blockers={11: [], 12: [11, 13], 13: []})
    h.deliver(13, ("merge", "ok"))
    h.deliver(11, ("open PR", "ok"))
    h.w.states[13] = "closed"
    assert h.step(12)[0] != "blocked"
    assert (Path(h.git.folder(Task(12, "task 12", "open", None))) / "t11.txt").exists()


def test_with_stack_in_epic_a_blocker_without_a_pr_is_waited_for(stacked):
    h = stacked()
    h.step(11)
    h.work(11)
    assert h.step(12)[0] == "blocked"


def test_with_stack_in_epic_a_member_blocker_and_an_outside_blocker_with_open_prs_wait(stacked):
    h = stacked(blockers={11: [], 12: [11, 20], 13: []})
    h.deliver(11, ("open PR", "ok"))
    h.w.prs["feat/sp-20/task-20"] = {"number": 200, "base": "master", "state": "open", "merge_commit": "", "body": ""}
    h.git.ensure_branch("feat/sp-20/task-20", "master", True)
    sh(h.origin, "update-ref", "refs/heads/feat/sp-20/task-20", sh(h.origin, "rev-parse", "refs/heads/master"))
    assert h.step(12)[0] == "blocked"


def test_a_stacked_member_is_retargeted_onto_the_epic_branch_when_its_blocker_merges(stacked):
    h = stacked()
    h.deliver(11, ("open PR", "ok"))
    h.deliver(12, ("open PR", "ok"))
    assert h.w.prs["feat/sp-12/task-12"]["base"] == BRANCH_11
    h.until(11, ("merge", "ok"))
    seen = h.until(12, ("merge", "ok"))
    names = [name for name, _ in seen]
    assert names[0] == "retarget" and names.index("retarget") < names.index("merge"), seen      # the gate let it through once it was retargeted
    assert h.w.prs["feat/sp-12/task-12"]["base"] == EPIC_BRANCH


def test_a_stacked_member_does_not_merge_before_it_is_retargeted(stacked):
    h = stacked()
    h.deliver(11, ("open PR", "ok"))
    h.deliver(12, ("open PR", "ok"))
    for _ in range(6):
        assert h.step(12)[0] != "merge"
    assert h.w.prs["feat/sp-12/task-12"]["state"] == "open"


def test_a_local_workflow_ignores_stack_in_epic(tmp_path, monkeypatch, world):  # noqa: F811
    h = Harness(tmp_path, monkeypatch, world, LOCAL.replace("{more}", "stack_in_epic = true"), LOCAL_FLOW, host_raises=True)
    assert h.step(11) == ("branch", "ok")
    h.work(11)
    assert h.step(12)[0] == "blocked"


def test_stack_in_epic_is_off_by_default():
    assert base.LOADED.repository_value("demo", "stack_in_epic") is False


def test_stack_in_epic_needs_the_merge_method_merge(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text('[skills]\nadapter = "none"\n[repositories.demo]\nbase = "master"\nstack_in_epic = true\nmerge_method = "squash"\n')
    with pytest.raises(settings.SettingsError) as error:
        settings.load("demo", tmp_path / "machine.toml", shipped=shipped_dir.DIR)
    assert "stack_in_epic" in str(error.value) and "merge_method" in str(error.value)


def test_with_stack_in_epic_a_member_blocker_and_an_outside_blocker_without_a_pr_wait_together(stacked):
    h = stacked(blockers={11: [], 12: [11, 20], 13: []})
    h.deliver(11, ("open PR", "ok"))
    found = works_on.task_facts(h.engine, h.ref(12), h.journal(12).read())
    assert found.blocked == (11, 20) and found.wanted == EPIC_BRANCH, found
