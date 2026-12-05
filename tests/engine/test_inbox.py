"""`engine inbox`, `engine answer`, `engine chat`: the owner's side of an ask, read from the journal and the facts.

The outside is the fakes of test_run.py; the journal is a real one in a temporary folder.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

from singlepane.engine import decide, inbox, run, settings
from singlepane.engine.decide import Ask, Step, Workflow
from singlepane.engine.ports import read_facts

def shared_fakes():
    """The fakes of test_run.py, loaded by path: tests/engine is no package."""
    name = "engine_test_run_fakes"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("test_run.py"))
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules[name]


fakes = shared_fakes()
LOADED, NUMBER, TASK, REPOSITORY, SCRIPT = fakes.LOADED, fakes.NUMBER, fakes.TASK, fakes.REPOSITORY, fakes.SCRIPT
build, drive, engine_step, journal, label = fakes.build, fakes.drive, fakes.engine_step, fakes.journal, fakes.label

LIMIT_SCRIPT = {"worker": [("done", {"summary": "round %d" % i}) for i in range(4)],
                "reviewer": [("no_go", {"findings": ["still wrong"]})] * 3}


def at_round_limit(tmp_path):
    world, agent, engine = build(tmp_path, LIMIT_SCRIPT)
    for _ in range(40):
        if isinstance(engine_step(engine).decision, Ask):
            return world, agent, engine
    raise AssertionError("the workflow never asked")


def at_merge_question(tmp_path):
    world, agent, engine = build(tmp_path, SCRIPT)
    drive(engine, 13)
    assert engine_step(engine).decision == decide.Wait("owner yes on merge")
    return world, agent, engine


def next_decision(tmp_path, engine):
    entries = journal(tmp_path).read()
    facts = read_facts(engine.tracker, engine.host, NUMBER, engine.git.branch(None), "main", engine.git)
    return decide.decide(Workflow.from_settings(LOADED, "task", run.STEPS), facts, entries)


def test_the_round_limit_is_an_entry_with_the_three_options_of_the_settings(tmp_path):
    world, agent, engine = at_round_limit(tmp_path)
    item = inbox.find(engine, TASK)
    assert item.reference == f"{REPOSITORY}#{NUMBER}" and item.title == "calc: add power"
    assert item.step == "reviewer: round limit"
    assert item.options == ["one more round", "accept", "stop", "retry"]
    assert "still wrong" in item.output and item.output.startswith("reviewer: no_go")
    assert item.pr is None
    text = "\n".join(inbox.render([item]))
    assert "calc: add power" in text and "one more round, accept, stop" in text and item.reference in text


def test_an_entry_shows_the_pr_link(tmp_path):
    world, agent, engine = at_merge_question(tmp_path)
    item = inbox.find(engine, TASK)
    assert item.pr == "https://pr" and item.step == "owner yes on merge"
    assert item.options == ["yes", "no", "stop", "retry"]     # the routes of the settings, then the inbox actions


def test_one_more_round_sends_the_workflow_back_to_the_worker_at_once(tmp_path):
    world, agent, engine = at_round_limit(tmp_path)
    assert isinstance(next_decision(tmp_path, engine), Ask)
    outcome = inbox.answer(engine, TASK, "one more round")
    assert label(outcome) == ("worker", "started")                  # one `step` ran right away
    entry = [e for e in journal(tmp_path).read() if "answer" in e][0]
    assert (entry["step"], entry["result"], entry["answer"], entry["source"]) == \
           ("reviewer", "round limit", "one more round", "owner")
    assert next_decision(tmp_path, engine) == Step("worker")
    assert inbox.find(engine, TASK) is None                       # answered: no longer in the inbox


def test_an_unknown_option_is_an_error_that_lists_the_options(tmp_path):
    world, agent, engine = at_round_limit(tmp_path)
    before = journal(tmp_path).read()
    with pytest.raises(inbox.AnswerError) as error:
        inbox.answer(engine, TASK, "give up")
    assert "one more round, accept, stop, retry" in str(error.value) and "give up" in str(error.value)
    assert journal(tmp_path).read() == before


def test_an_answer_with_nothing_asked_is_an_error(tmp_path):
    world, agent, engine = build(tmp_path, SCRIPT)
    with pytest.raises(inbox.AnswerError) as error:
        inbox.answer(engine, TASK, "yes")
    assert "nothing" in str(error.value)


def test_yes_on_the_merge_question_merges_on_the_same_head(tmp_path):
    world, agent, engine = at_merge_question(tmp_path)
    outcome = inbox.answer(engine, TASK, "yes")
    assert label(outcome) == ("merge", "ok") and world.merged
    owner = [e for e in journal(tmp_path).read() if e.get("source") == "owner"][0]
    assert owner["step"] == "owner yes on merge" and owner["result"] == "yes" and owner["head"] == world.remote[world.branch]


def test_a_failed_worker_asks_the_owner_and_an_answer_is_the_steps_own_result(tmp_path):
    world, agent, engine = build(tmp_path, {"worker": [("failed", {"reason": "x"}), ("done", {})], "reviewer": [("go", {})]})
    for _ in range(6):
        engine_step(engine)
    item = inbox.find(engine, TASK)
    assert item.step == "worker" and item.options == ["done", "retry", "stop"] and "failed" in item.output
    outcome = inbox.answer(engine, TASK, "done", "I fixed it by hand")
    entry = [e for e in journal(tmp_path).read() if e.get("source") == "owner"][0]
    assert (entry["step"], entry["result"], entry["data"]) == ("worker", "done", {"text": "I fixed it by hand"})
    assert label(outcome)[0] == "reviewer"


def test_no_with_a_text_goes_back_to_the_worker_who_is_told_the_text(tmp_path):
    world, agent, engine = at_merge_question(tmp_path)
    agent.script["worker"] = [("done", {})]
    outcome = inbox.answer(engine, TASK, "no", "rename the flag first")
    assert label(outcome) == ("worker", "started") and not world.merged
    assert "rename the flag first" in agent.started[-1]["prompt"]
    assert inbox.find(engine, TASK) is None


def test_stop_on_the_merge_question_ends_the_task_and_cleans_up(tmp_path):
    world, agent, engine = at_merge_question(tmp_path)
    outcome = inbox.answer(engine, TASK, "stop")
    assert outcome.decision == decide.End("owner yes on merge: stop") and not world.merged and world.cleanups == 1


def failed_worker(tmp_path):
    world, agent, engine = build(tmp_path, {"worker": [("failed", {"reason": "x"}), ("done", {})], "reviewer": [("go", {})]})
    for _ in range(6):
        engine_step(engine)
    return world, agent, engine


def test_retry_runs_the_asked_step_again(tmp_path):
    world, agent, engine = failed_worker(tmp_path)
    assert inbox.find(engine, TASK).step == "worker"
    outcome = inbox.answer(engine, TASK, "retry")
    assert label(outcome) == ("worker", "started") and len(agent.started) == 2
    assert inbox.find(engine, TASK) is None


def test_retry_on_a_round_limit_runs_the_routed_step_again_with_fresh_rounds(tmp_path):
    world, agent, engine = at_round_limit(tmp_path)
    assert label(inbox.answer(engine, TASK, "retry"))[0] == "worker"       # where the reviewer's no_go leads
    assert inbox.find(engine, TASK) is None


def test_stop_ends_any_ask_and_cleans_up(tmp_path):
    world, agent, engine = failed_worker(tmp_path)
    outcome = inbox.answer(engine, TASK, "stop")
    assert isinstance(outcome.decision, decide.End) and world.cleanups == 1
    assert next_decision(tmp_path, engine) == outcome.decision


def test_the_actions_every_entry_gets_are_a_setting(tmp_path):
    world, agent, engine = failed_worker(tmp_path)
    assert LOADED.value("inbox.actions") == ["retry", "stop"]
    engine.loaded = settings.load(None, machine_file="/nonexistent/machine.toml")
    engine.loaded.values["inbox.actions"] = (["stop"], "machine")
    assert inbox.find(engine, TASK).options == ["done", "stop"]
    with pytest.raises(inbox.AnswerError):
        inbox.answer(engine, TASK, "retry")


def test_a_closed_since_the_question_is_not_in_the_inbox(tmp_path):
    world, agent, engine = at_round_limit(tmp_path)
    world.closed = True
    assert inbox.find(engine, TASK) is None


def test_the_inbox_lists_the_asks_of_every_task_in_the_journal(tmp_path):
    world, agent, engine = at_round_limit(tmp_path)
    run.Journal("other/repo", 3, tmp_path / "state").append({"step": "worker", "result": "done", "head": "x", "source": "role"})
    items = inbox.listing(tmp_path / "state", lambda repository: engine if repository == REPOSITORY else None)
    assert [i.reference for i in items] == [f"{REPOSITORY}#{NUMBER}"]


def test_chat_resumes_the_session_of_the_last_role_with_the_chosen_adapter(tmp_path):
    world, agent, engine = at_round_limit(tmp_path)
    workers = [m["handle"] for m in agent.started if m["role"] == "reviewer"]
    assert inbox.chat_argv(engine, TASK) == ["claude", "--resume", "s-" + workers[-1]]
    engine.loaded.values["agent.adapter"] = ("hermes", "machine")          # Hermes: under the profile of the provider
    assert inbox.chat_argv(engine, TASK) == ["hermes", "-p", "claude", "--resume", "s-" + workers[-1]]


def test_chat_without_an_agent_session_is_an_error(tmp_path):
    world, agent, engine = build(tmp_path, SCRIPT)
    with pytest.raises(inbox.AnswerError):
        inbox.chat_argv(engine, TASK)


def test_the_commands_are_wired(tmp_path, monkeypatch, capsys):
    from singlepane import cli
    world, agent, engine = at_round_limit(tmp_path)
    monkeypatch.setattr(run, "connect", lambda loaded, repository: engine)
    monkeypatch.setattr(cli.settings if hasattr(cli, "settings") else __import__("singlepane.engine.settings", fromlist=["x"]),
                        "load", lambda repository, config=None: LOADED)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr("singlepane.engine.journal.state_root", lambda: tmp_path / "state")
    assert cli.main(["engine", "inbox"]) == 0
    assert "one more round, accept, stop, retry" in capsys.readouterr().out
    assert cli.main(["engine", "answer", f"{REPOSITORY}#{NUMBER}", "give up"]) == 2
    assert "one more round, accept, stop, retry" in capsys.readouterr().err
    assert cli.main(["engine", "answer", f"{REPOSITORY}#{NUMBER}", "one more round"]) == 0
    assert capsys.readouterr().out.startswith("step worker")


def test_a_notice_of_journal_zero_is_listed_and_never_answerable(tmp_path):
    from singlepane.engine import api_json
    from singlepane.engine.journal import Journal
    Journal(REPOSITORY, "0", tmp_path / "state").append({"asked": "not updated", "options": {}, "reason": "dirty", "source": "daemon"})
    found = inbox.listing(tmp_path / "state", lambda repository: None)
    assert [(i.reference, i.id, i.title, i.options, i.output) for i in found] == [(f"{REPOSITORY}#0", "0", "daemon", [], "dirty")]
    assert api_json.items(tmp_path / "state", lambda repository: None) == []


def test_an_ask_is_open_until_a_step_or_a_start_follows_it():
    asked = {"asked": "owner yes on merge", "options": {}}
    assert inbox.open_ask([asked]) is asked and inbox.qid_of("a#1", [asked]) == "a#1@0"
    for later in ({"step": "owner yes on merge", "result": "yes"}, {"started": "worker"}):
        assert inbox.open_ask([asked, later]) is None and inbox.qid_of("a#1", [asked, later]) is None
