"""Leftover work (B2): a role's `remainder` is entered once as a reference of the workflow `remainder` of the settings, and the answer goes on at once.

The workflows are the shipped ones (defaults.toml) over the fakes of test_run.py and test_finding_workflow.py.
"""
from vataga import shipped
from vataga.engine import inbox, remainders, run, settings
from vataga.engine.decisions import Ask, End, Step
from vataga.engine.journal import Journal
from tests.engine import test_run as base
from tests.engine.test_finding_workflow import Git, Tracker
from tests.engine.test_orchestrator import ANSWER, QUESTION, entries, roles, until
from tests.engine.test_run import REPOSITORY, TASK

TEXT = "Export the list as CSV\nthe task only shows it"
CARDS = {"tasks": [{"title": "Export the list as CSV", "body": "Add the export.", "result": "The list can be downloaded."}]}
WITH_REMAINDER = {**ANSWER, "remainder": TEXT}


def orchestrated(tmp_path, script, enabled=True):
    """The shipped `task` answered by the orchestrator; `enabled`: the workflow `remainder` runs for the repository."""
    world, agent, engine = base.build(tmp_path, script)
    workflows = '[repository_defaults]\nworkflows = ["task", "remainder"]\n' if enabled else ""
    (tmp_path / "engine.toml").write_text(f'{workflows}[skills]\nadapter = "none"\n[repositories.demo]\npath = "/x"\n[repositories.demo.questions]\nanswered_by = "orchestrator"\n')
    engine.loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    return world, agent, engine


def script(**more):
    return {"worker": [("ask_owner", QUESTION), ("done", {})], "orchestrator": [("answer", WITH_REMAINDER)], "reviewer": [("go", {})], **more}


def remainder_journals(tmp_path):
    return [name for repository, name in Journal.all(tmp_path / "state") if name.startswith("remainder-")]


# ---- an answer with a remainder

def test_an_answer_with_remainder_reaches_the_worker_at_once_and_its_text_is_in_the_prompt(tmp_path):
    world, agent, engine = orchestrated(tmp_path, script())
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    assert roles(agent)[:3] == ["worker", "orchestrator", "worker"]
    assert "Cache it, keyed by the arguments." in agent.started[2]["prompt"] and "Export the list as CSV" in agent.started[2]["prompt"]
    assert len(remainder_journals(tmp_path)) == 1


def test_it_enters_one_remainder_and_a_retry_enters_none(tmp_path):
    world, agent, engine = orchestrated(tmp_path, script())
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    [name] = remainder_journals(tmp_path)
    record = remainders.Remainder(TEXT, base.NUMBER, None)
    ref, entered = remainders.enter(engine, record)
    assert not entered and ref.name() == name and name == f"remainder-{remainders.marker(record)}"
    assert len([e for e in Journal(REPOSITORY, name, engine.state).read() if "remainder" in e]) == 1


def test_the_marker_ignores_spacing_and_names_the_task():
    one = remainders.Remainder("a  b\nc", 7, None)
    assert remainders.marker(one) == remainders.marker(remainders.Remainder("a b c", 7, "E1")) != remainders.marker(remainders.Remainder("a b c", 8, None))


def test_an_escalation_of_the_reviewer_answered_with_remainder_reaches_the_reviewer(tmp_path):
    answer = {"text": "the spec allows it", "remainder": TEXT}
    world, agent, engine = orchestrated(tmp_path, {"worker": [("done", {})], "reviewer": [("escalate", QUESTION), ("go", {})], "orchestrator": [("answer", answer)]})
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "checks")
    assert roles(agent) == ["worker", "reviewer", "orchestrator", "reviewer"] and "the spec allows it" in agent.started[3]["prompt"]
    assert len(remainder_journals(tmp_path)) == 1


def test_without_the_workflow_enabled_the_task_journal_holds_one_note_and_the_answer_arrives(tmp_path):
    world, agent, engine = orchestrated(tmp_path, script(), enabled=False)
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    assert "Cache it, keyed by the arguments." in agent.started[2]["prompt"] and remainder_journals(tmp_path) == []
    notes = [e["note"] for e in entries(tmp_path) if str(e.get("note", "")).startswith("a remainder of orchestrator was not entered")]
    assert len(notes) == 1


# ---- the workflow

def world_of(tmp_path, architect, confirm="", epic="E1", origin=7, state_epic_closed=False):
    folder = tmp_path / "machine"
    folder.mkdir(parents=True)
    (folder / "engine.toml").write_text(f'[repository_defaults]\nworkflows = ["remainder"]\n[skills]\nadapter = "none"\n{confirm}')
    loaded = settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)
    tracker = Tracker()
    if epic:
        tracker.epics[origin] = epic
    if state_epic_closed:
        tracker.closed_epics.add(epic)
    world = base.World(tmp_path)
    agent = base.Agent(world, {"architect": architect})
    engine = run.Engine(loaded, REPOSITORY, tracker, base.Host(world), Git(world), agent, state=tmp_path / "state", choose=base.PICK)
    ref, _ = remainders.enter(engine, remainders.Remainder(TEXT, origin, epic))
    return engine, agent, ref


def settle(engine, ref, limit=40):
    for _ in range(limit):
        decision = run.step(engine, ref).decision
        if isinstance(decision, (End, Ask)):
            return decision
    raise AssertionError(Journal(REPOSITORY, ref.name(), engine.state).read()[-3:])


def test_the_workflow_runs_architect_then_asks_with_the_cards_then_makes_them_with_confirm_owner(tmp_path):
    engine, agent, ref = world_of(tmp_path, [("remainder", CARDS)])
    assert settle(engine, ref) == Ask("owner yes on cards", {"yes": "", "no": ""}) and engine.tracker.issues == {}
    assert "Export the list as CSV" in agent.started[0]["prompt"]
    inbox.answer(engine, ref, "yes")
    assert settle(engine, ref) == End("done") and list(engine.tracker.issues) == [100]


def test_with_confirm_none_it_makes_the_card_in_the_source_tasks_epic_blocked_by_the_source_task(tmp_path):
    engine, agent, ref = world_of(tmp_path, [("remainder", CARDS)], confirm='[repository_defaults.cards]\nconfirm = "none"\n')
    assert settle(engine, ref) == End("done")
    assert engine.tracker.parents == {100: "E1"} and engine.tracker.edges == {100: [7]}


def test_a_source_task_without_an_epic_gets_a_standalone_card(tmp_path):
    engine, agent, ref = world_of(tmp_path, [("remainder", CARDS)], confirm='[repository_defaults.cards]\nconfirm = "none"\n', epic=None)
    assert settle(engine, ref) == End("done")
    assert list(engine.tracker.issues) == [100] and engine.tracker.parents == {} and engine.tracker.edges == {100: [7]}


def test_a_source_task_in_a_closed_epic_gets_a_standalone_card(tmp_path):
    engine, agent, ref = world_of(tmp_path, [("remainder", CARDS)], confirm='[repository_defaults.cards]\nconfirm = "none"\n', state_epic_closed=True)
    assert settle(engine, ref) == End("done")
    assert list(engine.tracker.issues) == [100] and engine.tracker.parents == {} and engine.tracker.edges == {100: [7]}


def test_refuse_and_the_owners_no_end_refused_with_the_reason_in_the_journal(tmp_path):
    engine, agent, ref = world_of(tmp_path, [("refuse", {"reason": "an open card covers it"})])
    assert settle(engine, ref) == End("refused")
    assert any((e.get("data") or {}).get("reason") == "an open card covers it" for e in Journal(REPOSITORY, ref.name(), engine.state).read())
    other = tmp_path / "second"
    other.mkdir()
    engine, agent, ref = world_of(other, [("remainder", CARDS)])
    assert settle(engine, ref) == Ask("owner yes on cards", {"yes": "", "no": ""})
    inbox.answer(engine, ref, "no")
    assert settle(engine, ref) == End("refused") and engine.tracker.issues == {}
