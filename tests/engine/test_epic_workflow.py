"""The workflows `epic` and `epic local`: an epic is delivered whole into its target (works_on.py, epics.py, run.py, defaults.toml).

Real git (a bare `origin` and a clone) and the shipped tables; the tracker and the code host are the fakes of test_epic_branch.py with
statuses, failing reads and writes added. The epic #10 has the tasks #11, #12 (blocked by #11) and #13; they run through the member tables
of test_epic_branch.py, the epic through the settings' own table of its workflow.
"""
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from singlepane.engine import epics, run, settings, works_on
from singlepane.engine.adapters.command_check import CommandCheck
from singlepane.engine.decisions import Ask, End, Step, Wait
from singlepane.engine.journal import Journal
from singlepane.engine.ports import Task
from singlepane.engine.refs import Ref
from tests.engine.numbered import read_queue
from tests.engine import test_run as base
from tests.engine.test_epic_branch import (EPIC_BRANCH, LOCAL, LOCAL_FLOW, PR_FLOW, REMOTE, Harness, Host, Outside, Tracker, _machine_with)
from tests.engine.test_git_adapter import commit, run as sh, world  # noqa: F401  (fixture)


class Down(Exception):
    """The tracker is not reachable."""


@dataclass
class Wide(Outside):
    status: dict = field(default_factory=dict)
    fail_reads: bool = False
    fail_status: set = field(default_factory=set)
    fail_close: set = field(default_factory=set)
    crash_after_status: int | None = None       # the engine dies after this many status writes
    crash_after_merge: bool = False
    titles: list = field(default_factory=list)  # the epic's title at each read, when set
    merges: int = 0


class WideTracker(Tracker):
    def task(self, number):
        if self.w.fail_reads:
            raise Down("the tracker is down")
        found = super().task(number)
        title = self.w.titles.pop(0) if number == 10 and self.w.titles else found.title
        return replace(found, title=title, status=self.w.status.get(number, "queue"))

    def epic_tasks(self, number):
        if self.w.fail_reads:
            raise Down("the tracker is down")
        return super().epic_tasks(number)

    def set_status(self, number, event):
        if number in self.w.fail_status:
            raise Down(f"cannot write the status of #{number}")
        if self.w.crash_after_status is not None and sum(1 for _ in self.w.statuses) >= self.w.crash_after_status:
            raise base.Crash()
        self.w.statuses.append((number, event))
        self.w.status[number] = event
        return True

    def close(self, number, reason):
        if number in self.w.fail_close:
            raise Down(f"cannot close #{number}")
        return super().close(number, reason)


class WideHost(Host):
    def merge(self, number, head):
        super().merge(number, head)
        self.w.merges += 1
        if self.w.crash_after_merge:
            raise base.Crash()
        return True


class Squash(WideHost):
    """A host that squashes: the merge commit has one parent, the old target head (no ancestry to the PR's head)."""

    def merge(self, number, head):
        branch = next(b for b, f in self.w.prs.items() if f["number"] == number)
        found = self.w.prs[branch]
        old = sh(self.origin, "rev-parse", f"refs/heads/{found['base']}")
        tree = sh(self.origin, "merge-tree", "--write-tree", old, head).splitlines()[0]
        new = sh(self.origin, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", tree, "-p", old, "-m", f"squash {number}")
        sh(self.origin, "update-ref", f"refs/heads/{found['base']}", new, old)
        found.update(state="merged", merge_commit=new)
        return True


EPIC_REMOTE = REMOTE.replace("[repositories.demo]", '[repository_defaults]\nworkflows = ["task", "epic"]\n[repositories.demo]')
EPIC_LOCAL = LOCAL.replace('workflows = ["task local", ', 'workflows = ["task local", "epic local", ').replace('{more}', 'check = "true"\n{more}')


class EpicHarness(Harness):
    def __init__(self, tmp_path, monkeypatch, world, text, flow, host_raises=False, host=Host, text_replace=()):  # noqa: F811
        for old, new in text_replace:
            text = text.replace(old, new)
        w = Wide()
        super().__init__(tmp_path, monkeypatch, world, text, flow, host_raises=host_raises, tracker_world=w)
        if not host_raises:
            self.host = host(w, self.origin)
        self.engine = replace(self.engine, tracker=WideTracker(w), host=self.host, command=CommandCheck(state=tmp_path / "commands"), workflow=None)
        self.member_engine = replace(self.engine, workflow=PR_FLOW if "task local" not in text else LOCAL_FLOW)
        self.is_local = "task local" in text
        self.epic_ref = Ref("demo", "epic local" if self.is_local else "epic", "10", "epic-")
        self.notes = []

    def step(self, number):
        outcome = run.step(self.member_engine, self.ref(number))
        return base.label(outcome)

    def estep(self):
        outcome = run.step(self.engine, self.epic_ref)
        self.notes.append(outcome.note)
        return base.label(outcome), outcome

    def e(self):
        return self.estep()[0]

    def euntil(self, wanted, limit=40):
        seen = []
        for _ in range(limit):
            label, outcome = self.estep()
            seen.append(label)
            if label == wanted:
                return seen
            if isinstance(outcome.decision, End):
                break
            if outcome.result == "started" or (isinstance(outcome.decision, Wait) and outcome.decision.step.startswith("command")):
                time.sleep(0.05)
            if isinstance(outcome.decision, Wait) and outcome.decision.step == "owner yes on merge":
                self.yes()
            elif isinstance(outcome.decision, (Ask, Wait)) and label != wanted and not outcome.decision.step.startswith("command"):
                break
        raise AssertionError(f"never reached {wanted}: {seen}")

    def yes(self):
        asked = [e for e in self.epic_journal().read() if e.get("asked") == "owner yes on merge"][-1]
        self.epic_journal().append({"step": "owner yes on merge", "result": "yes", "head": asked["head"], "commit": asked.get("commit"), "source": "owner"})

    def all_members(self):
        for n in (11, 12, 13):
            self.deliver(n, ("merge locally", "ok") if self.is_local else ("merge", "ok"))

    def add_member(self, number):
        self.w.states[number] = "open"
        self.w.blockers[number] = []
        self.w.epic_of[number] = 10

    def entries(self):
        return self.epic_journal().read()


@pytest.fixture
def remote(tmp_path, monkeypatch, world):  # noqa: F811
    return EpicHarness(tmp_path, monkeypatch, world, EPIC_REMOTE, PR_FLOW, host=WideHost)


@pytest.fixture
def local(tmp_path, monkeypatch, world):  # noqa: F811
    return EpicHarness(tmp_path, monkeypatch, world, EPIC_LOCAL, LOCAL_FLOW, host_raises=True)


def master(h):
    return sh(h.repo, "rev-parse", "master") if h.is_local else sh(h.origin, "rev-parse", "refs/heads/master")


# ---- an epic with its members not in, then whole

def test_an_epic_with_an_open_member_not_in_is_found_and_its_row_names_the_member(remote):
    found = works_on.SOURCES["epics"].find(remote.engine, "epic", "", read_queue(remote.engine.tracker))
    assert [(ref.text(), version) for ref, version in found] == [("demo#epic-10", "")]
    assert remote.e() == ("epic branch", "ok") and remote.e() == ("merge base", "ok") and remote.e() == ("push", "ok")
    label, outcome = remote.estep()
    assert label == ("checks gate", None) and "#11" in outcome.note


def test_an_epic_goes_through_checks_the_yes_and_the_merge_and_ends_with_its_members_done_and_closed(remote):
    remote.all_members()
    assert remote.euntil(("open PR", "ok"))[-4:-1] == [("merge base", "ok"), ("push", "ok"), ("checks", "passed")]       # the members made the branch: its step is skipped
    assert remote.w.prs[EPIC_BRANCH]["base"] == "master"
    assert remote.e() == ("owner yes on merge", None)
    remote.yes()
    assert remote.e() == ("merge", "ok")
    done = [e for e in remote.entries() if e.get("step") == "merge"][-1]
    assert sh(remote.origin, "rev-parse", "refs/heads/master") == done["data"]["merged"]
    assert [remote.e() for _ in range(4)] == [("tasks status: done", "ok"), ("close tasks", "ok"), ("task status: done", "ok"), ("close task", "ok")]
    assert sorted(remote.w.statuses) == [(10, "done"), (11, "done"), (12, "done"), (13, "done")]
    assert sorted(remote.w.closed) == [10, 11, 12, 13]
    assert isinstance(remote.estep()[1].decision, End)


def test_a_local_epic_is_checked_by_the_command_and_merged_locally_without_the_code_host(local):
    local.all_members()
    local.euntil(("checks", "passed"))
    assert local.e() == ("owner yes on merge", None)
    local.yes()
    assert local.e() == ("merge locally", "ok")
    assert (Path(local.repo) / "t11.txt").exists() and (Path(local.repo) / "t13.txt").exists()
    assert [local.e() for _ in range(4)] == [("tasks status: done", "ok"), ("close tasks", "ok"), ("task status: done", "ok"), ("close task", "ok")]
    assert sorted(local.w.closed) == [10, 11, 12, 13]


def test_a_member_added_after_the_pr_is_open_holds_the_merge_and_the_new_head_is_checked_again(remote):
    remote.all_members()
    remote.euntil(("open PR", "ok"))
    remote.add_member(14)
    assert remote.e() == ("owner yes on merge", None)
    remote.yes()
    label, outcome = remote.estep()
    assert label == ("merge gate", None) and "#14" in outcome.note
    remote.deliver(14, ("merge", "ok"))
    assert remote.e() == ("checks", "passed")                      # the head is new: checks and the yes again
    assert remote.e() == ("owner yes on merge", None)
    remote.yes()
    assert remote.e() == ("merge", "ok")


def test_killed_after_the_first_status_the_next_step_writes_the_rest_and_nothing_is_merged_twice(remote):
    remote.all_members()
    remote.euntil(("open PR", "ok"))
    remote.e()
    remote.yes()
    assert remote.e() == ("merge", "ok")
    merges = remote.w.merges
    remote.w.crash_after_status = 1
    with pytest.raises(base.Crash):
        remote.estep()
    remote.w.crash_after_status = None
    assert remote.e() == ("tasks status: done", "ok")
    assert sorted(remote.w.statuses) == [(11, "done"), (12, "done"), (13, "done")] and remote.w.merges == merges
    assert len([e for e in remote.entries() if e.get("step") == "merge" and e.get("result") == "ok"]) == 1


def test_a_failing_status_write_is_partial_retried_and_after_three_failures_a_question(remote):
    remote.all_members()
    remote.euntil(("open PR", "ok"))
    remote.e()
    remote.yes()
    remote.e()
    remote.w.fail_status = {12}
    assert [remote.e() for _ in range(3)] == [("tasks status: done", "partial")] * 3
    label, outcome = remote.estep()
    assert isinstance(outcome.decision, Ask) and outcome.decision.step == "tasks status: done: round limit"
    assert set(outcome.decision.options) == {"one more round", "stop"}
    assert (11, "done") in remote.w.statuses and (12, "done") not in remote.w.statuses


def test_a_member_removed_from_the_epic_after_its_delivery_is_still_closed_by_its_own_journal(remote):
    remote.all_members()
    remote.euntil(("open PR", "ok"))
    remote.e()
    remote.yes()
    remote.e()
    del remote.w.epic_of[11]
    assert [remote.e() for _ in range(2)] == [("tasks status: done", "ok"), ("close tasks", "ok")]
    assert 11 in remote.w.closed and (11, "done") in remote.w.statuses


def test_killed_after_the_merge_before_its_entry_the_epic_is_delivered_and_no_second_merge_is_made(remote):
    remote.all_members()
    remote.euntil(("open PR", "ok"))
    remote.e()
    remote.yes()
    remote.w.crash_after_merge = True
    with pytest.raises(base.Crash):
        remote.estep()
    remote.w.crash_after_merge = False
    merges = remote.w.merges
    assert [e for e in remote.entries() if e.get("started") == "merge"][-1]["head"]
    assert remote.e() == ("merge", "ok") and remote.w.merges == merges
    remote.add_member(14)
    remote.deliver(14, ("open PR", "ok"))
    assert remote.w.prs["feat/sp-14/task-14"]["base"] == "master"


def test_a_task_added_to_the_epic_after_its_merge_is_delivered_into_the_target_as_an_ordinary_task(remote):
    remote.all_members()
    remote.euntil(("close task", "ok"))
    remote.add_member(14)
    remote.deliver(14, ("merge", "ok"))
    assert remote.w.prs["feat/sp-14/task-14"]["base"] == "master"
    assert remote.until(14, ("task status: done", "ok"))[-1] == ("task status: done", "ok") and (14, "done") in remote.w.statuses


def test_a_tracker_read_failing_leaves_the_epic_with_no_decision(remote):
    remote.e()
    before = remote.entries()
    remote.w.fail_reads = True
    with pytest.raises(Down):
        remote.estep()
    assert remote.entries() == before


def test_a_conflict_merging_the_target_into_the_epic_branch_is_a_question_retry_or_stop(remote):
    remote.deliver(11, ("merge", "ok"))
    commit(remote.repo, "t11.txt", "someone else\n")
    sh(remote.repo, "push", "origin", "master")
    seen = []
    for _ in range(4):
        label, outcome = remote.estep()
        seen.append(label)
        if isinstance(outcome.decision, Ask):
            break
    assert isinstance(outcome.decision, Ask) and outcome.decision.step == "base conflict"
    assert set(outcome.decision.options) == {"retry", "stop"}


def test_a_local_epic_stopped_after_two_members_keeps_its_branch_and_worktree_with_their_work(local):
    local.deliver(11, ("merge locally", "ok"))
    local.deliver(12, ("merge locally", "ok"))
    local.epic_journal().append({"action": "stop", "step": "epic branch", "source": "owner"})
    local.estep()
    folder = local.git.worktree_of(EPIC_BRANCH)
    assert folder and (Path(folder) / "t11.txt").exists() and (Path(folder) / "t12.txt").exists()
    assert local.git.branch_head(EPIC_BRANCH, "local") == sh(folder, "rev-parse", "HEAD")
    assert [e for e in local.entries() if e.get("step") == "cleanup"][-1]["result"] == "kept"


def test_two_first_members_starting_at_once_while_the_title_changes_use_one_recorded_pair(remote):
    remote.w.titles = [f"epic title {i}" for i in range(40)]
    results = []
    threads = [threading.Thread(target=lambda n=n: results.append(remote.step(n))) for n in (11, 13)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    pairs = [e for e in remote.entries() if "epic_branch" in e and "step" not in e]
    assert len(pairs) == 1
    for number in (11, 13):
        data = [e for e in remote.journal(number).read() if e.get("step") == "branch"][-1]["data"]
        assert data["epic_branch"] == pairs[0]["epic_branch"]


def test_a_title_changed_after_the_first_delivery_keeps_the_recorded_branch_and_the_member_in(remote):
    remote.deliver(11, ("merge", "ok"))
    remote.w.titles = ["another title"] * 40
    engine = replace(remote.engine)
    facts = works_on.WORKS_ON["epic"].facts(engine, remote.epic_ref, [])
    assert works_on.WORKS_ON["epic"].branch(engine, facts) == EPIC_BRANCH
    assert facts.members_in == (11,) and 11 not in [int(n) for n in facts.members_pending]


def test_a_newer_release_branch_changes_nothing_for_an_epic_and_its_members(tmp_path, monkeypatch, world):  # noqa: F811
    repo, origin, git = world
    sh(repo, "push", "origin", "master:refs/heads/release-1")
    h = EpicHarness(tmp_path, monkeypatch, world, EPIC_REMOTE, PR_FLOW, host=WideHost, text_replace=(('base = "master"', 'base = "release-*"'),))
    assert h.step(11) == ("branch", "ok")
    sh(repo, "checkout", "-q", "master")
    sh(repo, "push", "origin", "master:refs/heads/release-2")
    assert h.e() == ("merge base", "ok")
    assert [e for e in h.entries() if "epic_branch" in e and "step" not in e][0]["target"] == "release-1"
    facts = works_on.WORKS_ON["epic"].facts(h.engine, h.epic_ref, [])
    assert facts.base == "release-1" and facts.target == "release-1"


def _advance_epic(h):
    """A member lands in the epic branch between the facts read and the delivery lock."""
    entered = epics.lock

    def late(engine, number):
        if h.is_local:
            commit(h.git.worktree_of(EPIC_BRANCH), "late.txt")
        else:
            old = sh(h.origin, "rev-parse", f"refs/heads/{EPIC_BRANCH}")
            tree = sh(h.origin, "rev-parse", f"{old}^{{tree}}")
            new = sh(h.origin, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", tree, "-p", old, "-m", "late member")
            sh(h.origin, "update-ref", f"refs/heads/{EPIC_BRANCH}", new, old)
        return entered(engine, number)
    return late


def test_a_member_delivered_between_the_facts_and_the_lock_makes_the_merge_changed_and_checks_and_the_yes_come_again(remote, monkeypatch):
    remote.all_members()
    remote.euntil(("open PR", "ok"))
    remote.e()
    remote.yes()
    monkeypatch.setattr(epics, "lock", _advance_epic(remote))
    assert remote.e() == ("merge", "changed")
    monkeypatch.undo()
    assert remote.w.prs[EPIC_BRANCH]["state"] == "open"
    assert remote.e() == ("merge base", "ok")
    assert remote.euntil(("checks", "passed"))
    assert remote.e() == ("owner yes on merge", None)


def test_a_local_member_delivered_between_the_facts_and_the_lock_makes_the_merge_changed_and_checks_and_the_yes_come_again(local, monkeypatch):
    local.all_members()
    local.euntil(("checks", "passed"))
    local.e()
    local.yes()
    monkeypatch.setattr(epics, "lock", _advance_epic(local))
    assert local.e() == ("merge locally", "changed")
    monkeypatch.undo()
    master_before = master(local)
    assert local.e() == ("merge base", "ok")
    local.euntil(("checks", "passed"))
    assert local.e() == ("owner yes on merge", None) and master(local) == master_before


def test_a_member_merged_into_the_remote_epic_branch_after_the_worktree_exists_is_fast_forwarded_pushed_over_and_checked(remote):
    remote.step(11)
    assert remote.e() == ("merge base", "ok")
    folder = remote.git.worktree_of(EPIC_BRANCH)
    remote.work(11)
    remote.until(11, ("merge", "ok"))
    new = sh(remote.origin, "rev-parse", f"refs/heads/{EPIC_BRANCH}")
    assert sh(folder, "rev-parse", "HEAD") != new
    assert remote.e() == ("push", "moved")
    assert remote.e() == ("merge base", "ok") and sh(folder, "rev-parse", "HEAD") == new
    assert remote.e() == ("push", "ok")
    remote.deliver(12, ("merge", "ok"))
    remote.deliver(13, ("merge", "ok"))
    checks = remote.euntil(("checks", "passed"))
    assert [e for e in remote.entries() if e.get("step") == "checks"][-1]["head"] == sh(remote.origin, "rev-parse", f"refs/heads/{EPIC_BRANCH}")
    assert checks


def test_the_epic_branch_is_pushed_a_second_time_over_the_head_the_first_push_published(remote):
    remote.all_members()
    commit(remote.repo, "first.txt")
    sh(remote.repo, "push", "origin", "master")              # the first merge of the base makes a commit: the first push moves the remote
    members = sh(remote.origin, "rev-parse", f"refs/heads/{EPIC_BRANCH}")
    remote.euntil(("open PR", "ok"))
    first = sh(remote.origin, "rev-parse", f"refs/heads/{EPIC_BRANCH}")
    assert first != members
    assert remote.e() == ("owner yes on merge", None)
    commit(remote.repo, "second.txt")
    sh(remote.repo, "push", "origin", "master")              # the target moves under the open question
    remote.yes()
    assert remote.e() == ("merge base", "ok")
    assert remote.e() == ("push", "ok")
    second = sh(remote.origin, "rev-parse", f"refs/heads/{EPIC_BRANCH}")
    assert second != first and sh(remote.origin, "merge-base", first, second) == first


def test_a_worktree_that_is_not_at_the_head_the_command_checks_are_for_is_changed_and_goes_to_merge_base(tmp_path, monkeypatch, world):  # noqa: F811
    h = EpicHarness(tmp_path, monkeypatch, world, EPIC_REMOTE, PR_FLOW, host=WideHost,
                    text_replace=(("{more}", 'checks_from = "command"\ncheck = "true"\n{more}'),))
    h.all_members()
    assert h.euntil(("push", "ok"))
    h.add_member(14)
    h.deliver(14, ("merge", "ok"))                           # the remote epic head moved on, the worktree did not
    assert h.e() == ("checks", "changed")
    assert h.e() == ("merge base", "ok")


@pytest.mark.parametrize("method", ("squash", "rebase"))
def test_a_successor_waits_for_a_blocker_merged_by_squash_or_rebase_and_starts_after_it(tmp_path, monkeypatch, world, method):  # noqa: F811
    h = EpicHarness(tmp_path, monkeypatch, world, REMOTE, PR_FLOW, host=Squash, text_replace=(("{more}", f'merge_method = "{method}"\n{{more}}'),))
    h.deliver(11, ("open PR", "ok"))
    assert h.step(12)[0] == "blocked"
    assert h.until(11, ("merge", "ok"))[-1] == ("merge", "ok")
    assert h.step(12) == ("branch", "ok")


# ---- the first node, the gates and the lock of the scheme

def test_an_epic_whose_branch_exists_skips_the_first_node(local):
    local.deliver(11, ("merge locally", "ok"))                  # the first member made the epic branch
    assert local.e() == ("merge base", "ok")
    assert not [e for e in local.entries() if e.get("step") == "epic branch" or e.get("started") == "epic branch"]


def test_a_task_added_between_the_facts_and_the_lock_holds_the_delivery(local, monkeypatch):
    local.all_members()
    local.euntil(("checks", "passed"))
    local.e()
    local.yes()
    entered = epics.lock

    def late(engine, number):
        local.add_member(14)
        return entered(engine, number)
    monkeypatch.setattr(epics, "lock", late)
    before = master(local)
    outcome = local.estep()[1]
    assert outcome.decision == Wait("merge locally") and outcome.note == "members_not_ready: waiting for #14"
    assert master(local) == before and not [e for e in local.entries() if e.get("step") == "merge locally"]


def test_the_checks_of_an_epic_wait_while_the_code_host_checks_are_pending(remote, monkeypatch):
    remote.all_members()
    assert remote.euntil(("push", "ok"))
    monkeypatch.setattr(remote.host, "checks", lambda head: "pending")
    assert [remote.e() for _ in range(2)] == [("host checks gate", None)] * 2
    assert not [e for e in remote.entries() if e.get("step") == "checks"]
    monkeypatch.undo()
    assert remote.e() == ("checks", "passed")


def test_a_head_that_moved_after_the_checks_waits_while_the_code_host_checks_are_pending(remote, monkeypatch):
    remote.all_members()
    assert remote.euntil(("open PR", "ok"))
    remote.add_member(14)
    remote.deliver(14, ("merge", "ok"))                      # the head is new and the members are in
    monkeypatch.setattr(remote.host, "checks", lambda head: "pending")
    before = len(remote.entries())
    assert [remote.e() for _ in range(2)] == [("host checks gate", None)] * 2
    assert not [e for e in remote.entries()[before:] if e.get("started") == "checks" or e.get("step") == "checks"]
    monkeypatch.undo()
    assert remote.e() == ("checks", "passed")


def test_a_holding_gate_of_an_epic_writes_no_notice(local):
    local.euntil(("merge base", "ok"))
    assert [local.e() for _ in range(2)] == [("checks gate", None)] * 2
    assert not [e for e in local.entries() if "notice" in e]


def test_the_merge_gate_of_a_task_of_the_epic_writes_no_notice(tmp_path, monkeypatch, world):  # noqa: F811
    local = EpicHarness(tmp_path, monkeypatch, world, EPIC_LOCAL, LOCAL_FLOW, host_raises=True,
                        text_replace=(("{more}", 'merge_without_owner = true\n{more}'),))
    local.member_engine = local.engine                       # the shipped scheme of `task local`, not the old adapter
    local.member_engine.agent.script = {"worker": [("done", {})] * 2, "reviewer": [("go", {})] * 2}
    for number, last in ((11, ("merge locally", "ok")), (13, ("merge gate", None))):      # #12 is earlier: #13 is ready and waits
        assert local.step(number) == ("take task", "ok")
        local.deliver(number, last)
    assert local.step(13) == ("merge gate", None)
    assert not [e for e in local.journal(13).read() if "notice" in e]


@pytest.mark.parametrize("branch_exists", (False, True))
def test_setup_runs_in_the_epic_worktree_before_the_base_is_merged(tmp_path, monkeypatch, world, branch_exists):  # noqa: F811
    h = EpicHarness(tmp_path, monkeypatch, world, EPIC_LOCAL, LOCAL_FLOW, host_raises=True,
                    text_replace=(("{more}", 'setup = "echo x >> ../setup-runs.txt"\n{more}'),))
    if branch_exists:
        h.deliver(11, ("merge locally", "ok"))
    h.euntil(("merge base", "ok"))
    done = [(e["step"], e["result"]) for e in h.entries() if "step" in e]
    assert done == [*([] if branch_exists else [("epic branch", "ok")]), ("setup", "ok"), ("merge base", "ok")]
    folder = Path(h.git.worktree_of(EPIC_BRANCH))
    assert (folder / ".singlepane" / "setup").exists()
    assert (folder.parent / "setup-runs.txt").read_text().split() == ["x"]


# ---- a pull request on another base, a closed epic over an unanswered merge

@pytest.mark.parametrize("when", ("by hand", "after the PR is open", "after the yes"))
def test_a_pr_of_the_epic_on_another_base_is_retargeted_before_it_is_merged(remote, when):
    remote.all_members()
    sh(remote.origin, "branch", "other", "refs/heads/master")
    if when == "by hand":
        remote.euntil(("checks", "passed"))
        remote.host.open_pr(EPIC_BRANCH, "other", "by hand", "")
    else:
        remote.euntil(("open PR", "ok"))
        if when == "after the yes":
            assert remote.e() == ("owner yes on merge", None)
            remote.yes()
        remote.w.prs[EPIC_BRANCH]["base"] = "other"
    other = sh(remote.origin, "rev-parse", "refs/heads/other")
    assert remote.e() == ("retarget", "ok")
    assert remote.w.prs[EPIC_BRANCH]["base"] == "master"
    remote.euntil(("merge", "ok"))
    assert [e for e in remote.entries() if e.get("step") == "merge"][-1]["data"]["target"] == "master"
    assert sh(remote.origin, "rev-parse", "refs/heads/other") == other


@pytest.mark.parametrize("result", ("unchecked", "closed", "refused"))
def test_an_epic_closed_after_a_merge_nobody_vouched_for_still_asks(remote, monkeypatch, result):
    remote.all_members()
    remote.euntil(("open PR", "ok"))
    remote.e()
    remote.yes()
    monkeypatch.setattr(run, "merge_one", lambda ctx, step: run.Done(result, head=ctx.facts.head))
    assert remote.e() == ("merge", result)
    remote.w.states[10] = "closed"
    for _ in range(2):
        decision = remote.estep()[1].decision
        assert isinstance(decision, Ask) and decision.step == "merge"
    assert not [e for e in remote.entries() if "ended" in e]


# ---- the shipped tables

ROAD = {"epic": ["epic branch", "merge base", "push", "checks gate", "host checks gate", "checks", "open PR start", "open PR gate", "open PR",
                 "qa gate", "owner yes on merge", "merge gate", "merge", "tasks status: done", "close tasks", "task status: done", "close task"],
        "epic local": ["epic branch", "merge base", "checks gate", "checks", "qa gate", "owner yes on merge", "merge gate", "checkout gate", "merge locally",
                       "tasks status: done", "close tasks", "task status: done", "close task"]}


def test_the_shipped_epic_schemes_are_complete_disabled_and_pass_the_settings_check():
    loaded = settings.load("demo", _machine_with(None, ""))
    for name, base_from, fetch in (("epic", "remote", True), ("epic local", "local", False)):
        value = lambda key, default=None: loaded.workflow_value("demo", name, key, default)
        assert (value("works_on"), value("starts_from"), value("prefix"), value("base_from"), value("fetch")) == ("epic", "epics", "epic-", base_from, fetch)
        assert loaded.is_scheme("demo", name)
        assert [value(key) for key in ("steps", "limits", "on", "waits", "per", "passes")] == [None] * 6
        scheme = loaded.scheme("demo", name)
        walked, node = [], "epic branch"
        while scheme.nodes[node].kind != "end":      # the road of the usual run, node by node
            walked.append(node)
            edges = scheme.edges_from(node)
            node = next((e.to for e in edges if e.id == f"{node}: next"), None) or next(e.to for e in edges if not e.when)
        assert walked == ROAD[name] and node == "done"
        assert scheme.start == "epic start" and [e.to for e in scheme.edges_from("epic start")] == ["merge base", "epic branch"]
        assert {id: n.max_visits for id, n in scheme.nodes.items() if n.max_visits} == {"merge base": 3, "tasks status: done": 3, "close tasks": 3, "qa": 3, "qa again": 1, "add tasks": 3}
        routes = {e.id: e.to for e in scheme.edges}
        assert routes["checks: changed"] == "merge base" and routes["tasks status: done: partial"] == "tasks status: done"
        assert [scheme.nodes[gate].until for gate in ("checks gate", "merge gate")] == ["!members_not_ready"] * 2
        assert scheme.nodes["setup"].do == "setup"
        merge = "merge" if name == "epic" else "merge locally"
        assert {id: set(n.tags) for id, n in scheme.nodes.items() if n.tags} == {
            "checks": {"pr_checks"}, merge: {"delivers", "final"}, **({"push": {"publishes", "head_made"}} if name == "epic" else {})}
        assert {n.recommended for id, n in scheme.nodes.items() if id.endswith(": round limit")} == {"one more round"}
    assert loaded.scheme("demo", "epic").nodes["open PR gate"].until == "!members_not_ready"
    assert loaded.repository_value("demo", "workflows") == ["task", "pr comments", "pr review", "mention"]
    assert loaded.workflow_value("demo", "epic local", "checks_from") == "command"


def test_the_new_steps_are_in_the_registry_as_tracker_steps():
    assert run.STEPS["tasks status: done"].kind == "tracker" and run.STEPS["close tasks"].kind == "tracker"


# ---- the target of an epic without its own branch (Q9a)

NO_BRANCH_EPIC = (("{more}", '[workflows.epic]\nneeds_epic_branch = false\n'),)


def target_entries(h):
    return [e for e in h.entries() if "target" in e and not {"step", "started", "epic_branch"} & e.keys()]


def test_branchless_epic_target_resolved_and_journalled(tmp_path, monkeypatch, world):  # noqa: F811
    h = EpicHarness(tmp_path, monkeypatch, world, EPIC_REMOTE, PR_FLOW, host=WideHost, text_replace=NO_BRANCH_EPIC)
    journal = h.epic_journal()
    run.journal_target(h.engine, h.epic_ref, journal, journal.read())
    assert [e["target"] for e in target_entries(h)] == ["master"]
    facts = works_on.WORKS_ON["epic"].facts(h.engine, h.epic_ref, h.entries())
    assert facts.target == "master"


def test_journalled_target_kept_when_release_branch_appears(tmp_path, monkeypatch, world):  # noqa: F811
    repo, origin, git = world
    sh(repo, "push", "origin", "master:refs/heads/release-1")
    h = EpicHarness(tmp_path, monkeypatch, world, EPIC_REMOTE, PR_FLOW, host=WideHost,
                    text_replace=NO_BRANCH_EPIC + (('base = "master"', 'base = "release-*"'),))
    journal = h.epic_journal()
    run.journal_target(h.engine, h.epic_ref, journal, journal.read())
    sh(repo, "push", "origin", "master:refs/heads/release-2")
    run.journal_target(h.engine, h.epic_ref, journal, journal.read())
    assert [e["target"] for e in target_entries(h)] == ["release-1"]
    assert works_on.WORKS_ON["epic"].facts(h.engine, h.epic_ref, h.entries()).target == "release-1"


def test_branch_epic_target_unchanged(remote):
    journal = remote.epic_journal()
    assert run.journal_target(remote.engine, remote.epic_ref, journal, journal.read()) == []
    assert target_entries(remote) == []
    assert works_on.WORKS_ON["epic"].facts(remote.engine, remote.epic_ref, []).target == ""
    journal.append({"target": "master", "epic_branch": EPIC_BRANCH, "source": "engine"})
    assert works_on.WORKS_ON["epic"].facts(remote.engine, remote.epic_ref, remote.entries()).target == "master"


def test_branchless_epic_target_journalled_by_the_first_step_only(tmp_path, monkeypatch, world):  # noqa: F811
    h = EpicHarness(tmp_path, monkeypatch, world, EPIC_REMOTE, PR_FLOW, host=WideHost, text_replace=NO_BRANCH_EPIC)
    h.estep()
    assert [e["target"] for e in target_entries(h)] == ["master"]
    h.estep()
    assert [e["target"] for e in target_entries(h)] == ["master"]
