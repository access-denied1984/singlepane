"""Role input blocks (`roles.<r>.inputs`): the registry, `open_cards`, and what a failed read does to a role start."""
from vataga import shipped
from types import SimpleNamespace

from vataga.engine import findings, inputs, run, settings
from vataga.engine.decisions import Step
from vataga.engine.ports import Task
from vataga.ports.tracker import TrackerError
from tests.engine.test_orchestrator import ANSWER, QUESTION, entries, orchestrated, roles, until
from tests.engine.test_run import TASK
import pytest

LOADED = settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR)
CARDS = [Task(3, "Add CSV", "open", "Queue"), Task(4, "Old", "closed", None)]


class Tracker:
    def __init__(self, epic="E1", members=CARDS, fails=False):
        self.epic, self.members, self.fails, self.calls = epic, members, fails, []

    def epic_of(self, number):
        self.calls.append(("epic_of", number))
        if self.fails:
            raise TrackerError("down")
        return self.epic

    def epic_members(self, id):
        self.calls.append(("epic_members", id))
        return self.members


def context(tracker, task=None, origin=None, inputs=("open_cards",)):
    loaded = SimpleNamespace(value=lambda key, default=None: list(inputs) if key.endswith(".inputs") else default)
    engine = SimpleNamespace(loaded=LOADED, repository="demo", state=None)      # the shipped settings run no workflow of remainders
    return SimpleNamespace(tracker=tracker, loaded=loaded, engine=engine, facts=SimpleNamespace(task=task, origin=origin))


def test_open_cards_lists_the_open_cards_of_the_tasks_epic():
    text = inputs.blocks(context(Tracker(), task=Task(7, "x", "open", None)), "orchestrator")
    assert text == "## open_cards\n#3 Add CSV (Queue)\n"


def test_open_cards_lists_pending_remainders_of_the_same_epic(tmp_path):
    from vataga.engine import remainders
    from tests.engine import test_run as base
    world, agent, engine = base.build(tmp_path)
    (tmp_path / "engine.toml").write_text('[repository_defaults]\nworkflows = ["task", "remainder"]\n[skills]\nadapter = "none"\n')
    engine.loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    remainders.enter(engine, remainders.Remainder("Export  the list\nas CSV", 3, "E1"))
    remainders.enter(engine, remainders.Remainder("Elsewhere", 99, "E2"))
    ended, _ = remainders.enter(engine, remainders.Remainder("Done already", 3, "E1"))
    run.Journal(base.REPOSITORY, ended.name(), engine.state).append({"ended": "done"})
    ctx = context(Tracker(), task=Task(7, "x", "open", None))
    ctx.engine = engine
    text = inputs.blocks(ctx, "orchestrator")
    assert text == "## open_cards\n#3 Add CSV (Queue)\n(pending remainder of #3) Export the list as CSV\n"


def test_open_cards_without_an_epic_says_so():
    text = inputs.blocks(context(Tracker(epic=None), task=Task(7, "x", "open", None)), "orchestrator")
    assert text == "## open_cards\n(the task is in no epic)\n"


def test_open_cards_of_a_reference_without_task_uses_its_origin():
    tracker = Tracker()
    text = inputs.blocks(context(tracker, origin=9), "orchestrator")
    assert "#3 Add CSV (Queue)" in text and tracker.calls[0] == ("epic_of", 9)


def test_no_inputs_leaves_the_prompt_as_it_was():
    assert inputs.blocks(context(Tracker(), task=Task(7, "x", "open", None), inputs=()), "worker") == ""


def test_the_blocks_follow_the_list_order(monkeypatch):
    other = inputs.Input("other", lambda ctx: "second", inputs.Cost())
    monkeypatch.setitem(inputs.INPUTS, "other", other)
    text = inputs.blocks(context(Tracker(), task=Task(7, "x", "open", None), inputs=("other", "open_cards")), "r")
    assert text.startswith("## other\nsecond\n## open_cards\n")


def test_a_failed_read_leaves_the_role_unstarted_and_the_step_pending(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION), ("done", {})], "orchestrator": [("answer", ANSWER)], "reviewer": [("go", {})]})
    engine.tracker.epic_of = lambda number: (_ for _ in ()).throw(TrackerError("down"))
    outcomes = []
    for _ in range(40):
        outcomes.append(run.step(engine, TASK))
        if "input open_cards: down" in outcomes[-1].note:
            break
    else:
        raise AssertionError(outcomes[-3:])
    again = run.step(engine, TASK)
    assert "input open_cards: down" in again.note
    assert "orchestrator" not in roles(agent)
    assert not [e for e in entries(tmp_path) if e.get("started") == "orchestrator" and "handle" in e]      # the start of an agent


def test_the_blocks_cost_one_read_set_per_start(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION), ("ask_owner", QUESTION), ("done", {})],
                                                   "orchestrator": [("answer", ANSWER), ("answer", ANSWER)], "reviewer": [("go", {})]})
    tracker = Tracker()
    engine.tracker.epic_of = lambda number: tracker.epic_of(number)
    engine.tracker.epic_members = tracker.epic_members
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    assert roles(agent).count("orchestrator") == 2
    assert [c[0] for c in tracker.calls].count("epic_of") == 2 and [c[0] for c in tracker.calls].count("epic_members") == 2


# ---- the facts about a finding

FINDING = findings.text(findings.make("a/b.py:10-12", "the retry loop never stops forever", "the counter is reset on every pass"))


class FindingTracker(Tracker):
    def __init__(self, labels=("refactoring",), queued=(), **more):
        super().__init__(**more)
        self.labels, self.queued, self.in_epic = labels, list(queued), self.epic
        del self.epic      # the instance attribute of the base would hide the method `epic`

    def epic_of(self, number):
        self.calls.append(("epic_of", number))
        if self.fails:
            raise TrackerError("down")
        return self.in_epic

    def epic(self, id):
        self.calls.append(("epic", id))
        return SimpleNamespace(id=id, labels=self.labels)

    def queue(self):
        self.calls.append(("queue", None))
        return [SimpleNamespace(kind="task", task=task) for task in self.queued]


class FindingGit:
    def __init__(self, lines):
        self.lines, self.calls = lines, []

    def changed_lines(self, base, head, path):
        self.calls.append((base, head, path))
        if isinstance(self.lines, Exception):
            raise self.lines
        return self.lines


def finding_context(tracker, git=None, origin=7, text=FINDING, branch=("main", "epic/e1"), inputs_=("finding_overlap", "similar_tasks", "epic_labels")):
    loaded = SimpleNamespace(value=lambda key, default=None: list(inputs_) if key.endswith(".inputs") else default, repository_value=lambda repository, key: "origin")
    return SimpleNamespace(tracker=tracker, git=git, loaded=loaded, engine=SimpleNamespace(repository="o/r"), source=lambda: ("remote", True),
                           facts=SimpleNamespace(task=None, origin=origin, finding=text, origin_epic=None), branch=branch)


@pytest.fixture
def epic_pair(monkeypatch):
    from vataga.engine import epics
    monkeypatch.setattr(epics, "pair", lambda engine, epic: ("main", "epic/e1"))


def test_the_blocks_about_a_finding_say_nothing_for_a_task():
    ctx = context(Tracker(), task=Task(7, "x", "open", None), inputs=("finding_overlap", "similar_tasks", "epic_labels"))
    ctx.facts.finding, ctx.tracker.calls = "", []
    assert inputs.blocks(ctx, "orchestrator") == "" and ctx.tracker.calls == []


def test_the_blocks_about_a_finding_are_in_the_registry_with_their_cost():
    for name in ("finding_overlap", "similar_tasks", "epic_labels"):
        assert inputs.INPUTS[name].cost.rate == "per_decision" and inputs.INPUTS[name].cost.calls >= 1
    assert LOADED.value("roles.orchestrator.inputs") == ["open_cards", "finding_overlap", "similar_tasks", "epic_labels"]


def test_the_overlap_says_yes_when_the_epic_branch_changes_the_findings_lines(epic_pair):
    git = FindingGit([(8, 11), (30, 31)])
    text = inputs.finding_overlap(finding_context(FindingTracker(), git))
    assert text.startswith("yes:") and "8-11, 30-31" in text and "a/b.py" in text
    assert git.calls == [("origin/main", "origin/epic/e1", "a/b.py")]


def test_the_overlap_says_no_for_other_lines_and_for_an_unchanged_file(epic_pair):
    assert inputs.finding_overlap(finding_context(FindingTracker(), FindingGit([(1, 9), (13, 20)]))).startswith("no:")
    assert "does not change a/b.py" in inputs.finding_overlap(finding_context(FindingTracker(), FindingGit([])))


def test_the_overlap_of_a_finding_without_an_origin_or_an_epic_says_so(epic_pair):
    assert "no origin task" in inputs.finding_overlap(finding_context(FindingTracker(), FindingGit([]), origin=None))
    assert "no epic" in inputs.finding_overlap(finding_context(FindingTracker(epic=None), FindingGit([])))


def test_a_git_failure_leaves_the_role_unstarted(epic_pair):
    with pytest.raises(inputs.InputUnavailable, match="cannot be read"):
        inputs.finding_overlap(finding_context(FindingTracker(), FindingGit(RuntimeError("bad ref"))))


def test_the_labels_of_the_epic_are_listed():
    assert inputs.epic_labels(finding_context(FindingTracker(labels=("refactoring", "tech debt")))) == "epic E1: refactoring, tech debt"
    assert "no labels" in inputs.epic_labels(finding_context(FindingTracker(labels=())))
    assert "no epic" in inputs.epic_labels(finding_context(FindingTracker(epic=None)))
    with pytest.raises(inputs.InputUnavailable):
        inputs.epic_labels(finding_context(FindingTracker(fails=True)))


def test_similar_tasks_are_the_open_ones_that_name_the_file_or_share_words():
    queued = [Task(3, "Fix the retry loop", "open", "Queue", body="the retry loop never stops forever, the counter is reset"),
              Task(4, "Rename things", "open", "Queue", body="touches a/b.py"),
              Task(5, "Unrelated", "open", "Queue", body="nothing alike"),
              Task(6, "Closed retry loop", "closed", None, body="the retry loop never stops forever, counter")]
    text = inputs.similar_tasks(finding_context(FindingTracker(queued=queued)))
    assert text.splitlines() == ["#3 Fix the retry loop (Queue)", "#4 Rename things (Queue)"]
    assert "no open task" in inputs.similar_tasks(finding_context(FindingTracker()))


def test_the_facts_are_read_once_per_role_start_not_per_use(epic_pair):
    tracker = FindingTracker()
    ctx = finding_context(tracker, FindingGit([(8, 9)]))
    inputs.blocks(ctx, "orchestrator")
    assert [c[0] for c in tracker.calls].count("queue") == 1 and [c[0] for c in tracker.calls].count("epic") == 1
