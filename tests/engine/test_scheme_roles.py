"""Role and ask nodes of a scheme in the runner and the inbox (singlepane/engine/run.py, inbox.py).

The workflow is `probe` of test_scheme_run.py; `renamed` gives a role node an id that is not its role's name.
"""
import pytest

from singlepane.engine import inbox, providers, run
from tests.engine.test_run import Crash
from tests.engine.test_scheme_run import MERGE_ASK, PROBE, REF, journal, probe, steps, to_the_merge_ask

LIMIT_ASK = "reviewer: round limit"
ASK_NODE = f'[workflows."probe".nodes."{MERGE_ASK}"]\nkind = "ask"\n'
NO_GO = ("no_go", {"findings": ["not defined"]})


def renamed(role, node, text=PROBE):
    """The probe with the node of `role` named `node`."""
    for old, new in ((f"nodes.{role}]", f'nodes."{node}"]'), (f'next = "{role}"', f'next = "{node}"'), (f'from = "{role}"', f'from = "{node}"'),
                     (f'to = "{role}"', f'to = "{node}"'), (f"visits('{role}')", f"visits('{node}')")):
        text = text.replace(old, new)
    return text


def until(engine, found):
    """Step until a step journals an entry that satisfies `found`."""
    count = len(journal(engine))
    for _ in range(30):
        run.step(engine, REF)
        entries = journal(engine)
        if any(map(found, entries[count:])):
            return
        count = len(entries)
    raise AssertionError(f"not reached: {journal(engine)}")


def to_the_limit_ask(engine):
    until(engine, lambda e: e.get("asked") == LIMIT_ASK)


def of(engine, node):
    """The `(started entries, result entries)` of `node`."""
    return ([e for e in journal(engine) if e.get("started") == node], [e for e in journal(engine) if e.get("step") == node])


def limited(tmp_path, rounds, verdicts):
    script = {"worker": [("done", {})] * 5, "reviewer": list(verdicts)}
    return probe(tmp_path, PROBE + f"\n[roles.reviewer]\nrounds = {rounds}\n", script)


# ---- roles

def test_a_role_node_records_role_and_the_model_of_its_role(tmp_path):
    text = renamed("worker", "build") + '\n[roles.worker]\neffort = "high"\n'
    world, agent, engine = probe(tmp_path, text)
    chosen = []
    engine.choose = lambda role, loaded, now: chosen.append(role) or providers.Pick(f"claude:{role}-model")
    until(engine, lambda e: e.get("step") == "build")
    started, results = of(engine, "build")
    assert chosen == ["worker"]
    assert [(a["role"], a["effort"], a["model"]) for a in agent.started] == [("worker", "high", "claude:worker-model")]
    assert [e["role"] for e in started] == ["worker", "worker"] and not any("via" in e for e in started + results)
    assert [(e["role"], e["result"], e["model"]) for e in results] == [("worker", "done", "claude:worker-model")]


def test_a_role_is_told_what_was_recorded_since_its_role_last_ran(tmp_path):
    script = {"worker": [("done", {"note": "first run"}), ("done", {})], "reviewer": [NO_GO]}
    world, agent, engine = probe(tmp_path, renamed("worker", "build"), script)
    until(engine, lambda e: e.get("step") == "build" and len(of(engine, "build")[1]) == 2)
    prompt = agent.started[-1]["prompt"]
    assert "not defined" in prompt and "first run" not in prompt


def test_an_excursion_step_writes_via_on_its_started_and_result_entries(tmp_path):
    world, agent, engine = probe(tmp_path, renamed("worker", "build"))
    world.merge_conflict = True
    until(engine, lambda e: e.get("step") == "build")
    started, results = of(engine, "build")
    assert [(e["role"], e["via"]) for e in started + results] == [("worker", "conflict")] * 3


def test_an_excursion_keeps_its_via_when_the_result_is_read_after_a_restart(tmp_path):
    world, agent, engine = probe(tmp_path)
    world.merge_conflict = True
    world.crash = "after_agent_start"
    with pytest.raises(Crash):
        steps(engine, 10)
    world.crash = None
    run.step(engine, REF)
    assert [(e["role"], e["via"]) for e in of(engine, "worker")[1]] == [("worker", "conflict")]


def test_the_host_of_a_merge_is_no_excursion(tmp_path):
    world, agent, engine = probe(tmp_path)
    to_the_merge_ask(engine)
    inbox.record(engine, REF, "yes")
    steps(engine, 1)
    started, results = of(engine, "merge")
    assert [e.get("via") for e in started] == [None, "host"] and [e.get("via") for e in results] == [None]


def test_a_role_question_of_a_node_named_other_than_its_role_is_answered_by_a_retry_of_the_node(tmp_path):
    asking = {"question": "Which key?", "options": [{"id": "staging", "label": "The staging key"}]}
    world, agent, engine = probe(tmp_path, renamed("worker", "do: build"), {"worker": [("ask_owner", asking), ("done", {})]})
    until(engine, lambda e: e.get("asked") == "do: build")
    assert inbox.find(engine, REF).question.text == "Which key?"
    inbox.record_choice(engine, inbox.qid_of(REF.text(), journal(engine)), "staging", None)
    assert journal(engine)[-1]["step"] == "do: build"
    assert steps(engine, 1) == [("do: build", "started")]


# ---- asks

def test_an_ask_records_text_options_and_recommended_once(tmp_path):
    world, agent, engine = probe(tmp_path, PROBE.replace(ASK_NODE, f'{ASK_NODE}text = "Merge it?"\nrecommended = "yes"\n'))
    to_the_merge_ask(engine)
    steps(engine, 2)
    asked = [e for e in journal(engine) if "asked" in e]
    head = world.remote[world.branch]
    assert [{k: v for k, v in e.items() if k != "at"} for e in asked] == [
        {"asked": MERGE_ASK, "options": ["yes", "no", "stop"], "text": "Merge it?", "recommended": "yes", "head": head,
         "commit": "c1", "per": asked[0]["per"], "source": "engine"}]
    item = inbox.find(engine, REF)
    assert item.recommended == "yes" and item.options[:3] == ["yes", "no", "stop"]


def test_an_answer_to_an_ask_node_is_shape_c_and_the_next_step_follows(tmp_path):
    world, agent, engine = probe(tmp_path)
    to_the_merge_ask(engine)
    asked = inbox.open_ask(journal(engine))
    inbox.record(engine, REF, "yes", "go on")
    entry = {k: v for k, v in journal(engine)[-1].items() if k != "at"}
    assert entry == {"step": MERGE_ASK, "result": "yes", "head": asked["head"], "commit": asked["commit"], "per": asked["per"],
                     "data": {"text": "go on"}, "source": "owner"}
    assert steps(engine, 1) == [("merge", "ok")]


def test_an_answer_to_a_limit_ask_zeroes_the_count(tmp_path):
    world, agent, engine = limited(tmp_path, 2, [NO_GO] * 4)
    to_the_limit_ask(engine)
    inbox.record(engine, REF, "one more round")
    assert journal(engine)[-1]["step"] == LIMIT_ASK and journal(engine)[-1]["result"] == "one more round"
    before = len(journal(engine))
    until(engine, lambda e: e.get("step") == "reviewer")
    assert steps(engine, 1) == [("worker", "started")]       # one visit since the answer: no second question
    assert not [e for e in journal(engine)[before:] if "asked" in e]


def test_retry_of_a_limit_ask_runs_its_role_again(tmp_path):
    world, agent, engine = limited(tmp_path, 1, [NO_GO, ("go", {})])
    to_the_limit_ask(engine)
    inbox.record(engine, REF, "retry")
    entry = journal(engine)[-1]
    assert (entry["step"], entry["result"], entry["action"]) == (LIMIT_ASK, "retry", "retry")
    assert steps(engine, 2) == [("reviewer", "started"), ("reviewer", "go")]


@pytest.mark.parametrize("node, asked", [("push", "push: gave up"), ("task status: done", "task status: done: gave up")])
def test_an_action_on_a_question_about_a_node_is_written_for_the_node(tmp_path, node, asked):
    world, agent, engine = probe(tmp_path)
    steps(engine, 1)
    run.Journal(engine.repository, REF.name(), engine.state).append({"asked": asked, "options": {}, "head": None, "source": "daemon"})
    assert "retry" in inbox.find(engine, REF).options
    inbox.record(engine, REF, "retry")
    assert journal(engine)[-1]["step"] == node


def test_the_owner_answer_for_another_head_is_refused_as_stale(tmp_path):
    world, agent, engine = probe(tmp_path)
    to_the_merge_ask(engine)
    qid = inbox.qid_of(REF.text(), journal(engine))
    world.remote[world.branch] = "other"
    with pytest.raises(inbox.AnswerError, match="stale: head"):
        inbox.answer_qid(engine, qid, "yes")
    assert not [e for e in journal(engine) if e.get("step") == MERGE_ASK]


def test_the_last_output_while_a_role_runs_is_the_last_result_not_its_start(tmp_path):
    world, agent, engine = probe(tmp_path, renamed("worker", "build"))
    until(engine, lambda e: e.get("started") == "build" and "handle" in e)
    assert inbox.last_output(engine, journal(engine)) == ""
    until(engine, lambda e: e.get("started") == "reviewer" and "handle" in e)
    assert inbox.last_output(engine, journal(engine)).startswith("build: done ")


def test_the_live_check_values_of_a_role_are_hidden_for_a_node_named_other_than_it(tmp_path):
    value = "not-a-real-value-42"
    (tmp_path / "value").write_text(value + "\n")
    repository = f'live_check = {{ roles = ["worker"], env = {{ PROBE_KEY = "{{file:{tmp_path / "value"}}}" }} }}\n'
    world, agent, engine = probe(tmp_path, renamed("worker", "build"), {"worker": [("done", {"said": value})]}, repository)
    agent.start = lambda *a, env=None, **k: type(agent).start(agent, *a, **k)
    agent.result = lambda handle, hidden=None: agent.done[handle]
    hidden = []
    agent.scrub = lambda handle, **k: hidden.append(k.get("hidden")) or True
    until(engine, lambda e: e.get("started") == "build" and "handle" in e)
    entries = journal(engine)
    assert run.scrub_stopped(engine, entries, {"stopping": [{"step": "build", "handle": entries[-1]["handle"]}]})
    assert hidden == [[value]]
    run.step(engine, REF)
    assert of(engine, "build")[1][0]["result"] == "done" and value not in str(journal(engine))


# ---- a role named by a setting

BY_SETTING = PROBE.replace('role = "worker"', 'role = "{setting:questions.answered_by}"', 1)
ANSWERED_BY = '[repositories.demo.questions]\nanswered_by = "orchestrator"\n'
STANDS_IN = '[roles.orchestrator]\nverdicts = ["answer", "done", "split", "ask_owner", "investigate", "drop"]\npasses = ["done"]\n'


def test_a_role_node_runs_the_role_its_setting_names(tmp_path):
    world, agent, engine = probe(tmp_path, BY_SETTING + STANDS_IN, {"orchestrator": [("done", {})], "reviewer": [("go", {})]}, ANSWERED_BY)
    chosen = []
    engine.choose = lambda role, loaded, now: chosen.append(role) or providers.Pick(f"claude:{role}-model")
    until(engine, lambda e: e.get("step") == "worker")
    started, results = of(engine, "worker")
    assert chosen == ["orchestrator"]
    assert [e["role"] for e in started + results] == ["orchestrator"] * len(started + results)
    assert [(e["result"], e["source"]) for e in results] == [("done", "orchestrator")]


def test_a_role_without_the_verdicts_the_routes_need_fails_the_load(tmp_path):
    with pytest.raises(Exception) as found:
        probe(tmp_path, BY_SETTING, repository=ANSWERED_BY)
    message = " ".join(map(str, [found.value, *found.value.others]))
    assert "workflows.probe.nodes.worker" in message and "questions.answered_by" in message and "split" in message and "demo" in message


def test_a_node_with_a_plain_role_name_works_as_before(tmp_path):
    world, agent, engine = probe(tmp_path, PROBE, repository=ANSWERED_BY)
    until(engine, lambda e: e.get("step") == "worker")
    assert [e["role"] for e in of(engine, "worker")[1]] == ["worker"]
