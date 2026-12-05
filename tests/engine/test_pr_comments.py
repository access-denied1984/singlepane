"""`pr comments`: the PRs of our branches (or the user's) are found, and what needs work in their threads is a fact (C6, C13).

The code host, tracker and git are fakes; the journals are real, in a temporary folder.
"""
from pathlib import Path

import pytest

from singlepane.engine import refs, run, settings, works_on
from singlepane.engine.journal import Journal
from singlepane.engine.ports import Comment, Facts, IncompleteRead, Pr, Task, Thread
from singlepane.engine.works_on import SOURCES, WORKS_ON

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


class Tracker:
    def task(self, number): return Task(number, f"task {number}", "open", "ready", f"https://t/{number}", "")


class Git:
    def branch(self, task): return f"feat/sp-{task.number}/x"
    def commit(self, branch): return "c0"
    def base_ahead(self, branch, base=None): return 0
    def conflict(self, branch): return False


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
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
        self.loaded = settings.load(None, machine_file=self.tmp / "machine.toml")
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

def test_a_task_workflow_whose_pr_step_is_renamed_still_has_its_pr_found(world):
    world.engine_for('[repositories.demo.workflows.task]\nsteps = ["worker"]\n')
    world.start_task(7)
    world.host.add(12, BRANCH, author="someone else")
    assert [ref.text() for ref, _ in world.found()] == [f"{REPOSITORY}#pr-12"]


def test_the_version_of_a_found_pr_is_its_update_mark(world):
    world.start_task(7)
    world.host.add(12, updated="2026-12-02T00:00:00Z")
    assert [version for _, version in world.found()] == ["2026-12-02T00:00:00Z"]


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
    assert not world.facts(12).needs_work       # `starts_when = needs_work`: falsy, so decide starts no round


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
