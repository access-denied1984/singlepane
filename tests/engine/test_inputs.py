"""Role input blocks (`roles.<r>.inputs`): the registry, `open_cards`, and what a failed read does to a role start."""
from types import SimpleNamespace

from singlepane.engine import inputs, run, settings
from singlepane.engine.decisions import Step
from singlepane.engine.ports import Task
from singlepane.ports.tracker import TrackerError
from tests.engine.test_orchestrator import ANSWER, QUESTION, entries, orchestrated, roles, until
from tests.engine.test_run import TASK

LOADED = settings.load(None, machine_file="/nonexistent/machine.toml")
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
    return SimpleNamespace(tracker=tracker, loaded=loaded, facts=SimpleNamespace(task=task, origin=origin))


def test_open_cards_lists_the_open_cards_of_the_tasks_epic():
    text = inputs.blocks(context(Tracker(), task=Task(7, "x", "open", None)), "orchestrator")
    assert text == "## open_cards\n#3 Add CSV (Queue)\n"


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
