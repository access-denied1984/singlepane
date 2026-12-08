"""Queue entries are typed and a tracker names its epics by id (ports.py C1; works_on.py, epics.py, run.py, guard.py, adapters/github.py).

A fake tracker that keeps one world: the queue `[task 12, epic "20", task 5]`, an epic "20" of #11 and #13, and an epic "E-7" of #11, #12, #13.
"""
import json
from dataclasses import dataclass, field, replace

import pytest

from singlepane.engine import guard, ports, queue_tree, refs, run, works_on
from singlepane.engine.decisions import Step
from singlepane.engine.ports import Epic, QueueEntry, Task, subject_id
from singlepane.engine.refs import Ref
from singlepane.engine.settings import SettingsError
from tests.engine.numbered import read_queue
from tests.engine import test_epic_branch as eb
from tests.engine import test_github_adapter as gh
from tests.engine.test_epic_branch import Harness, Host, LOCAL_FLOW, Outside, shipped
from tests.engine.test_git_adapter import commit, run as sh, world  # noqa: F401  (fixture)
from tests.engine.test_refs import loaded_with


# ---- a tracker with a mixed queue

class Mixed:
    """Queue `[task 12, epic "20", task 5]`; the epic "20" holds #11 and #13; task 12 is blocked by task 5."""
    blocked = {12: [5]}
    members = {"20": [11, 13]}

    def task(self, number):
        return Task(number, f"task {number}", "open", "queue")

    def epic(self, id):
        return Epic(id, f"epic {id}", "open", "queue")

    def queue(self):
        return [QueueEntry("task", task=self.task(12)), QueueEntry("epic", epic=self.epic("20")), QueueEntry("task", task=self.task(5))]

    def blockers(self, number):
        return self.blocked.get(number, [])

    def epic_tasks(self, id):
        return self.members.get(id, [])

    def epic_members(self, id):
        return [self.task(n) for n in self.members.get(id, [])]


def test_the_queue_fills_plain_slots_in_dependency_order_and_expands_the_epic_in_place():
    numbers, epics = queue_tree.ordered(read_queue(Mixed()).tree)
    assert numbers == [5, 11, 13, 12]
    assert epics == {"20": [11, 13]}


def test_an_epic_member_already_placed_is_not_repeated():
    class Twice(Mixed):
        members = {"20": [11, 5]}
    numbers, _ = queue_tree.ordered(read_queue(Twice()).tree)
    assert numbers == [5, 11, 12]


# ---- ids in references

EPIC_IDS = ("workflows.epic.prefix", "epic-"), ("workflows.epic.id_pattern", "[A-Za-z0-9][A-Za-z0-9_-]*"), ("workflows.epic.steps", ["epic branch"])


def test_a_reference_with_a_wider_id_round_trips_through_its_text_and_journal_name():
    loaded = loaded_with(*EPIC_IDS)
    ref = refs.parse(loaded, "o/r#epic-E-7")
    assert ref == Ref("o/r", "epic", "E-7", "epic-")
    assert ref.text() == "o/r#epic-E-7" and ref.name() == "epic-E-7"
    assert refs.of_name(loaded, "o/r", ref.name()) == ref


@pytest.mark.parametrize("pattern", ["[A-Za-z0-9/]+", ".+", "[a-z]+/[a-z]+", "[.a-z]+", r"\.\.[a-z]*", "[a-z0-9./-]+"])
def test_an_id_pattern_that_can_match_a_slash_or_start_with_a_dot_is_refused(pattern):
    with pytest.raises(SettingsError):
        refs.prefixes(loaded_with(("workflows.epic.prefix", "epic-"), ("workflows.epic.id_pattern", pattern), ("workflows.epic.steps", ["a"])), "o/r")


def test_the_shipped_patterns_are_accepted():
    refs.prefixes(loaded_with(*EPIC_IDS), "o/r")


# ---- an epic by id through the engine

class IdTracker:
    """An epic "E-7" of the tasks #11, #12 (blocked by #11) and #13; every write is kept in `w.calls`."""

    def __init__(self, w):
        self.w = w
        self.statuses = {"queue": "queue", "done": "done"}

    def task(self, number):
        return Task(number, f"task {number}", self.w.states[number], "queue", f"https://t/{number}", "body")

    def epic(self, id):
        assert id == "E-7", id
        return Epic(id, "epic seven", self.w.states["E-7"], "queue", "https://t/E-7", "the epic body text")

    def queue(self):
        return [QueueEntry("epic", epic=self.epic("E-7"))]

    def blockers(self, number):
        return [b for b in self.w.blockers.get(number, []) if self.w.states[b] == "open"]

    def epic_tasks(self, id):
        return [n for n, e in self.w.epic_of.items() if e == id]

    def epic_members(self, id):
        return [self.task(n) for n in self.epic_tasks(id)]

    def epic_of(self, number):
        return self.w.epic_of.get(number)

    def mentions(self, me, since):
        return []

    def closing_reference(self, number):
        return f"Closes #{number}"

    def set_status(self, number, event):
        self.w.calls.append(("set_status", number, event))
        return True

    def close(self, number, reason):
        self.w.calls.append(("close", number, reason))
        self.w.states[number] = "closed"
        return True

    def set_epic_status(self, id, event):
        self.w.calls.append(("set_epic_status", id, event))
        return True

    def close_epic(self, id, reason):
        self.w.calls.append(("close_epic", id, reason))
        self.w.states[id] = "closed"
        return True


@dataclass
class IdWorld(Outside):
    states: dict = field(default_factory=lambda: {"E-7": "open", 11: "open", 12: "open", 13: "open"})
    epic_of: dict = field(default_factory=lambda: {11: "E-7", 12: "E-7", 13: "E-7"})
    blockers: dict = field(default_factory=lambda: {11: [], 12: [11], 13: []})
    queue: list = field(default_factory=lambda: [])
    calls: list = field(default_factory=list)
    titles: list = field(default_factory=list)


class TitledHost(Host):
    def open_pr(self, branch, base, title, body):
        self.w.titles.append(title)
        return super().open_pr(branch, base, title, body)


ID_SETTINGS = ('[skills]\nadapter = "none"\n[repository_defaults]\nworkflows = ["task", "epic"]\n[workflows.epic]\nid_pattern = "[A-Za-z0-9][A-Za-z0-9_-]*"\n'
               '[workflows."epic local"]\nid_pattern = "[A-Za-z0-9][A-Za-z0-9_-]*"\n'
               '[repositories.demo]\nbase = "master"\n{more}\n')
ID_BRANCH_SETTINGS = ID_SETTINGS.replace('base = "master"\n', 'base = "master"\nepic_branch = true\n')
SEVEN = "epic/E-7-epic-seven"


def harness(tmp_path, monkeypatch, world, text, flow):  # noqa: F811
    h = Harness(tmp_path, monkeypatch, world, text, flow, tracker_world=IdWorld())
    h.host = TitledHost(h.w, h.origin)
    h.engine = replace(h.engine, tracker=IdTracker(h.w), host=h.host)
    return h


def test_the_members_of_an_epic_with_an_id_are_delivered_into_a_branch_named_by_the_id(tmp_path, monkeypatch, world):  # noqa: F811
    h = harness(tmp_path, monkeypatch, world, ID_BRANCH_SETTINGS, eb.PR_FLOW)
    assert h.step(11) == ("branch", "ok")
    entry = [e for e in eb.Journal("demo", "epic-E-7", tmp_path / "state").read() if "epic_branch" in e][-1]
    assert entry["epic_branch"] == SEVEN and entry["target"] == "master"
    assert sh(h.origin, "rev-parse", f"refs/heads/{SEVEN}") == sh(h.origin, "rev-parse", "refs/heads/master")
    h.work(11)
    assert h.until(11, ("open PR", "ok"))[-1] == ("open PR", "ok")
    assert h.w.prs["feat/sp-11/task-11"]["base"] == SEVEN


def test_a_member_of_a_queued_epic_is_found_by_the_epics_id(tmp_path, monkeypatch, world):  # noqa: F811
    h = harness(tmp_path, monkeypatch, world, ID_BRANCH_SETTINGS, eb.PR_FLOW)
    found = works_on.SOURCES["epics"].find(h.engine, "epic", "", read_queue(h.engine.tracker))
    assert [ref.text() for ref, _ in found] == ["demo#epic-E-7"]
    queue = read_queue(h.engine.tracker)
    queued = works_on.tracker_queue(h.engine, "task", None, queue)
    assert [ref.id for ref, _ in queued] == ["11", "12", "13"] and list(queued.groups.values()) == [["demo#11", "demo#12", "demo#13"]]
    assert queue_tree.ordered(queue.tree)[0] == [11, 12, 13]


def epic_flow(*steps):
    return eb.workflow("epic", list(steps))


def test_the_status_steps_of_the_epic_workflow_write_the_epic_by_its_id(tmp_path, monkeypatch, world):  # noqa: F811
    h = harness(tmp_path, monkeypatch, world, ID_SETTINGS, epic_flow("task status: done", "close task"))
    ref = Ref("demo", "epic", "E-7", "epic-")
    for step in ("task status: done", "close task"):
        outcome = run.step(h.engine, ref)
        assert outcome.decision.name == step and outcome.result == "ok"
    assert [c[:2] for c in h.w.calls] == [("set_epic_status", "E-7"), ("close_epic", "E-7")]
    assert h.w.calls[0][2] == "done" and h.w.calls[1][2]            # the close reason is the setting's


def test_the_status_steps_of_the_task_workflow_write_the_task(tmp_path, monkeypatch, world):  # noqa: F811
    h = harness(tmp_path, monkeypatch, world, ID_SETTINGS, eb.workflow("task", ["task status: done", "close task"]))
    ref = Ref("demo", "task", "11", "")
    for step in ("task status: done", "close task"):
        outcome = run.step(h.engine, ref)
        assert outcome.decision.name == step and outcome.result == "ok"
    assert [c[:2] for c in h.w.calls] == [("set_status", 11), ("close", 11)]


def test_the_epic_has_its_title_and_body_in_its_prompt_and_its_pr(tmp_path, monkeypatch, world):  # noqa: F811
    h = harness(tmp_path, monkeypatch, world, ID_BRANCH_SETTINGS, eb.PR_FLOW)
    facts = works_on.WORKS_ON["epic"].facts(h.engine, Ref("demo", "epic", "E-7", "epic-"), [])
    assert subject_id(facts.subject) == "E-7" and facts.title == "epic seven"
    text = works_on.WORKS_ON["epic"].describe(h.engine, facts)
    assert "epic seven" in text and "the epic body text" in text and "E-7" in text
    flow = epic_flow("epic branch", "open PR")
    h.engine = replace(h.engine, workflow=flow)
    ref = Ref("demo", "epic", "E-7", "epic-")
    assert run.step(h.engine, ref).result == "ok"
    assert run.step(h.engine, ref).result == "ok"
    assert h.w.titles == ["epic seven"]
    assert "https://t/E-7" in h.w.bodies[-1][1] or "epic seven" in h.w.bodies[-1][1]


# ---- guard

def test_guard_refuses_a_forbidden_word_in_the_reason_of_close_epic_and_in_the_status_of_set_epic_status():
    wrote = []

    class Inner:
        statuses = {"done": "status/forbiddenword"}

        def close_epic(self, id, reason):
            wrote.append(reason)

        def set_epic_status(self, id, event):
            wrote.append(event)

    wrapped = guard.Tracker(Inner(), guard.Guard(lambda: ["forbiddenword"]))
    with pytest.raises(guard.Forbidden):
        wrapped.close_epic("E-7", "closed: forbiddenword")
    with pytest.raises(guard.Forbidden):
        wrapped.set_epic_status("E-7", "done")
    assert wrapped.close_epic("E-7", "completed") is None and wrote == ["completed"]


# ---- GitHub

def sub_issue_rows(number):
    return [gh.issue(11, []), gh.issue(13, [])] if number == 12 else []


def test_github_queue_types_an_issue_with_sub_issues_as_an_epic_and_epic_of_names_its_parent_by_id():
    tracker, _, _ = gh.make({
        ("GET", gh.url("/issues?state=open&labels=status%2Fready&per_page=100")): (200, [gh.issue(7, ["status/ready"]), {**gh.issue(12, ["status/ready"]), "sub_issues_summary": {"total": 2, "completed": 0, "percent_completed": 0}}]),
        ("GET", gh.url("/issues/7/sub_issues?per_page=100")): (200, []),
        ("GET", gh.url("/issues/12/sub_issues?per_page=100")): (200, sub_issue_rows(12)),
        ("GET", gh.url("/issues/12")): (200, gh.issue(12, ["status/ready"]))}, gh.STATUSES)
    found = tracker.queue()
    assert [(e.kind, e.task.number if e.task else e.epic.id) for e in found] == [("task", 7), ("epic", "12")]
    assert tracker.epic_tasks("12") == [11, 13]
    assert tracker.epic("12").id == "12"


def test_github_epic_of_is_the_parents_number_as_an_id():
    tracker, _ = gh.sandbox_tracker(gh.recorded_parent)
    assert tracker.epic_of(23) == "22"
