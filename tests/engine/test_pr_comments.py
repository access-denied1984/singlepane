"""`pr comments`: the PRs of our branches (or the user's) are found, and what needs work in their threads is a fact (C6, C13).

The code host, tracker and git are fakes; the journals are real, in a temporary folder.
"""
from vataga import shipped
from pathlib import Path

import pytest

from tests.engine.numbered import Numbered
from tests.engine.pr_comments_trim import trimmed
from tests.engine import schemes
from vataga.engine import refs, run, settings, works_on
from vataga.engine.journal import Journal
from vataga.engine.ports import Comment, Facts, IncompleteRead, Pr, Task, Thread
from vataga.engine.works_on import SOURCES, WORKS_ON

REPOSITORY = "demo"
ME = "me"
BRANCH = "feat/sp-7/x"


def comment(id, author="alice", updated="2026-12-01T10:00:00Z", bot=False, body="fix this"):
    return Comment(id, author, body, updated, bot)


def thread(id, *comments, resolved=False, path="a.py", line=3):
    return Thread(id, path, line, resolved, tuple(comments))


class Host:
    def __init__(self):
        self.prs, self.thread_list, self.calls, self.broken = {}, {}, {"threads": 0, "open_prs": 0}, False

    def me(self): return ME

    def add(self, number, branch=BRANCH, author=ME, state="open", head_repo=REPOSITORY, updated="u1", threads=()):
        self.prs[number] = Pr(number, state, f"h{number}", "main", branch, f"https://pr/{number}", f"PR {number}", author, False,
                              head_repo, updated)
        self.thread_list[number] = list(threads)

    def open_prs(self):
        self.calls["open_prs"] += 1
        return [pr for pr in self.prs.values() if pr.state == "open"]

    def pr(self, number): return self.prs[number]
    def reviews_by(self, number, me): return []

    def threads(self, pr):
        self.calls["threads"] += 1
        if self.broken:
            raise IncompleteRead("page 2 failed")
        return self.thread_list[pr]


class Tracker(Numbered):
    def task(self, number): return Task(number, f"task {number}", "open", "ready", f"https://t/{number}", "")


class Git:
    def branch(self, task): return f"feat/sp-{task.number}/x"
    def commit(self, branch): return "c0"
    def status_outside(self, folder, keep): return []
    def base_ahead(self, branch, base=None, *_): return 0
    def conflict(self, branch): return False


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    machine = tmp_path / "machine.toml"
    machine.write_text("")
    (tmp_path / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.{REPOSITORY}]\nengine = "new"\n')
    return World(tmp_path)


class World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.host, self.state = Host(), tmp_path / "state"
        self.engine_for()

    def engine_for(self, extra=""):
        (self.tmp / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.{REPOSITORY}]\nengine = "new"\n{extra}')
        self.loaded = settings.load(None, machine_file=self.tmp / "machine.toml", shipped=shipped.DIR)
        self.engine = run.Engine(self.loaded, REPOSITORY, Tracker(), self.host, Git(), None, state=self.state)
        return self.engine

    def journal(self, name):
        return Journal(REPOSITORY, name, self.state)

    def start_task(self, number=7, **entry):
        """A task reference with a journal, as the engine leaves one."""
        self.journal(str(number)).append({"started": "worker", "source": "engine", **entry})

    def found(self, workflow="pr comments"):
        return SOURCES["our PRs"].find(self.engine, workflow, None)

    def ref(self, number):
        return refs.parse(self.loaded, f"{REPOSITORY}#pr-{number}")

    def facts(self, number):
        return WORKS_ON["pr"].facts(self.engine, self.ref(number), [])

    def handled(self, number, snapshot, workflow_name="pr-"):
        self.journal(f"{workflow_name}{number}").append(
            {"step": "reply in threads", "result": "ok", "head": "x", "source": "engine", "data": {"gen": 1, "handled": snapshot}})


# ---- the source

def test_a_task_workflow_whose_pr_node_is_replaced_still_has_its_pr_found(world):
    world.engine_for('[repositories.demo.workflows.task.nodes."open PR"]\nkind = "action"\ndo = "open PR"\npasses = ["ok"]\nnext = "owner yes on merge"\ntags = ["mine"]\n')
    world.start_task(7)
    world.host.add(12, BRANCH, author="someone else")
    assert [ref.text() for ref, _ in world.found()] == [f"{REPOSITORY}#pr-12"]


def test_the_version_of_a_found_pr_is_its_update_mark(world):
    world.start_task(7)
    world.host.add(12, updated="2026-12-02T00:00:00Z")
    assert [version for _, version in world.found()] == ["2026-12-02T00:00:00Z|h12"]      # the update mark with the head


def test_a_pr_of_a_branch_no_task_journal_has_is_not_found_in_engine_mode(world):
    world.start_task(7)
    world.host.add(12, "feat/other", author=ME)
    assert world.found() == []


def test_a_closed_pr_and_a_fork_pr_are_not_found(world):
    world.start_task(7)
    world.host.add(12, state="closed")
    world.host.add(13, head_repo="fork/demo")
    assert world.found() == []


def test_a_journal_that_is_not_of_a_task_workflow_does_not_name_a_branch(world):
    world.host.add(12)
    world.journal("pr-12").append({"started": "worker", "branch": BRANCH, "source": "engine"})
    assert world.found() == []


def test_mine_finds_the_open_prs_by_me_and_skips_forks(world):
    world.engine_for(f'pr_comments_on = "mine"\n')
    world.host.add(12, "feat/other", author=ME)
    world.host.add(13, "feat/x", author="bob")
    world.host.add(14, "feat/y", author=ME, head_repo="fork/demo")
    assert [ref.text() for ref, _ in world.found()] == [f"{REPOSITORY}#pr-12"]


def test_the_listing_of_prs_is_one_call(world):
    world.start_task(7)
    for number in range(20, 40):
        world.host.add(number, f"feat/{number}", author="bob")
    world.found()
    assert world.host.calls == {"threads": 0, "open_prs": 1}


# ---- the facts

def test_the_facts_of_a_pr_are_the_prs(world):
    world.host.add(12, threads=[thread("t1", comment("c1"))])
    facts = world.facts(12)
    assert (facts.head, facts.base, facts.pr, facts.closed, facts.title, facts.url, facts.task) == \
        ("h12", "main", 12, False, "PR 12", "https://pr/12", None)
    assert WORKS_ON["pr"].branch(world.engine, facts) == BRANCH


def test_a_closed_or_merged_pr_is_closed(world):
    for state in ("closed", "merged"):
        world.host.add(12, state=state)
        assert world.facts(12).closed


def test_a_comment_by_alice_needs_work(world):
    world.host.add(12, threads=[thread("t1", comment("c1"))])
    facts = world.facts(12)
    assert facts.needs_work == (("t1", "c1", "2026-12-01T10:00:00Z"),)
    assert [t.id for t in facts.threads] == ["t1"]


def test_resolved_threads_are_not_in_the_facts(world):
    world.host.add(12, threads=[thread("t1", comment("c1"), resolved=True), thread("t2", comment("c2"))])
    facts = world.facts(12)
    assert [t.id for t in facts.threads] == ["t2"]
    assert [triple[0] for triple in facts.needs_work] == ["t2"]


def test_a_comment_handled_by_a_reply_in_threads_entry_needs_no_work(world):
    world.host.add(12, threads=[thread("t1", comment("c1"))])
    world.handled(12, {"t1": {"c1": "2026-12-01T10:00:00Z"}})
    assert world.facts(12).needs_work == ()


def test_the_handled_map_of_any_journal_of_a_reference_to_that_pr_counts(world):
    world.host.add(12, threads=[thread("t1", comment("c1"))])
    world.handled(12, {"t1": {"c1": "2026-12-01T10:00:00Z"}}, workflow_name="pr-")
    assert world.facts(12).needs_work == ()
    world.host.add(13, threads=[thread("t1", comment("c1"))])
    world.handled(12, {"t1": {"c1": "2026-12-01T10:00:00Z"}})
    assert world.facts(13).needs_work != ()      # another PR's journal does not count


def test_handled_maps_of_an_earlier_round_still_count_in_a_later_one(world):
    world.host.add(12, threads=[thread("t1", comment("c1"), comment("c2", updated="2026-12-03T10:00:00Z"))])
    world.handled(12, {"t1": {"c1": "2026-12-01T10:00:00Z"}})
    world.journal("pr-12").append({"ended": "done", "again": "", "source": "engine"})
    assert world.facts(12).needs_work == (("t1", "c2", "2026-12-03T10:00:00Z"),)


def test_an_edit_of_an_earlier_comment_after_my_reply_needs_work_again(world):
    mine = comment("c2", ME, "2026-12-01T11:00:00Z")
    world.host.add(12, threads=[thread("t1", comment("c1", updated="2026-12-01T10:00:00Z"), mine)])
    world.handled(12, {"t1": {"c1": "2026-12-01T10:00:00Z"}})
    assert world.facts(12).needs_work == ()
    world.host.add(12, threads=[thread("t1", comment("c1", updated="2026-12-01T12:00:00Z"), mine)])
    assert world.facts(12).needs_work == (("t1", "c1", "2026-12-01T12:00:00Z"),)


def test_a_thread_with_no_handled_whose_last_comment_is_mine_needs_no_work(world):
    mine = comment("c2", ME, "2026-12-01T11:00:00Z")
    world.host.add(12, threads=[thread("t1", comment("c1", updated="2026-12-01T10:00:00Z"), mine)])
    assert world.facts(12).needs_work == ()


def test_a_bot_comment_and_my_own_comment_need_nothing(world):
    world.host.add(12, threads=[thread("t1", comment("c1", "ci[bot]", bot=True)), thread("t2", comment("c2", ME))])
    assert world.facts(12).needs_work == ()


def test_an_incomplete_read_counts_the_pr_as_needing_work(world):
    world.host.add(12, threads=[thread("t1", comment("c1"))])
    world.host.broken = True
    assert works_on.needs_work(world.engine, 12)        # fail closed: something is left to look at


def test_an_incomplete_read_gives_no_facts(world):
    world.host.add(12)
    world.host.broken = True
    with pytest.raises(IncompleteRead):
        world.facts(12)


def test_the_description_has_title_url_and_every_thread_needing_work(world):
    world.host.add(12, threads=[thread("t1", comment("c1", body="rename x"), path="a.py", line=3), thread("t2", comment("c2", ME))])
    facts = world.facts(12)
    text = WORKS_ON["pr"].describe(world.engine, facts)
    assert "PR 12" in text and "https://pr/12" in text and "a.py" in text and "3" in text and "rename x" in text and "t1" in text
    assert "t2" not in text


# ---- the workflow

def test_a_comment_from_a_bot_or_me_starts_no_round(world):
    world.host.add(12, threads=[thread("t1", comment("c1", "ci[bot]", bot=True), comment("c2", ME))])
    assert not world.facts(12).needs_work       # `starts_when = needs_work`: falsy, so no round starts


def test_the_shipped_workflow_is_a_pr_workflow_with_its_prefix(world):
    assert world.loaded.workflow_value(REPOSITORY, "pr comments", "prefix") == "pr-"
    assert world.loaded.workflow_value(REPOSITORY, "pr comments", "works_on") == "pr"
    assert world.loaded.workflow_value(REPOSITORY, "pr comments", "starts_from") == "our PRs"
    assert world.loaded.workflow_value(REPOSITORY, "pr comments", "id_pattern") == "[0-9]+"


# ---- polling cost

def test_threads_are_not_read_again_inside_the_quiet_poll_interval(tmp_path, monkeypatch):
    from tests.engine import test_daemon as td
    machine = td.Machine(tmp_path, "[repository_defaults]\nworkflows = [\"task\", \"pr comments\"]\n[queue]\nparallel = 1\n[daemon]\npoll_interval = 60\nquiet_poll_interval = 300\nsafety_interval = 100000000\n")
    world = Host()
    world.add(12, threads=[thread("t1", comment("c1"))])
    machine.host = world
    machine.by_ref = lambda engine, ref: td.Outcome(td.Wait("x"))
    machine.tracker.add(7, status="ready")
    Journal(td.REPOSITORY, "7", machine.state).append({"started": "worker", "source": "engine"})
    found = machine.daemon()
    found.tick()
    seen = world.calls["threads"]
    for _ in range(4):                      # four polls in 240 s, the PR's `updated` is the same
        machine.time += 60
        found.tick()
    assert world.calls["threads"] == seen
    world.prs[12] = Pr(12, "open", "h12", "main", BRANCH, "https://pr/12", "PR 12", ME, False, REPOSITORY, "u2")
    machine.time += 60
    found.tick()
    assert world.calls["threads"] > seen


# ---- the shipped workflow, run by the engine

import subprocess

from vataga.engine import inbox, providers
from vataga.engine.agent import FINISHED, RUNNING, UNKNOWN
from vataga.engine.decisions import Ask, End, Step, Wait
from vataga.engine.ports import RemoteMoved

PR = 12


class Crash(BaseException):
    """The engine process dies here."""


class Flow:
    """One PR of ours with comment threads: the remote branch, the local worktree, the code host's comments and a scripted agent."""

    def __init__(self, tmp_path, extra=""):
        self.tmp, self.state = tmp_path, tmp_path / "state"
        self.remote, self.local, self.pr_state = "r0", "r0", "open"
        self.clock, self.threads = 0, {}
        self.posted, self.cleanups, self.crash_after_replies, self.commits, self.after_reply = [], 0, None, 0, None
        self.worktrees = []
        self.script, self.running, self.started, self.waiting, self.done = {}, 0, [], {}, {}
        (tmp_path / "machine.toml").write_text("")
        self.configure(extra)

    def configure(self, extra=""):
        (self.tmp / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.{REPOSITORY}]\nengine = "new"\n{extra}')
        self.loaded = settings.load(None, machine_file=self.tmp / "machine.toml", shipped=shipped.DIR)
        self.engine = run.Engine(self.loaded, REPOSITORY, Tracker(), FlowHost(self), FlowGit(self), FlowAgent(self), state=self.state,
                                 choose=lambda role, loaded, now: providers.Pick("claude:sonnet"))
        self.ref = refs.parse(self.loaded, f"{REPOSITORY}#pr-{PR}")
        return self

    def stamp(self):
        self.clock += 1
        return f"2026-12-01T10:{self.clock // 60:02d}:{self.clock % 60:02d}Z"

    def say(self, thread, author="alice", body="please fix", id=None, bot=False):
        self.threads.setdefault(thread, [])
        comment_id = id or f"{thread}-c{len(self.threads[thread]) + 1}"
        self.threads[thread] = [c for c in self.threads[thread] if c.id != comment_id] + [Comment(comment_id, author, body, self.stamp(), bot)]
        return comment_id

    def journal(self, name=f"pr-{PR}"):
        return Journal(REPOSITORY, name, self.state)

    def entries(self):
        return self.journal().read()

    def steps(self, result=None):
        return [e["step"] for e in self.entries() if "step" in e and (result is None or e.get("result") == result)]

    def step(self):
        return run.step(self.engine, self.ref)

    def drive(self, limit=60):
        """Step until the decision is not a step: the last outcome."""
        for _ in range(limit):
            outcome = self.step()
            if not isinstance(outcome.decision, Step):
                return outcome
        raise AssertionError("the workflow did not settle")

    def start_role(self, role, limit=10):
        """Step until `role` has been started."""
        for _ in range(limit):
            self.step()
            if any(e.get("started") == role and "handle" in e for e in self.entries()):
                return
        raise AssertionError(f"{role} never started")

    def answer(self, option="yes"):
        return inbox.answer(self.engine, self.ref, option)

    def answer_only(self, option="yes"):
        """The owner's answer is recorded; no step runs after it."""
        inbox.answer_qid(self.engine, inbox.qid_of(self.ref.text(), self.entries()), option)

    def asked(self):
        found = inbox.find(self.engine, self.ref)
        return found.step if found else None

    def say_yes_until_settled(self):
        """Answer every question with yes until the workflow ends; the steps it asked."""
        asked = []
        for _ in range(8):
            outcome = self.drive()
            if isinstance(outcome.decision, End):
                return asked, outcome
            asked.append(self.asked())
            self.answer("yes")
        raise AssertionError("never ended")


class FlowHost(Host):
    def __init__(self, flow):
        super().__init__()
        self.f = flow

    def pr(self, number):
        return Pr(number, self.f.pr_state, self.f.remote, "main", BRANCH, f"https://pr/{number}", f"PR {number}", ME, False, REPOSITORY, "u")

    def pr_for_branch(self, branch): return self.pr(PR)
    def branch_head(self, branch): return self.f.remote
    def checks(self, head): return "passed"
    def open_prs(self): return [self.pr(PR)]

    def threads(self, pr):
        return [thread(id, *comments) for id, comments in self.f.threads.items()]

    def reply(self, pr, thread_id, body, marker):
        for c in self.f.threads.get(thread_id, []):
            if c.author == ME and marker in c.body:
                return c.id
        if self.f.crash_after_replies is not None and len(self.f.posted) >= self.f.crash_after_replies:
            raise Crash()
        self.f.posted.append((thread_id, body))
        comment = self.f.say(thread_id, ME, body)
        if self.f.after_reply:
            self.f.after_reply()
        return comment


class FlowGit(Git):
    def __init__(self, flow):
        self.f = flow

    def commit(self, branch): return self.f.local
    def outgoing(self, folder, expected): return [BRANCH]
    def merge_base(self, folder, base=None, *_): return "merged"

    def worktree(self, branch, folder, start, **_):
        self.f.worktrees.append((branch, folder, start))
        path = self.f.tmp / "wt"
        if not path.exists():
            subprocess.run(["git", "init", "-q", str(path)], check=True)
        return str(path)

    def remove(self, branch, folder): self.f.cleanups += 1

    def push(self, folder, expected):
        if self.f.remote != expected and self.f.remote != self.f.local:
            raise RemoteMoved("moved")
        self.f.remote = self.f.local
        return True


class FlowAgent:
    """Roles answer from a script: `{role: [verdict, data | function(flow)]}`; a fixer or a worker leaves a commit behind."""

    def __init__(self, flow):
        self.f = flow

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        verdict, data = self.f.script[role].pop(0)
        data = data(self.f) if callable(data) else data
        if role in ("fixer", "worker") and verdict == "done":
            self.f.commits += 1
            self.f.local = f"c{self.f.commits}"
        self.f.started.append({"role": role, "prompt": prompt, "handle": handle})
        self.f.done[handle] = {"verdict": verdict, "data": data, "session": f"s-{handle}"}
        self.f.waiting[handle] = self.f.running
        return handle

    def poll(self, handle):
        if handle not in self.f.waiting:
            return UNKNOWN
        if self.f.waiting[handle] > 0:
            self.f.waiting[handle] -= 1
            return RUNNING
        return FINISHED

    def result(self, handle): return self.f.done[handle]

# The scheme of the repository's layer: the shipped one with nodes disabled (a layer changes one leaf, `disabled = true` removes an entry of a lower layer).
REPO = 'repositories.demo.'
WORKER_ONLY = trimmed(["pr branch", "worker", "reply in threads"], prefix=REPO, extra=(     # a worker in place of the fixer: the snapshot is taken by the first node under per.threads
    f'[{REPO}workflows."pr comments".nodes."pr branch"]\nnext = "worker"\n'
    f'[{REPO}workflows."pr comments".nodes.worker]\nkind = "role"\nrole = "worker"\nper = ["threads"]\nnext = "reply in threads"\n'
    f'[{REPO}workflows."pr comments".nodes."reply in threads"]\nnext = "done"\n'))
ASK_ON_REPLY_REMOVED = trimmed(drop=["owner yes on reply"], prefix=REPO,
                               extra=f'[{REPO}workflows."pr comments".nodes.push]\nnext = "reply in threads"\n')
BOTH_ASKS_REMOVED = trimmed(drop=["owner yes on reply", "owner yes on push"], prefix=REPO, extra=(
    f'[{REPO}workflows."pr comments".nodes.checks]\nnext = "push"\n[{REPO}workflows."pr comments".nodes.push]\nnext = "reply in threads"\n'))


def needing(flow):
    """The threads whose last comment is not mine: what a fixer started now has to answer."""
    return [id for id, comments in flow.threads.items() if comments[-1].author != ME]


def answers(*roles_data):
    def make(flow):
        return {"summary": "did it", "replies": {id: f"fixed {id}" for id in needing(flow)}}
    return make


@pytest.fixture
def flow(tmp_path):
    found = Flow(tmp_path)
    found.script = {"fixer": [("done", answers())] * 4, "reviewer": [("go", {})] * 4}
    return found


def test_one_comment_runs_every_step_once_and_replies_after_two_yes(flow):
    flow.say("t1")
    asked, outcome = flow.say_yes_until_settled()
    assert asked == ["owner yes on push", "owner yes on reply"]
    assert flow.steps() == ["pr branch", "merge base", "fixer", "reviewer", "checks", "owner yes on push", "push",
                            "owner yes on reply", "reply in threads", "cleanup"]
    replies = [e for e in flow.entries() if "replied" in e]
    assert [(e["replied"], e["source"]) for e in replies] == [("t1", "engine")]
    assert flow.posted[0][1].split("\n")[0] == "fixed t1" and "(commit c1)" in flow.posted[0][1]
    assert flow.remote == "c1" and outcome.decision == End("done")
    handled = next(e for e in flow.entries() if e.get("step") == "reply in threads")["data"]["handled"]
    assert handled == {"t1": {"t1-c1": flow.threads["t1"][0].updated}}
    assert flow.cleanups == 1


def test_the_question_before_the_push_shows_the_summary_the_replies_and_whether_checks_ran(flow):
    flow.say("t1")
    flow.drive()
    text = inbox.find(flow.engine, flow.ref).output
    assert "did it" in text and "fixed t1" in text and "checks" in text and "none" in text


def test_nothing_is_written_before_its_ask_step(flow):
    flow.say("t1")
    flow.drive()
    assert flow.remote == "r0" and flow.posted == []
    flow.answer("yes")
    flow.drive()
    assert flow.remote == "c1" and flow.posted == []


def test_a_comment_that_arrives_before_the_result_sends_the_round_back_to_the_fixer_and_posts_nothing(flow):
    flow.running = 1
    flow.script["fixer"].append(("done", answers()))
    flow.say("t1")
    flow.start_role("fixer")                            # the fixer runs; its snapshot is t1 only
    flow.say("t2")
    flow.waiting = dict.fromkeys(flow.waiting, 0)     # the result is ready
    flow.drive()                                        # the result arrives: the round goes back to the fixer
    fixers = [e for e in flow.entries() if e.get("started") == "fixer" and "handle" in e]
    assert len(fixers) == 2 and flow.posted == []
    assert fixers[0]["snapshot"] == {"t1": {"t1-c1": flow.threads["t1"][0].updated}}
    assert sorted(fixers[1]["snapshot"]) == ["t1", "t2"]


def test_a_comment_that_arrives_before_the_result_acts_the_same_for_a_worker_in_place_of_the_fixer(tmp_path):
    flow = Flow(tmp_path, WORKER_ONLY)
    flow.script = {"worker": [("done", answers()), ("done", answers())]}
    flow.running = 1
    flow.say("t1")
    flow.start_role("worker")
    flow.say("t2")
    flow.waiting = dict.fromkeys(flow.waiting, 0)     # the result is ready
    flow.drive()
    assert flow.posted == []
    assert [e["started"] for e in flow.entries() if e.get("started") == "worker" and "handle" in e] == ["worker", "worker"]


def settle_to_replies(flow):
    """Run the workflow to the question before the replies, answering the one before the push."""
    flow.drive()
    flow.answer("yes")
    flow.drive()
    assert flow.asked() == "owner yes on reply"


def test_a_crash_after_the_first_of_two_replies_resumes_with_the_second_in_the_same_generation(flow):
    flow.say("t1")
    flow.say("t2")
    settle_to_replies(flow)
    flow.crash_after_replies = 1
    flow.answer.__self__                                    # (the answer below runs the first step of the replies)
    with pytest.raises(Crash):
        flow.answer("yes")
        flow.drive()
    assert [thread for thread, _ in flow.posted] == ["t1"]
    flow.crash_after_replies = None
    flow.drive()
    assert [thread for thread, _ in flow.posted] == ["t1", "t2"]
    gens = {e["gen"] for e in flow.entries() if "replied" in e}
    assert len(gens) == 1


def test_a_comment_on_a_replied_thread_before_recovery_starts_a_new_generation_without_a_second_reply_to_the_first(flow):
    flow.script["fixer"].append(("done", answers()))
    flow.say("t1")
    flow.say("t2")
    settle_to_replies(flow)
    flow.crash_after_replies = 1
    with pytest.raises(Crash):
        flow.answer("yes")
        flow.drive()
    flow.crash_after_replies = None
    flow.say("t1", body="and this")                         # the replied thread gets a new comment before recovery
    flow.drive()
    assert flow.asked() == "owner yes on push"              # back to the fixer: the new generation asks again
    first = [thread for thread, _ in flow.posted]
    assert first == ["t1"]
    flow.answer("yes")
    flow.drive()
    flow.answer("yes")
    outcome = flow.drive()
    assert sorted(thread for thread, _ in flow.posted) == ["t1", "t1", "t2"]
    assert isinstance(outcome.decision, End)
    handled = [e for e in flow.entries() if e.get("step") == "reply in threads"][-1]["data"]["handled"]
    assert sorted(handled) == ["t1", "t2"]
    assert len({e["gen"] for e in flow.entries() if "replied" in e}) == 2


def test_the_head_moving_before_the_replies_makes_them_stale_and_goes_back_to_the_fixer(flow):
    flow.script["fixer"].append(("done", answers()))
    flow.say("t1")
    settle_to_replies(flow)
    flow.answer_only("yes")
    flow.remote = "other"                                   # someone pushed to the branch after the yes
    flow.step()
    assert flow.steps("stale") == ["reply in threads"] and flow.posted == []
    flow.drive()                                            # back to the fixer: a new generation is asked again
    assert flow.asked() == "owner yes on push" and flow.posted == []


def test_with_the_ask_removed_a_head_change_just_before_the_reply_is_stale(tmp_path):
    flow = Flow(tmp_path, ASK_ON_REPLY_REMOVED)
    flow.script = {"fixer": [("done", answers())] * 3, "reviewer": [("go", {})] * 3}
    flow.say("t1")
    flow.drive()
    flow.answer_only("yes")
    for _ in range(4):
        flow.step()
        if "push" in flow.steps("ok"):
            break
    flow.remote = "other"
    flow.step()
    assert flow.steps("stale") == ["reply in threads"] and flow.posted == []


def test_a_pr_closed_before_a_reply_ends_with_nothing_posted(flow):
    flow.say("t1")
    settle_to_replies(flow)
    flow.pr_state = "closed"
    flow.answer("yes")
    outcome = flow.drive()
    assert isinstance(outcome.decision, End) and flow.posted == []


def test_an_edit_while_the_push_question_waits_makes_an_answer_to_it_stale(flow):
    flow.say("t1", id="c1")
    flow.drive()
    flow.say("t1", id="c1", body="edited")
    from vataga.engine.inbox import AnswerError
    with pytest.raises(AnswerError, match="stale: threads changed"):
        inbox.answer(flow.engine, flow.ref, "yes")
    assert flow.remote == "r0"


def test_a_new_comment_while_the_push_question_waits_goes_back_to_the_fixer(flow):
    flow.script["fixer"].append(("done", answers()))
    flow.say("t1")
    flow.drive()
    flow.say("t2")
    flow.drive()
    assert sum(1 for e in flow.entries() if e.get("started") == "fixer" and "handle" in e) == 2
    assert flow.posted == []


def test_the_engines_own_reply_starts_no_round_and_a_later_comment_starts_one(flow):
    flow.script["fixer"].append(("done", answers()))
    flow.say("t1")
    asked, outcome = flow.say_yes_until_settled()
    assert isinstance(outcome.decision, End)
    assert flow.step().decision == End("done")              # my reply, posted by the engine, needs no work
    assert sum(1 for e in flow.entries() if e.get("started") == "fixer" and "handle" in e) == 1
    flow.say("t1", body="one more thing")
    assert flow.drive().decision == Wait("owner yes on push")
    assert sum(1 for e in flow.entries() if e.get("started") == "fixer" and "handle" in e) == 2


def test_a_comment_edited_after_the_snapshot_and_before_the_end_starts_the_next_round(flow):
    flow.say("t1", id="c1")
    settle_to_replies(flow)
    flow.after_reply = lambda: flow.say("t1", id="c1", body="edited")      # edited while the last reply is posted, before `ended`
    flow.answer("yes")
    assert isinstance(flow.drive().decision, End)
    assert [e.get("ended") for e in flow.entries() if "ended" in e] == ["done"]
    flow.drive()                                                           # the edit is unseen work: the next round starts
    assert sum(1 for e in flow.entries() if e.get("started") == "fixer" and "handle" in e) == 2


def test_both_ask_steps_removed_the_workflow_runs_without_a_question(tmp_path):
    flow = Flow(tmp_path, BOTH_ASKS_REMOVED)
    flow.script = {"fixer": [("done", answers())], "reviewer": [("go", {})]}
    flow.say("t1")
    outcome = flow.drive()
    assert isinstance(outcome.decision, End) and flow.remote == "c1" and len(flow.posted) == 1
    assert not [e for e in flow.entries() if "asked" in e]


def test_a_worker_in_place_of_the_fixer_replies_and_records_handled_the_same_way(tmp_path):
    flow = Flow(tmp_path, WORKER_ONLY)
    flow.script = {"worker": [("done", answers())]}
    flow.say("t1")
    outcome = flow.drive()
    assert isinstance(outcome.decision, End) and len(flow.posted) == 1
    done = next(e for e in flow.entries() if e.get("step") == "reply in threads")
    assert list(done["data"]["handled"]) == ["t1"]


def test_replies_to_threads_outside_the_snapshot_are_dropped_and_listed(flow):
    flow.script["fixer"] = [("done", lambda f: {"summary": "x", "replies": {"t1": "ok", "elsewhere": "hm"}})]
    flow.say("t1")
    flow.drive()
    data = next(e for e in flow.entries() if e.get("step") == "fixer")["data"]
    assert data["replies"] == {"t1": "ok"} and data["dropped"] == ["elsewhere"]


# ---- the merge of the task workflow waits for the threads

def merge_world(tmp_path, extra="", threads=(), top=""):
    from tests.engine import test_run as tr
    (tmp_path / "machine.toml").write_text("")
    (tmp_path / "engine.toml").write_text(
        f'[skills]\nadapter = "none"\n{top}[repositories.{REPOSITORY}]\npath = "/x"\nmerge_without_owner = true\n{extra}')
    world, agent, engine = tr.build(tmp_path, tr.SCRIPT)
    engine.loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    world.threads = list(threads)
    return tr, world, engine


def handled_in(tmp_path, name, snapshot):
    Journal(REPOSITORY, name, tmp_path / "state").append(
        {"step": "reply in threads", "result": "ok", "head": "x", "source": "engine", "data": {"gen": 1, "handled": snapshot}})


def test_the_merge_waits_for_a_comment_until_a_pr_comments_journal_handled_it(tmp_path):
    tr, world, engine = merge_world(tmp_path, threads=[thread("t1", comment("c1"))])
    last = tr.drive(engine, 30)[-1]
    assert last.decision == Wait("merge gate") and world.merges == 0
    handled_in(tmp_path, "pr-12", {"t1": {"c1": "2026-12-01T10:00:00Z"}})
    tr.drive(engine, 5)
    assert world.merges == 1


def test_the_merge_goes_when_merge_waits_for_threads_is_off(tmp_path):
    tr, world, engine = merge_world(tmp_path, "merge_waits_for_threads = false\n", threads=[thread("t1", comment("c1"))])
    tr.drive(engine, 30)
    assert world.merges == 1


def test_a_flip_of_merge_waits_for_threads_frees_a_task_already_at_the_gate_without_a_repin(tmp_path):
    tr, world, engine = merge_world(tmp_path, threads=[thread("t1", comment("c1"))])
    assert tr.drive(engine, 30)[-1].decision == Wait("merge gate") and world.merges == 0
    (tmp_path / "engine.toml").write_text((tmp_path / "engine.toml").read_text() + "merge_waits_for_threads = false\n")
    engine.loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    tr.drive(engine, 5)
    assert world.merges == 1
    assert len({e["scheme"]["digest"] for e in tr.journal(tmp_path).read() if "scheme" in e}) == 1      # the pin did not change


def test_a_flip_of_merge_without_owner_passes_the_ask_of_a_task_already_at_it_without_a_repin(tmp_path):
    tr, world, engine = merge_world(tmp_path)
    (tmp_path / "engine.toml").write_text((tmp_path / "engine.toml").read_text().replace("merge_without_owner = true", "merge_without_owner = false"))
    engine.loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    assert tr.drive(engine, 30)[-1].decision == Wait("owner yes on merge") and world.merges == 0
    (tmp_path / "engine.toml").write_text((tmp_path / "engine.toml").read_text().replace("merge_without_owner = false", "merge_without_owner = true"))
    engine.loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    tr.drive(engine, 5)
    assert world.merges == 1
    assert len({e["scheme"]["digest"] for e in tr.journal(tmp_path).read() if "scheme" in e}) == 1


def test_the_journal_of_a_new_task_starts_with_its_workflow_and_its_scheme(tmp_path):
    tr, world, engine = merge_world(tmp_path)
    tr.drive(engine, 2)
    first = tr.journal(tmp_path).read()[:2]
    assert first[0]["workflow"] == "task" and "step" not in first[0] and set(first[1]) >= {"scheme"} and first[1]["scheme"]["name"] == "task"


def test_a_users_own_reply_in_the_thread_lets_the_merge_go_with_no_workflow_for_threads(tmp_path):
    mine = comment("c2", ME, "2026-12-01T11:00:00Z")
    tr, world, engine = merge_world(tmp_path, top='[repository_defaults]\nworkflows = ["task"]\n', threads=[thread("t1", comment("c1"), mine)])
    tr.drive(engine, 30)
    assert world.merges == 1


def test_a_new_comment_after_the_handled_snapshot_then_my_manual_reply_leaves_no_work(tmp_path):
    handled_in(tmp_path, "pr-12", {"t1": {"c1": "2026-12-01T10:00:00Z"}})
    late = comment("c2", updated="2026-12-02T10:00:00Z")
    tr, world, engine = merge_world(tmp_path, threads=[thread("t1", comment("c1"), late)])
    assert tr.drive(engine, 30)[-1].decision == Wait("merge gate")
    world.threads = [thread("t1", comment("c1"), late, comment("c3", ME, "2026-12-03T10:00:00Z"))]
    tr.drive(engine, 5)
    assert world.merges == 1


def test_a_renamed_workflow_that_works_on_a_pr_is_found_by_the_merge_gate(tmp_path):
    extra = schemes.minimal("my fixes", prefix="fix-", id_pattern="[0-9]+", works_on="pr", starts_from="our PRs")
    handled_in(tmp_path, "fix-12", {"t1": {"c1": "2026-12-01T10:00:00Z"}})
    tr, world, engine = merge_world(tmp_path, threads=[thread("t1", comment("c1"))])
    (tmp_path / "engine.toml").write_text((tmp_path / "engine.toml").read_text() + "\n" + extra)
    engine.loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    tr.drive(engine, 30)
    assert world.merges == 1


def test_pr_branch_asks_for_the_worktree_of_the_prs_branch_in_the_workflows_folder(flow):
    flow.say("t1")
    flow.step()
    assert flow.steps() == ["pr branch"] and flow.worktrees == [(BRANCH, "pr-12", "origin/main")]


# ---- the shipped scheme: the snapshot of the comments is taken by the first node under per.threads, a role

def test_the_shipped_scheme_is_a_scheme_whose_first_node_under_threads_is_the_fixer_role():
    loaded = settings.load(None, machine_file=Path("/nonexistent/machine.toml"), shipped=shipped.DIR)
    assert loaded.is_scheme(None, "pr comments") and loaded.value("workflows.pr comments.start") == "pr branch"
    scheme = loaded.scheme(None, "pr comments")
    first, walked = "pr branch", []
    while "threads" not in scheme.nodes[first].per:         # the first node of the walk from the start that is listed under threads
        walked.append(first)
        first = next(e.to for e in scheme.edges_from(first) if e.id == f"{first}: next")
    assert (first, scheme.nodes[first].kind, walked) == ("fixer", "role", ["pr branch", "merge base"])
    assert sorted(n for n, node in scheme.nodes.items() if "commit" in node.per) == ["checks", "owner yes on push", "reviewer"]
    assert (loaded.value("workflows.pr comments.again_when"), loaded.value("workflows.pr comments.starts_when")) == ("threads", "needs_work")
    assert loaded.value("workflows.pr comments.steps") is None


def test_the_flow_replies_so_the_fixer_takes_the_snapshot_and_the_reviewer_takes_none(flow):
    assert flow.engine.loaded.is_scheme(REPOSITORY, "pr comments") and run.workflow_of(flow.engine, flow.ref).replies()
    flow.say("t1")
    flow.drive()
    started = {e["started"]: e for e in flow.entries() if "handle" in e and "started" in e}
    assert started["fixer"]["snapshot"] == {"t1": {"t1-c1": flow.threads["t1"][0].updated}} and not started["reviewer"].get("snapshot")


def test_an_unchanged_world_takes_every_step_exactly_once(flow):
    flow.say("t1")
    asked, outcome = flow.say_yes_until_settled()
    taken = [e["step"] for e in flow.entries() if "step" in e]
    assert taken == ["pr branch", "merge base", "fixer", "reviewer", "checks", "owner yes on push", "push",
                     "owner yes on reply", "reply in threads", "cleanup"]
    assert isinstance(outcome.decision, End) and asked == ["owner yes on push", "owner yes on reply"]


def test_unseen_is_true_for_a_comment_no_run_of_a_role_in_the_round_was_shown():
    from vataga.engine import journal_facts  # noqa: F401  (registers the facts)
    from vataga.engine.fact_registry import fact
    from vataga.engine.replay import Replay
    scheme = settings.load(None, machine_file=Path("/nonexistent/machine.toml"), shipped=shipped.DIR).scheme(None, "pr comments")
    facts = Facts(None, None, "main", None, "none", False, needs_work=(("t1", "c1", "u1"),))
    unseen = lambda entries: fact("unseen").read(Replay(scheme, entries, None), facts=facts)
    assert unseen([]) is True
    assert unseen([{"started": "fixer", "snapshot": {"t1": {"c1": "u1"}}}]) is False
    assert unseen([{"started": "fixer", "snapshot": {"t1": {"c1": "u0"}}}]) is True      # the comment was edited after the snapshot
