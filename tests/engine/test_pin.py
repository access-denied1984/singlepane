"""The pin: the copy of a scheme's structure a round keeps in its journal (singlepane/engine/pin.py)."""
import copy

from singlepane.engine import pin
from singlepane.engine.journal import Journal
from singlepane.engine.ports import Facts, Task
from singlepane.engine.scheme import body, parse
from tests.engine.golden import oracle


def table(target="done"):
    return {
        "start": "work",
        "nodes": {
            "work": {"kind": "role", "role": "worker", "next": "review"},
            "review": {"kind": "role", "role": "reviewer", "passes": ["go"]},
            "done": {"kind": "end"},
            "other": {"kind": "end"},
        },
        "edges": {"review: go": {"from": "review", "to": target, "when": "result == 'go'"}},
    }


def scheme(target="done"):
    return parse("task", table(target))


def journal(tmp_path, current):
    return pin.PinnedJournal(Journal("r", "t", root=tmp_path), current)


def step(name="worker"):
    return {"step": name, "result": "done", "head": "h1", "source": "role"}


def test_the_first_append_of_a_round_writes_the_pin_first(tmp_path):
    j = journal(tmp_path, lambda: scheme())
    j.append(step())
    entries = j.read()
    assert [("step" in e) for e in entries] == [False, True]
    assert entries[0]["scheme"]["body"] == body(scheme())
    assert entries[0]["scheme"]["registry"] == pin.REGISTRY
    assert pin.pin_of(entries) == entries[0]["scheme"]


def test_a_second_append_writes_no_second_pin(tmp_path):
    j = journal(tmp_path, lambda: scheme())
    j.append(step())
    j.append(step("review"))
    assert sum("scheme" in e for e in j.read()) == 1


def test_a_new_round_after_ended_writes_a_new_pin(tmp_path):
    current = [scheme()]
    j = journal(tmp_path, lambda: current[0])
    j.append(step())
    j.append({"ended": "done"})
    current[0] = scheme("other")
    j.append(step())
    entries = j.read()
    assert sum("scheme" in e for e in entries) == 2
    assert pin.pinned_scheme("task", pin.pin_of(entries)).edges[0].to == "other"


def test_an_ended_entry_alone_opens_no_round(tmp_path):
    j = journal(tmp_path, lambda: scheme())
    j.append({"ended": "done"})
    assert [("scheme" in e) for e in j.read()] == [False]


def test_no_current_scheme_writes_no_pin(tmp_path):
    j = journal(tmp_path, lambda: None)
    j.append(step())
    assert len(j.read()) == 1


def test_the_journal_attributes_are_forwarded(tmp_path):
    j = journal(tmp_path, lambda: scheme())
    assert j.path == Journal("r", "t", root=tmp_path).path


def test_pin_of_ignores_an_owner_repin_record_without_a_body():
    record = pin.pin_record(scheme())
    entries = [{"scheme": record}, step(), {"repin": "owner", "scheme": {"name": "task"}}]
    assert pin.pin_of(entries) == record
    assert pin.pin_of([{"repin": "owner", "scheme": {"name": "task"}}, step()]) is None
    assert pin.pin_of([]) is None


def test_pin_of_looks_only_since_the_last_ended():
    entries = [{"scheme": pin.pin_record(scheme())}, step(), {"ended": "done"}, step()]
    assert pin.pin_of(entries) is None


def test_the_pin_body_decides_not_the_current_scheme():
    record = pin.pin_record(scheme("done"))
    edited = scheme("other")
    assert pin.differs(record, edited) is True
    assert pin.differs(record, scheme("done")) is False
    assert pin.differs(None, edited) is False
    assert pin.pinned_scheme("task", record).edges[0].to == "done"


def test_refusal_is_none_for_a_pin_this_engine_runs():
    assert pin.refusal(pin.pin_record(scheme())) is None


def test_refusal_for_a_higher_registry_and_for_a_missing_fact_or_action():
    record = pin.pin_record(scheme())
    higher = {**record, "registry": pin.REGISTRY + 1}
    assert "registry" in pin.refusal(higher)

    fact_body = copy.deepcopy(record["body"])
    fact_body["edges"]["review: go"]["when"] = "no_such_fact > 1"
    assert "no_such_fact" in pin.refusal({**record, "body": fact_body})

    call_body = copy.deepcopy(record["body"])
    call_body["interrupts"] = {"i": {**next(iter(call_body["interrupts"].values()), {}), "phase": "first", "when": "no_such_call('x')",
                                     "to": "done", "order": 0, "return_": False, "via": "", "after_abort": "", "reset_on": None}}
    assert "no_such_call" in pin.refusal({**record, "body": call_body})

    action_body = copy.deepcopy(record["body"])
    action_body["nodes"]["act"] = {**action_body["nodes"]["done"], "kind": "action", "do": "no such action"}
    assert "no such action" in pin.refusal({**record, "body": action_body})


def test_the_frozen_old_decider_ignores_scheme_records():
    workflow = oracle.workflow("task")
    facts = Facts(task=Task(1, "a task", "open", None), head="h1", base="master", pr=None, checks="none", closed=False)
    plain = [{"step": "take task", "result": "ok", "head": None, "source": "role"}]
    record = pin.pin_record(scheme())
    marked = [{"scheme": record, "at": "t"}] + plain + [{"repin": "owner", "scheme": {"name": "task"}, "at": "t"}]
    assert "step" not in marked[0]
    assert oracle.as_tuple(oracle.decide(workflow, facts, marked)) == oracle.as_tuple(oracle.decide(workflow, facts, plain))
