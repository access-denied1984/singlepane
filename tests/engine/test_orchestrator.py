"""The orchestrator role answers the questions of a task before the owner (#409): `questions.answered_by` picks the route.

The workflow is the shipped `task` on the fakes of test_run.py; a repository's own settings are the `engine.toml` beside the machine file.
"""
from vataga import shipped
import pytest

from datetime import timezone

from vataga.engine import inbox, report, run, settings
from vataga.engine.decisions import Ask, Step
from tests.engine.test_run import REPOSITORY, TASK, build, journal

QUESTION = {"question": "Cache the result?", "options": [{"id": "cache", "label": "Cache it", "recommended": True}, {"id": "plain", "label": "Do not"}]}
ANSWER = {"option": "cache", "reason": "the spec says repeated calls are common (task body)", "text": "Cache it, keyed by the arguments."}
ANALYSIS = {"question": "Analysis: the choice changes the price of the plan. Recommendation: take the cheaper one.",
            "options": [{"id": "cheap", "label": "Take the cheaper plan", "recommended": True}, {"id": "dear", "label": "Take the dearer plan"}]}
NO_GO = ("no_go", {"findings": ["power(0, 0) is not defined"]})


def configure(engine, tmp_path, text="", name="demo"):
    """The settings with `text` as the repository's own table `[repositories.<name>]`."""
    (tmp_path / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.{name}]\npath = "/x"\n{text}')
    engine.loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def orchestrated(tmp_path, script, text='[repositories.demo.questions]\nanswered_by = "orchestrator"\n'):
    world, agent, engine = build(tmp_path, script)
    configure(engine, tmp_path, text)
    return world, agent, engine


def entries(tmp_path):
    return journal(tmp_path).read()


def until(engine, tmp_path, found, limit=40):
    """Step until `found(decision)` is true; the decisions seen."""
    seen = []
    for _ in range(limit):
        seen.append(run.step(engine, TASK).decision)
        if found(seen[-1]):
            return seen
    raise AssertionError(f"not reached: {seen[-3:]} {entries(tmp_path)[-3:]}")


def roles(agent):
    return [started["role"] for started in agent.started]


def asked(tmp_path):
    return inbox.open_asks(entries(tmp_path))


# ---- the settings

def test_the_shipped_setting_leaves_every_question_to_the_owner():
    loaded = settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR)
    assert loaded.repository_value("demo", "questions.answered_by") == "owner"
    assert loaded.repository_value("demo", "questions.always_owner") == ["money", "keys", "infrastructure", "product"]


def test_the_setting_is_read_per_repository(tmp_path):
    world, agent, engine = build(tmp_path)
    configure(engine, tmp_path, '[repositories.demo.questions]\nanswered_by = "orchestrator"\n[repositories.other]\npath = "/y"\n')
    assert engine.loaded.repository_value("demo", "questions.answered_by") == "orchestrator"
    assert engine.loaded.repository_value("other", "questions.answered_by") == "owner"


def test_the_orchestrator_is_a_role_of_the_settings():
    loaded = settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR)
    base, reviewer = "roles.orchestrator", "roles.reviewer"
    assert loaded.value(f"{base}.verdicts") == ["answer", "escalate", "investigate", "drop"] and loaded.value(f"{base}.passes") == ["answer"]
    assert loaded.value(f"{base}.writes_code") is False
    assert [loaded.value(f"{base}.{key}") for key in ("models", "effort")] == [loaded.value(f"{reviewer}.{key}") for key in ("models", "effort")]


# ---- the owner answers (shipped)

@pytest.mark.parametrize("text", ["", '[repositories.demo.questions]\nanswered_by = "owner"\n'])
def test_with_the_owner_answering_a_question_reaches_the_inbox(tmp_path, text):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION)]}, text)
    until(engine, tmp_path, lambda d: isinstance(d, Ask))
    assert [a["asked"] for a in asked(tmp_path)] == ["worker"] and roles(agent) == ["worker"]


def test_with_the_owner_answering_a_round_limit_reaches_the_inbox(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("done", {})] * 3, "reviewer": [NO_GO] * 3}, "")
    seen = until(engine, tmp_path, lambda d: isinstance(d, Ask))
    assert seen[-1].step == "reviewer: round limit" and "orchestrator" not in roles(agent)


# ---- the orchestrator answers

def test_a_question_of_the_worker_reaches_the_orchestrator_not_the_inbox(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION), ("done", {})], "orchestrator": [("answer", ANSWER)], "reviewer": [("go", {})]})
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "orchestrator")
    run.step(engine, TASK)
    assert roles(agent) == ["worker", "orchestrator"] and asked(tmp_path) == []


def test_the_orchestrators_answer_reaches_the_workers_next_run_with_its_text(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION), ("done", {})], "orchestrator": [("answer", ANSWER)], "reviewer": [("go", {})]})
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    assert roles(agent)[:3] == ["worker", "orchestrator", "worker"] and asked(tmp_path) == []
    assert "Cache it, keyed by the arguments." in agent.started[2]["prompt"] and "Recorded since you last ran" in agent.started[2]["prompt"]


def test_the_orchestrator_is_told_the_question_it_answers(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION), ("done", {})], "orchestrator": [("answer", ANSWER)], "reviewer": [("go", {})]})
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    assert "Cache the result?" in agent.started[1]["prompt"]


def test_the_answer_is_journalled_as_the_orchestrators(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION), ("done", {})], "orchestrator": [("answer", ANSWER)], "reviewer": [("go", {})]})
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    found = [e for e in entries(tmp_path) if e.get("step") == "orchestrator" and "result" in e]
    assert [(e["result"], e["source"], e["role"]) for e in found] == [("answer", "orchestrator", "orchestrator")] and found[0]["data"] == ANSWER


def test_the_orchestrator_runs_again_with_what_it_has_not_seen_yet(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION), ("ask_owner", {**QUESTION, "question": "Second?"}), ("done", {})],
                                                   "orchestrator": [("answer", ANSWER), ("answer", {"text": "second text"})], "reviewer": [("go", {})]})
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    assert roles(agent)[:5] == ["worker", "orchestrator", "worker", "orchestrator", "worker"]
    assert "Cache it, keyed" not in agent.started[3]["prompt"] and "Second?" in agent.started[3]["prompt"]


def test_an_escalation_of_the_reviewer_is_answered_by_the_orchestrator_and_the_reviewer_runs_again(tmp_path):
    script = {"worker": [("done", {})], "reviewer": [("escalate", QUESTION), ("go", {})], "orchestrator": [("answer", {"text": "the spec allows it"})]}
    world, agent, engine = orchestrated(tmp_path, script)
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "checks")
    assert roles(agent) == ["worker", "reviewer", "orchestrator", "reviewer"] and asked(tmp_path) == []
    assert "the spec allows it" in agent.started[3]["prompt"]


def test_an_escalation_opens_one_inbox_item_for_the_owner_with_the_analysis(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION)], "orchestrator": [("escalate", ANALYSIS)]})
    until(engine, tmp_path, lambda d: isinstance(d, Ask))
    found = asked(tmp_path)
    assert [a["asked"] for a in found] == ["orchestrator"] and roles(agent) == ["worker", "orchestrator"]
    question = inbox.asked_question(engine.loaded, entries(tmp_path), found[0])
    assert question.text == ANALYSIS["question"] and [o.id for o in question.options] == ["cheap", "dear"]


def test_the_owners_answer_to_an_escalation_reaches_the_orchestrator_which_passes_it_on_to_the_worker(tmp_path):
    relayed = {"option": "cheap", "text": "go cheap"}
    script = {"worker": [("ask_owner", QUESTION), ("done", {})], "orchestrator": [("escalate", ANALYSIS), ("answer", relayed)], "reviewer": [("go", {})]}
    world, agent, engine = orchestrated(tmp_path, script)
    until(engine, tmp_path, lambda d: isinstance(d, Ask))
    inbox.record_choice(engine, inbox.qid_of(f"{REPOSITORY}#{TASK.name()}", entries(tmp_path)), "cheap", "go cheap")
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    assert roles(agent)[:4] == ["worker", "orchestrator", "orchestrator", "worker"]
    assert "go cheap" in agent.started[2]["prompt"] and "go cheap" in agent.started[3]["prompt"] and asked(tmp_path) == []


@pytest.mark.parametrize("kind", ["money", "keys", "infrastructure", "product"])
def test_a_question_marked_with_a_kind_of_always_owner_goes_straight_to_the_owner(tmp_path, kind):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", {**QUESTION, "kind": kind})]})
    until(engine, tmp_path, lambda d: isinstance(d, Ask))
    assert [a["asked"] for a in asked(tmp_path)] == ["worker"] and roles(agent) == ["worker"]


def test_a_kind_outside_always_owner_goes_to_the_orchestrator(tmp_path):
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", {**QUESTION, "kind": "technical"}), ("done", {})], "orchestrator": [("answer", ANSWER)], "reviewer": [("go", {})]})
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    assert "orchestrator" in roles(agent)


def test_always_owner_is_a_setting(tmp_path):
    text = '[repositories.demo.questions]\nanswered_by = "orchestrator"\nalways_owner = ["design"]\n'
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", {**QUESTION, "kind": "design"})]}, text)
    until(engine, tmp_path, lambda d: isinstance(d, Ask))
    assert roles(agent) == ["worker"]


def test_a_round_limit_of_the_reviewer_goes_to_the_orchestrator(tmp_path):
    script = {"worker": [("done", {})] * 4, "reviewer": [NO_GO] * 3 + [("go", {})], "orchestrator": [("answer", {"option": "one more round", "text": "fix the zero case"})]}
    world, agent, engine = orchestrated(tmp_path, script)
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "checks")
    assert roles(agent) == ["worker", "reviewer"] * 3 + ["orchestrator", "worker", "reviewer"] and asked(tmp_path) == []
    assert "fix the zero case" in agent.started[7]["prompt"]


def test_the_orchestrator_may_accept_a_work_at_the_round_limit(tmp_path):
    script = {"worker": [("done", {})] * 3, "reviewer": [NO_GO] * 3, "orchestrator": [("answer", {"option": "accept", "text": "the findings are nits"})]}
    world, agent, engine = orchestrated(tmp_path, script)
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "checks")
    assert roles(agent)[-1] == "orchestrator" and asked(tmp_path) == []


def test_the_orchestrator_may_stop_a_task_at_the_round_limit(tmp_path):
    script = {"worker": [("done", {})] * 3, "reviewer": [NO_GO] * 3, "orchestrator": [("answer", {"option": "stop", "text": "a dead end"})]}
    world, agent, engine = orchestrated(tmp_path, script)
    seen = until(engine, tmp_path, lambda d: type(d).__name__ == "End")
    assert seen[-1].reason == "stop"


def test_an_orchestrator_that_gives_no_option_sends_the_work_back_for_one_more_round(tmp_path):
    script = {"worker": [("done", {})] * 4, "reviewer": [NO_GO] * 3 + [("go", {})], "orchestrator": [("answer", {"text": "fix the zero case"})]}
    world, agent, engine = orchestrated(tmp_path, script)
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "checks")
    assert roles(agent)[-3:] == ["orchestrator", "worker", "reviewer"]


def test_an_orchestrator_that_escalates_a_round_limit_asks_the_owner(tmp_path):
    script = {"worker": [("done", {})] * 3, "reviewer": [NO_GO] * 3, "orchestrator": [("escalate", ANALYSIS)]}
    world, agent, engine = orchestrated(tmp_path, script)
    until(engine, tmp_path, lambda d: isinstance(d, Ask))
    assert [a["asked"] for a in asked(tmp_path)] == ["orchestrator"]


def test_the_orchestrators_rounds_are_limited_and_then_the_owner_is_asked(tmp_path):
    rounds = 5
    script = {"worker": [("ask_owner", QUESTION)] * (rounds + 2), "orchestrator": [("answer", ANSWER)] * (rounds + 2)}
    world, agent, engine = orchestrated(tmp_path, script)
    until(engine, tmp_path, lambda d: isinstance(d, Ask), 80)
    assert roles(agent).count("orchestrator") == rounds and len(asked(tmp_path)) == 1


# ---- the report

def test_the_report_counts_the_answers_of_the_orchestrator_apart_from_the_owners():
    at = "2026-12-07T10:00:00+00:00"
    found = report.week({"a/b#1": [{"step": "orchestrator", "result": "answer", "source": "orchestrator", "at": at},
                                   {"step": "worker", "result": "retry", "source": "owner", "at": at}]}, "2026-W50", timezone.utc)
    assert found["orchestrator_answers"] == 1 and found["owner_answers"] == 1


# ---- what a role is told

def test_the_history_of_the_orchestrator_starts_after_its_last_run():
    ran = {"step": "orchestrator", "role": "orchestrator", "result": "answer", "source": "orchestrator", "data": {"text": "old"}}
    later = {"step": "worker", "role": "worker", "result": "ask_owner", "source": "role", "data": {"question": "new?"}}
    text = run.history([ran, later], "orchestrator")
    assert "new?" in text and "old" not in text


# ---- any role of the settings may answer (#646)

ADVISOR = ('[repositories.demo.questions]\nanswered_by = "advisor"\n[roles.advisor]\ninstruction = "roles/orchestrator.md"\n'
             'models = ["claude:sonnet"]\neffort = "medium"\nwrites_code = false\nverdicts = ["answer", "escalate"]\npasses = ["answer"]\nrounds = 5\n')


def test_another_role_answers_the_questions_of_a_task(tmp_path):
    script = {"worker": [("ask_owner", QUESTION), ("done", {})], "advisor": [("answer", ANSWER)], "reviewer": [("go", {})]}
    world, agent, engine = orchestrated(tmp_path, script, ADVISOR)
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    assert roles(agent)[:3] == ["worker", "advisor", "worker"] and asked(tmp_path) == []
    found = [e for e in entries(tmp_path) if e.get("step") == "orchestrator" and "result" in e]
    assert [(e["result"], e["source"], e["role"]) for e in found] == [("answer", "advisor", "advisor")]
    assert "Cache it, keyed by the arguments." in agent.started[2]["prompt"]


def test_the_report_counts_the_answers_by_the_role_the_source_carries():
    at = "2026-12-07T10:00:00+00:00"
    found = report.week({"a/b#1": [{"step": "orchestrator", "role": "advisor", "result": "answer", "source": "advisor", "at": at},
                                   {"step": "worker", "role": "worker", "result": "done", "source": "role", "at": at},
                                   {"step": "worker", "result": "retry", "source": "owner", "at": at}]}, "2026-W50", timezone.utc)
    assert found["orchestrator_answers"] == 1 and found["owner_answers"] == 1


@pytest.mark.parametrize("name", ["nobody", "Owner"])
def test_a_name_that_is_no_role_stops_the_load_naming_path_key_and_repository(tmp_path, name):
    world, agent, engine = build(tmp_path)
    with pytest.raises(settings.SettingsError) as error:
        configure(engine, tmp_path, f'[repositories.demo.questions]\nanswered_by = "{name}"\n')
    message = str(error.value)
    assert "questions.answered_by" in message and "demo" in message and name in message and "engine.toml" in message


def test_the_shipped_setting_loads_with_the_owner_answering():
    loaded = settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR)
    assert loaded.value("repository_defaults.questions.answered_by") == "owner"


def test_the_orchestrator_prompt_holds_open_cards(tmp_path):
    from vataga.engine.ports import Task
    world, agent, engine = orchestrated(tmp_path, {"worker": [("ask_owner", QUESTION), ("done", {})], "orchestrator": [("answer", ANSWER)], "reviewer": [("go", {})]})
    engine.tracker.epic_of = lambda number: "E1"
    engine.tracker.epic_members = lambda id: [Task(3, "Add CSV", "open", "Queue"), Task(4, "Old", "closed", None)]
    until(engine, tmp_path, lambda d: isinstance(d, Step) and d.name == "reviewer")
    prompt = agent.started[1]["prompt"]
    assert "## open_cards\n#3 Add CSV (Queue)\n" in prompt and "#4" not in prompt
