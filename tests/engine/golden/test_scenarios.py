"""The scenario player and the synthetic journals of `task`: each scenario replayed on the live engine equals its committed journal."""
import json
import re

import pytest

from singlepane.engine import run
from tests.engine.golden import corpus, oracle, scenarios, scenarios_task, world
from tests.engine.golden.project import project
from tests.engine.golden.scenarios import Move, Scenario, normalise, play

HERE = corpus.JOURNALS.parent
NAMES = [
    "usual", "review-no-go-twice", "reviewer-limit-more", "reviewer-limit-accept", "reviewer-limit-stop", "worker-limit-stop",
    "checks-failed", "push-moved", "push-changed", "merge-behind", "merge-changed-in-epic", "base-conflict-resolved",
    "conflict-limit-more", "conflict-limit-stop", "conflict-worker-limit", "retarget-after-blocker-merged", "redo-base-moved",
    "split-yes", "split-no", "blocked-then-free", "closed-by-hand", "owner-no", "owner-stop", "owner-retry",
    "crash-after-role-start", "crash-merge-started", "epic-member-skips-statuses", "threads-hold-merge"]


def committed(name):
    return corpus.read(corpus.JOURNALS / "task" / f"{name}.jsonl")


def all_journals():
    return {name: committed(name) for name in NAMES}


def test_the_scenarios_of_task_are_the_ones_the_card_names():
    assert [s.name for s in scenarios_task.SCENARIOS] == NAMES
    assert all(s.workflow == "task" and 8 <= len(s.moves) <= 20 for s in scenarios_task.SCENARIOS)


@pytest.mark.parametrize("name", NAMES)
def test_every_scenario_replays_to_its_committed_journal(name):
    scenario = next(s for s in scenarios_task.SCENARIOS if s.name == name)
    assert committed(name), f"{name}: no committed journal"
    assert project(play(scenario)) == project(committed(name))


def test_every_route_of_the_frozen_task_workflow_occurs():
    journals = all_journals()
    entries = [e for found in journals.values() for e in found]
    for key, target in oracle.workflow("task").on.items():
        if key.startswith("base conflict"):
            continue
        step, _, result = key.partition(": ")
        assert any(e.get("asked") == key or (e.get("step") == step and e.get("result") == result) for e in entries), key
        for option in (target["ask"] if isinstance(target, dict) else ()):
            assert any(e.get("step") == step and e.get("answer") == option and e.get("result") == result for e in entries), (key, option)


def test_every_started_has_a_result_or_a_crash_scenario():
    for name, entries in all_journals().items():
        started = [e["started"] for e in entries if "started" in e]
        done = {e["step"] for e in entries if "step" in e} | {e["aborted"] for e in entries if "aborted" in e}      # an aborted step is answered, too
        assert name.startswith("crash") or all(step in done for step in started), name


def test_every_fake_method_a_scenario_calls_has_a_line_in_recordings():
    text = (HERE / "RECORDINGS.md").read_text()
    called = set()
    for scenario in scenarios_task.SCENARIOS:
        called |= world.calls_of(scenario)
    assert called
    assert [name for name in sorted(called) if f"`{name}`" not in text] == []


def test_the_source_of_the_journals_is_a_commit_per_workflow():
    lines = (corpus.JOURNALS / "SOURCE").read_text().splitlines()
    assert any(re.fullmatch(r"task [0-9a-f]{40}", line) for line in lines)


def test_the_generator_refuses_to_regenerate_journals(tmp_path, monkeypatch):
    from tests.engine.golden import generate
    monkeypatch.setattr(corpus, "JOURNALS", tmp_path)
    (tmp_path / "task").mkdir()
    (tmp_path / "task" / "usual.jsonl").write_text("{}\n")
    with pytest.raises(SystemExit, match="not regenerated"):
        generate.write("task")


def test_normalise_replaces_handles_sessions_uuids_and_times():
    entries = [{"started": "worker", "handle": "0123456789abcdef0123456789abcdef", "at": "2026-01-01T00:00:00+00:00"},
              {"step": "worker", "result": "done", "session": "s-0123456789abcdef0123456789abcdef", "data": {"x": "0123456789abcdef0123456789abcdef"}},
              {"started": "reviewer", "handle": "fedcba9876543210fedcba9876543210", "at": "2026-01-01T00:00:05+00:00"}]
    found = normalise(entries)
    assert [e.get("handle") for e in found if "handle" in e] == ["<handle 1>", "<handle 2>"]
    assert found[1]["session"] == "<session>" and found[1]["data"] == {"x": "<uuid>"} and all(e.get("at", "<at>") == "<at>" for e in found)
    assert entries[0]["handle"].startswith("0123")                  # the argument is not changed


def test_play_keeps_the_time_of_every_entry_and_a_crash_move_swallows_the_crash():
    found = play(Scenario("t", "task", (Move("step", 3), Move("crash", "after_agent_start"), Move("step"))))
    assert found and all("at" in e for e in found)
    assert any(e.get("started") == "worker" for e in found)


def test_play_takes_the_step_function_it_is_given():
    seen = []
    play(Scenario("t", "task", (Move("step", 2),)), step=lambda engine, ref: seen.append(ref) or run.step(engine, ref))
    assert len(seen) == 2


def test_an_unknown_move_kind_is_refused():
    with pytest.raises(ValueError):
        play(Scenario("t", "task", (Move("dance"),)))
