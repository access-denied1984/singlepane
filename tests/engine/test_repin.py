"""The owner's `repin` of a task asking under an older pin (singlepane/engine/repin.py)."""
import pytest

from singlepane import cli
from singlepane.engine import inbox, pin, repin, run, settings
from singlepane.engine.decide import Workflow
from singlepane.engine.scheme import digest, parse
from singlepane.engine.scheme_flow import SchemeFlow
from tests.engine.test_replay import FakeLive
from tests.engine.test_report import week
from tests.engine.test_run import LOADED, NUMBER, REPOSITORY, TASK, build, journal
from tests.engine.golden import oracle

REF = f"{REPOSITORY}#{NUMBER}"


def scheme(extra=None, ask="check"):
    nodes = {ask: {"kind": "ask", "options": ["yes", "no"]}, "done": {"kind": "end", "reason": "done"}, **(extra or {})}
    return parse("task", {"start": ask, "nodes": nodes, "edges": {"go": {"from": ask, "to": "done"}}, "interrupts": {}})


OLD, NEW = scheme(), scheme({"extra": {"kind": "end", "reason": "extra"}})


def asking(tmp_path, pinned=OLD, current=NEW, ask="check", before=()):
    """A task asking `ask` under the pin of `pinned` while the settings hold `current`."""
    world, agent, engine = build(tmp_path, {}, workflow=SchemeFlow(current, FakeLive(), False))
    j = journal(tmp_path)
    j.append({"scheme": pin.pin_record(pinned)})
    for entry in before:
        j.append(entry)
    j.append({"asked": ask, "options": ["yes", "no"], "head": "h1", "source": "engine"})
    return engine, j


def test_repin_moves_a_task_to_the_new_scheme_and_is_journalled(tmp_path):
    engine, j = asking(tmp_path)
    assert repin.repin(engine, TASK) == {"hash": digest(NEW), "differs": True}
    record, new = j.read()[-2:]
    assert {k: v for k, v in record.items() if k != "at"} == {"action": "repin", "source": "owner", "scheme": {"hash": digest(NEW)}}
    assert new["scheme"] == pin.pin_record(NEW)
    assert pin.pin_of(j.read()) == pin.pin_record(NEW)
    assert len(inbox.open_asks(j.read())) == 1          # the question stays open


def test_repin_with_the_same_structure_writes_nothing(tmp_path):
    engine, j = asking(tmp_path, current=OLD)
    before = j.read()
    assert repin.repin(engine, TASK) == {"hash": digest(OLD), "differs": False}
    assert j.read() == before


def test_repin_on_a_task_that_is_not_asking(tmp_path):
    world, agent, engine = build(tmp_path, {}, workflow=SchemeFlow(NEW, FakeLive(), False))
    journal(tmp_path).append({"scheme": pin.pin_record(OLD)})
    with pytest.raises(inbox.AnswerError, match="nothing is asked"):
        repin.repin(engine, TASK)
    assert len(journal(tmp_path).read()) == 1


def test_repin_refuses_when_the_asked_node_is_gone(tmp_path):
    engine, j = asking(tmp_path, current=scheme(ask="other"))
    before = j.read()
    with pytest.raises(inbox.AnswerError, match="check"):
        repin.repin(engine, TASK)
    assert j.read() == before


def test_repin_refuses_when_a_started_node_is_gone(tmp_path):
    engine, j = asking(tmp_path, before=[{"started": "work", "handle": "h", "source": "engine"}])
    with pytest.raises(inbox.AnswerError, match="work"):
        repin.repin(engine, TASK)


def test_repin_is_not_counted_as_an_owner_answer_in_the_report():
    at = "2026-12-02T10:00:00+00:00"
    entries = [{"at": at, "asked": "check", "options": {}}, {"at": at, "action": "repin", "source": "owner", "scheme": {"hash": "x"}}]
    assert week(entries)["owner_answers"] == 0


def test_the_cli_calls_repin(tmp_path, monkeypatch, capsys):
    engine, j = asking(tmp_path)
    monkeypatch.setattr(run, "connect", lambda loaded, repository: engine)
    monkeypatch.setattr(settings, "load", lambda repository, config=None: LOADED)
    assert cli.main(["engine", "repin", REF]) == 0
    assert "repinned" in capsys.readouterr().out
    assert pin.pin_of(j.read()) == pin.pin_record(NEW)
    assert cli.main(["engine", "repin", REF]) == 0
    assert "already" in capsys.readouterr().out
    assert cli.main(["engine", "repin", f"{REPOSITORY}#99"]) == 2


def test_repin_is_offered_only_when_the_pin_differs(tmp_path):
    engine, j = asking(tmp_path)
    asked = inbox.open_asks(j.read())[0]
    assert "repin" in inbox.actions_of(engine, inbox.workflow_of(engine, TASK), asked, j.read())
    engine.workflow = SchemeFlow(OLD, FakeLive(), False)
    assert "repin" not in inbox.actions_of(engine, inbox.workflow_of(engine, TASK), asked, j.read())


def test_an_old_format_workflow_is_not_offered_repin(tmp_path):
    world, agent, engine = build(tmp_path, {}, workflow=Workflow.from_settings(oracle.settings(), "task", run.STEPS, REPOSITORY))
    j = journal(tmp_path)
    j.append({"scheme": pin.pin_record(OLD)})
    j.append({"asked": "merge", "options": {}, "head": "h1", "source": "engine"})
    assert "repin" not in inbox.actions_of(engine, inbox.workflow_of(engine, TASK), inbox.open_asks(j.read())[0], j.read())
