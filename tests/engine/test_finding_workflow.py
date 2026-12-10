"""The shipped workflow `finding` (defaults.toml): the orchestrator decides, `triage` reproduces, the scheme files the tasks as the outcome says.

The roles are fakes that answer from a script; the tracker is the fake of test_run_add_tasks.py with comments and a queue. Nothing here names a role or a node
of the scheme in the engine's code: the scheme is data.
"""
from vataga import shipped
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga.engine import findings, inbox, run, scheme_check, settings
from vataga.engine.decisions import Ask, End, Wait
from vataga.engine.journal import Journal
from vataga.engine.ports import Epic
from tests.engine import test_run as base
from tests.engine.test_run import REPOSITORY
from tests.engine.test_run_add_tasks import Tracker as AddTracker

RECORD = dict(location="vataga/engine/run.py:120", seen="the retry loop never stops", why="the counter is reset on every pass")
TRIAGE = {"cause": "run.py:120 resets the counter", "reproduction": "pytest tests/test_run.py::test_retry fails", "test": "test_retry_stops: it stops after 3",
          "reason": "the loop runs forever", "tasks": [{"title": "run: the retry loop stops", "body": "Cause and the failing test."}]}


def investigate(outcome, reason="because", **more):
    return ("investigate", {"outcome": outcome, "reason": reason, **more})


class Tracker(AddTracker):
    def __init__(self, **more):
        super().__init__(**more)
        self.comments, self.tasks, self.labels_of_epic, self.queued = [], {}, {}, []

    def epic_members(self, id):
        return []

    def comment(self, number, text):
        self.comments.append((number, text))
        return len(self.comments)

    def task(self, number):
        if number in self.tasks:
            return self.tasks[number]
        return super().task(number)

    def queue(self):
        return [SimpleNamespace(kind="task", task=task) for task in self.queued]

    def epic(self, id):
        return Epic(str(id), "an epic", "closed" if id in self.closed_epics else "open", None, labels=tuple(self.labels_of_epic.get(id, ())))


class Git(base.Git):
    def __init__(self, world):
        super().__init__(world)
        self.removed, self.lines = [], {}

    def checkout_detached(self, start, folder, fetch=True):
        path = self.w.tmp / folder
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        return str(path), "c0"

    def remove(self, branch, folder):
        self.removed.append(folder)

    def changed_lines(self, base_ref, head, path):
        return self.lines.get(path, [])


def world_of(tmp_path, script, settings_text="", tracker=None, confirm="none"):
    folder = tmp_path / "machine"
    folder.mkdir(parents=True)
    (folder / "engine.toml").write_text(f'[repository_defaults]\nworkflows = ["task", "finding"]\n[skills]\nadapter = "none"\n[repository_defaults.cards]\nconfirm = "{confirm}"\n{settings_text}')
    loaded = settings.load(None, machine_file=folder / "machine.toml", shipped=shipped.DIR)
    world = base.World(tmp_path)
    agent = base.Agent(world, script)
    engine = run.Engine(loaded, REPOSITORY, tracker or Tracker(), base.Host(world), Git(world), agent, state=tmp_path / "state", choose=base.PICK)
    return engine, agent


def enter(engine, task=None, **changes):
    ref, _ = findings.enter(engine, findings.make(**{**RECORD, **changes}), task=task)
    return ref


def drive(engine, ref, limit=30):
    """Steps until the reference ends, asks or waits: the last decision."""
    for _ in range(limit):
        decision = run.step(engine, ref).decision
        if isinstance(decision, (End, Ask, Wait)):
            return decision
    raise AssertionError(f"not settled in {limit} steps: {Journal(REPOSITORY, ref.name(), engine.state).read()[-3:]}")


def settle(engine, ref, limit=60, notices=True):
    """Steps until it ends, or asks or waits at a node that is not a role or an action: the last decision. The notice of filed tasks is answered
    (`notices=False` stops at it)."""
    for _ in range(limit):
        decision = run.step(engine, ref).decision
        if notices and isinstance(decision, (Ask, Wait)) and decision.step == NOTICE:
            inbox.answer(engine, ref, "noted")
            continue
        if isinstance(decision, (End, Ask)) or (isinstance(decision, Wait) and decision.step in ASKS):
            return decision
    raise AssertionError(f"not settled: {steps(engine, ref)}")


ASKS = ("owner yes on outcome", "owner yes on tasks", "owner notice: filed")
NOTICE = "owner notice: filed"


def steps(engine, ref):
    return [(e["step"], e.get("result")) for e in Journal(REPOSITORY, ref.name(), engine.state).read() if "step" in e]


def placed(tracker):
    return {number: issue for number, issue in tracker.issues.items()}


def closing(engine, ref):
    """The data of the step that closed the finding."""
    return next(e["data"] for e in Journal(REPOSITORY, ref.name(), engine.state).read() if str(e.get("step", "")).startswith("close finding") and e.get("result") == "ok")


def run_with(tmp_path, orchestrator, triage=(), text="", origin=7, epic="E1", labels=(), confirm="none", notices=True, **record):
    """A finding seen in task `origin` (in `epic`), the orchestrator saying `orchestrator`, triage `triage`: `(engine, ref, last decision)`."""
    tracker = Tracker()
    if epic and origin is not None:
        tracker.epics[origin] = epic
        tracker.labels_of_epic[epic] = list(labels)
    engine, agent = world_of(tmp_path, {"orchestrator": [orchestrator], "triage": list(triage)}, text, tracker, confirm)
    ref = enter(engine, task=origin, **record)
    return engine, ref, settle(engine, ref, notices=notices)


# ---- each outcome as the orchestrator chose it

def test_standalone_makes_a_task_in_no_epic_and_the_finding_is_closed_with_its_link(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("standalone", "no epic touches it"), [("confirmed", TRIAGE)])
    tracker = engine.tracker
    assert last == End("done") and list(tracker.issues) == [100]
    assert tracker.parents == {} and tracker.epic_of(100) is None and tracker.edges == {}      # no member of the epic, nothing blocks it
    assert tracker.issues[100]["status"] == "Queue" and tracker.issues[100]["title"] == "run: the retry loop stops"
    assert closing(engine, ref) == {"reason": "the loop runs forever", "tasks": [100]}


def test_the_choice_and_its_reason_are_in_the_text_of_the_task_and_in_the_journal(tmp_path):
    engine, ref, _ = run_with(tmp_path, investigate("standalone", "no epic touches it"), [("confirmed", TRIAGE)])
    assert "Placed by orchestrator: standalone. Why: no epic touches it" in engine.tracker.issues[100]["body"]
    chosen = next(e for e in Journal(REPOSITORY, ref.name(), engine.state).read() if e.get("step") == "orchestrator")
    assert chosen["data"] == {"outcome": "standalone", "reason": "no epic touches it"}


def test_standalone_after_epic_is_blocked_by_the_epic_and_is_no_member(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("standalone after epic"), [("confirmed", TRIAGE)])
    tracker = engine.tracker
    assert last == End("done") and tracker.edges == {100: ["E1"]} and tracker.parents == {} and tracker.epic_of(100) is None


def test_attach_to_epic_waits_for_the_owners_yes_and_then_attaches(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("attach to epic", "the epic's change touches it"), [("confirmed", TRIAGE)])
    assert last == Wait("owner yes on outcome") and engine.tracker.issues == {}      # `findings.outcomes.needs_owner`: nothing is made yet
    inbox.answer(engine, ref, "yes")
    assert settle(engine, ref) == End("done")
    assert engine.tracker.parents == {100: "E1"} and engine.tracker.edges == {}


def test_the_owners_no_makes_nothing_and_ends_the_finding(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("attach to epic"), [("confirmed", TRIAGE)])
    inbox.answer(engine, ref, "no")
    assert settle(engine, ref) == End("stopped") and engine.tracker.issues == {}


def test_an_outcome_that_does_not_need_the_owner_goes_at_once_when_the_settings_say_so(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("attach to epic"), [("confirmed", TRIAGE)], text="[repository_defaults.findings.outcomes]\nneeds_owner = []\n")
    assert last == End("done") and engine.tracker.parents == {100: "E1"}


def test_an_outcome_the_settings_do_not_allow_is_refused_and_makes_nothing(tmp_path):
    text = '[repository_defaults.findings.outcomes]\nallowed = ["standalone"]\nneeds_owner = []\n'
    engine, ref, last = run_with(tmp_path, investigate("attach to epic"), [("confirmed", TRIAGE)], text=text)
    assert last == Ask("outcome refused", {"stop": ""}) and engine.tracker.issues == {} and engine.tracker.parents == {}


def test_an_outcome_nobody_knows_is_refused_even_when_listed(tmp_path):
    text = '[repository_defaults.findings.outcomes]\nallowed = ["standalone", "elsewhere"]\nneeds_owner = []\n'
    engine, ref, last = run_with(tmp_path, investigate("elsewhere"), [("confirmed", TRIAGE)], text=text)
    assert isinstance(last, Ask) and last.step == "outcome refused" and engine.tracker.issues == {}


def test_ask_owner_is_an_owner_item_and_the_owners_answer_files_the_task(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("ask owner", "a product choice"), [("confirmed", TRIAGE)])
    assert isinstance(last, Ask) and last.step == "owner decides place" and engine.tracker.issues == {}
    inbox.answer(engine, ref, "file standalone")
    assert settle(engine, ref) == End("done") and list(engine.tracker.issues) == [100] and engine.tracker.parents == {}


@pytest.mark.parametrize("outcome", ["attach to epic", "standalone after epic"])
def test_a_finding_without_an_origin_has_no_epic_and_an_outcome_that_needs_one_goes_to_the_owner(tmp_path, outcome):
    text = "[repository_defaults.findings.outcomes]\nneeds_owner = []\n"
    engine, ref, last = run_with(tmp_path, investigate(outcome), [("confirmed", TRIAGE)], text=text, origin=None)
    assert isinstance(last, Ask) and last.step == "owner decides place" and engine.tracker.issues == {}


def test_comment_on_task_comments_on_the_open_task_and_makes_no_task(tmp_path):
    tracker = Tracker()
    tracker.tasks[41] = SimpleNamespace(number=41, status="Queue", state="open")
    engine, agent = world_of(tmp_path, {"orchestrator": [investigate("comment on task", "the same defect", task=41)], "triage": [("confirmed", TRIAGE)]}, tracker=tracker)
    ref = enter(engine, task=7)
    assert settle(engine, ref) == End("done")
    [(number, text)] = tracker.comments
    assert number == 41 and tracker.issues == {}
    assert RECORD["location"] in text and "run.py:120 resets the counter" in text and "Placed by orchestrator: comment on task. Why: the same defect" in text
    assert closing(engine, ref)["tasks"] == [41]


def test_comment_on_a_closed_task_comments_nowhere_and_asks_the_owner(tmp_path):
    tracker = Tracker()
    tracker.tasks[41] = SimpleNamespace(number=41, status=None, state="closed")
    engine, agent = world_of(tmp_path, {"orchestrator": [investigate("comment on task", task=41)], "triage": [("confirmed", TRIAGE)]}, tracker=tracker)
    ref = enter(engine, task=7)
    assert isinstance(settle(engine, ref), Ask) and tracker.comments == []


# ---- what makes nothing

def test_drop_makes_nothing_runs_no_triage_and_closes_the_finding_with_the_reason(tmp_path):
    engine, ref, last = run_with(tmp_path, ("drop", {"reason": "the same as the open task 41"}))
    assert last == End("done") and engine.tracker.issues == {} and engine.tracker.comments == []
    assert closing(engine, ref) == {"reason": "the same as the open task 41"}
    assert [role for role in (s["role"] for s in engine.agent.started)] == ["orchestrator"]


def test_disproved_makes_nothing_and_closes_the_finding_with_the_reason(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("standalone"), [("disproved", {"reason": "run.py:38 already stops it"})])
    assert last == End("done") and engine.tracker.issues == {}
    assert closing(engine, ref) == {"reason": "run.py:38 already stops it"}


def test_a_drop_without_a_reason_still_closes_the_finding(tmp_path):
    engine, ref, last = run_with(tmp_path, ("drop", {}))
    assert last == End("done") and engine.tracker.issues == {}
    assert closing(engine, ref)["reason"]


def test_a_confirmed_without_a_reason_makes_the_tasks_and_still_closes_the_finding(tmp_path):
    triage = {key: value for key, value in TRIAGE.items() if key != "reason"}
    engine, ref, last = run_with(tmp_path, investigate("standalone"), [("confirmed", triage)])
    assert last == End("done") and list(engine.tracker.issues) == [100]
    assert closing(engine, ref)["reason"] and closing(engine, ref)["tasks"] == [100]


def test_an_investigate_without_an_outcome_is_refused_and_makes_nothing(tmp_path):
    engine, ref, last = run_with(tmp_path, ("investigate", {"reason": "look"}), [("confirmed", TRIAGE)])
    assert isinstance(last, Ask) and last.step == "outcome refused" and engine.tracker.issues == {}


def test_investigate_runs_triage_and_confirmed_makes_the_tasks_at_the_chosen_place(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("standalone after epic"), [("confirmed", {**TRIAGE, "tasks": [{"title": "a", "body": "x"}, {"title": "b", "body": "y"}]})])
    assert [s["role"] for s in engine.agent.started] == ["orchestrator", "triage"]
    assert sorted(engine.tracker.edges) == [100, 101] and all(blockers == ["E1"] for blockers in engine.tracker.edges.values())


def test_a_role_that_escalates_asks_the_owner(tmp_path):
    for orchestrator, triage in (("escalate", ()), (investigate("standalone")[0], [("escalate", {"question": "q?", "options": [{"id": "a", "label": "A"}]})])):
        engine, ref, last = run_with(tmp_path / orchestrator, (orchestrator, {"question": "q?", "options": [{"id": "a", "label": "A"}]}) if orchestrator == "escalate" else investigate("standalone"), triage)
        assert isinstance(last, Ask) and engine.tracker.issues == {}


def test_a_finding_that_came_as_an_issue_is_commented_and_closed_with_the_reason(tmp_path):
    tracker = Tracker()
    tracker.tasks[9] = SimpleNamespace(number=9, status=None, state="open")
    engine, agent = world_of(tmp_path, {"orchestrator": [("drop", {"reason": "a known limit"})]}, tracker=tracker)
    ref, _ = findings.enter(engine, findings.make(**RECORD), issue=9)
    assert settle(engine, ref) == End("done")
    assert tracker.comments == [(9, "a known limit")] and tracker.closed == [9]


# ---- the facts the orchestrator is given, and the refactoring epic

class FollowingOrchestrator(base.Agent):
    """An orchestrator that reads the block `epic_labels` of its prompt as the instruction says: a refactoring epic takes no behaviour fix."""

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        if role == "orchestrator":
            refactoring = "refactor" in prompt.split("## epic_labels")[1].split("\n", 2)[1]
            self.script["orchestrator"] = [investigate("standalone after epic" if refactoring else "attach to epic", "by the labels of the epic")]
        return super().start(role, model, folder, prompt, effort, handle)


def following(tmp_path, labels):
    tracker = Tracker()
    tracker.epics[7], tracker.labels_of_epic["E1"] = "E1", labels
    engine, _ = world_of(tmp_path, {"triage": [("confirmed", TRIAGE)]}, "[repository_defaults.findings.outcomes]\nneeds_owner = []\n", tracker)
    engine.agent = FollowingOrchestrator(engine.agent.w, {"triage": [("confirmed", TRIAGE)]})
    ref = enter(engine, task=7)
    return engine, ref, settle(engine, ref)


def test_a_refactoring_epic_takes_no_behaviour_fix_the_task_goes_after_it(tmp_path):
    engine, ref, last = following(tmp_path, ["refactoring"])
    assert last == End("done") and engine.tracker.parents == {} and engine.tracker.edges == {100: ["E1"]} and engine.tracker.epic_of(100) is None
    assert "epic E1: refactoring" in engine.agent.started[0]["prompt"]


def test_another_epic_may_take_it(tmp_path):
    engine, ref, last = following(tmp_path / "other", ["feature"])
    assert last == End("done") and engine.tracker.parents == {100: "E1"}


def test_the_instruction_of_the_orchestrator_says_a_refactoring_epic_takes_no_behaviour_fix():
    text = (shipped.DIR / "roles" / "orchestrator.md").read_text()
    assert "never takes a behaviour fix" in text and "refactoring epic" in text
    assert "duplicate of an open task" in text and "known limit" in text and "not a defect" in text


# ---- the scheme

def test_the_shipped_scheme_checks_clean_and_is_not_enabled():
    loaded = settings.load(None, machine_file=base.no_skills_machine(), shipped=shipped.DIR)
    assert [p for p in scheme_check.check(loaded.scheme(REPOSITORY, "finding"), settings.SettingsLive(loaded, REPOSITORY)) if p.level == "error"] == []
    assert "finding" not in loaded.repository_value(REPOSITORY, "workflows")


def test_the_roles_have_the_verdicts_the_scheme_routes():
    loaded = settings.load(None, machine_file=base.no_skills_machine(), shipped=shipped.DIR)
    assert {"investigate", "drop"} <= set(loaded.value("roles.orchestrator.verdicts"))
    assert loaded.value("roles.triage.verdicts") == ["confirmed", "disproved", "escalate"]
    assert loaded.value("roles.orchestrator.inputs") == ["open_cards", "finding_overlap", "similar_tasks", "epic_labels"]


def test_no_engine_module_names_a_role_or_node_of_the_scheme_outside_a_registry():
    import ast
    import pathlib
    scheme = settings.load(None, machine_file=base.no_skills_machine(), shipped=shipped.DIR).scheme(REPOSITORY, "finding")
    names = ({"triage", "orchestrator", "standalone", "standalone after epic", "attach to epic", "ask owner"}
             | {id for id in scheme.nodes if id not in ("done", "stopped", "place") and id not in run.ACTIONS})      # an action is named by its registry entry
    for path in sorted(pathlib.Path(settings.__file__).parent.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {id(node.body[0].value) for node in ast.walk(tree) if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body
                      and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
        found = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings}
        assert found.isdisjoint(names), (path.name, sorted(found & names))



# ---- cards.confirm: the tasks are asked before they are filed, or filed at once with a notice

def test_with_confirm_owner_the_tasks_wait_for_the_yes_are_shown_one_line_each_and_are_filed_after_it(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("standalone"), [("confirmed", TRIAGE)], confirm="owner")
    assert last == Ask("owner yes on tasks", {"yes": "", "no": ""}) and engine.tracker.issues == {}
    asked = [e for e in Journal(REPOSITORY, ref.name(), engine.state).read() if e.get("asked") == "owner yes on tasks"]
    assert asked[-1]["shows"] == "- run: the retry loop stops"
    inbox.answer(engine, ref, "yes")
    assert settle(engine, ref, notices=False) == End("done") and list(engine.tracker.issues) == [100] and engine.tracker.parents == {}
    assert NOTICE not in [step for step, _ in steps(engine, ref)]


@pytest.mark.parametrize("outcome, parents, edges", [("standalone", {}, {}), ("standalone after epic", {}, {100: ["E1"]}), ("attach to epic", {100: "E1"}, {})])
def test_with_confirm_owner_each_outcome_is_filed_where_it_says_after_the_yes(tmp_path, outcome, parents, edges):
    text = "[repository_defaults.findings.outcomes]\nneeds_owner = []\n"
    engine, ref, last = run_with(tmp_path, investigate(outcome), [("confirmed", TRIAGE)], text=text, confirm="owner")
    assert isinstance(last, Ask) and last.step == "owner yes on tasks" and engine.tracker.issues == {}
    inbox.answer(engine, ref, "yes")
    assert settle(engine, ref) == End("done") and engine.tracker.parents == parents and engine.tracker.edges == edges


def test_with_confirm_owner_the_owners_no_files_nothing_and_ends_the_finding(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("standalone"), [("confirmed", TRIAGE)], confirm="owner")
    inbox.answer(engine, ref, "no")
    assert settle(engine, ref) == End("stopped") and engine.tracker.issues == {}


def test_with_confirm_owner_a_place_the_owner_chose_is_not_asked_twice(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("ask owner"), [("confirmed", TRIAGE)], confirm="owner")
    assert isinstance(last, Ask) and last.step == "owner decides place"
    inbox.answer(engine, ref, "file standalone")
    assert settle(engine, ref, notices=False) == End("done") and list(engine.tracker.issues) == [100]


def test_with_confirm_none_the_tasks_are_filed_at_once_and_the_owner_gets_a_notice(tmp_path):
    engine, ref, last = run_with(tmp_path, investigate("standalone"), [("confirmed", TRIAGE)], confirm="none", notices=False)
    assert list(engine.tracker.issues) == [100]
    assert isinstance(last, (Ask, Wait)) and last.step == NOTICE
    assert ("owner yes on tasks" not in [step for step, _ in steps(engine, ref)])
    inbox.answer(engine, ref, "noted")
    assert settle(engine, ref, notices=False) == End("done")


def test_the_notice_is_sent_only_when_tasks_were_filed_without_asking(tmp_path):
    engine, ref, last = run_with(tmp_path, ("drop", {"reason": "a known limit"}), confirm="none")
    assert last == End("done") and engine.tracker.issues == {} and NOTICE not in [step for step, _ in steps(engine, ref)]


def test_the_owner_strings_of_the_notice_are_in_en_and_ru():
    import json
    web = Path(settings.__file__).parent.parent / "web" / "strings"
    scheme = settings.load(None, machine_file=base.no_skills_machine(), shipped=shipped.DIR).scheme(REPOSITORY, "finding")
    for option in scheme.nodes[NOTICE].options:
        key = "option." + option.replace(" ", "_")
        assert all(json.loads((web / f"{lang}.json").read_text()).get(key) for lang in ("en", "ru")), key
