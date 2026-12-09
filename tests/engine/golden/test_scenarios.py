"""The scenario player and the synthetic journals of `task`: each scenario replayed on the live engine equals its committed journal."""
import json
import re

import pytest

from singlepane.engine import run
from tests.engine.golden import corpus, oracle, scenarios, scenarios_epic, scenarios_local, scenarios_pr, scenarios_task, world
from tests.engine.golden.project import project
from tests.engine.golden.scenarios import Move, Scenario, normalise, play

HERE = corpus.JOURNALS.parent
NAMES = [
    "usual", "review-no-go-twice", "reviewer-limit-more", "reviewer-limit-accept", "reviewer-limit-stop", "worker-limit-stop",
    "checks-failed", "push-moved", "push-changed", "merge-behind", "merge-changed-in-epic", "base-conflict-resolved",
    "conflict-limit-more", "conflict-limit-stop", "conflict-worker-limit", "retarget-after-blocker-merged", "redo-base-moved",
    "split-yes", "split-no", "blocked-then-free", "closed-by-hand", "owner-no", "owner-stop", "owner-retry",
    "crash-after-role-start", "crash-merge-started", "epic-member-skips-statuses", "threads-hold-merge"]

LOCAL_NAMES = ["usual", "checks-changed", "merge-behind", "merge-changed", "checkout-busy-then-free", "owner-no", "reviewer-limit-more", "base-conflict"]

EPIC_NAMES = ["usual", "members-not-ready-then-ready", "merge-behind", "merge-changed", "checks-changed", "base-conflict-retry", "base-conflict-stop",
              "tasks-status-partial-then-ok", "close-tasks-limit-more", "owner-no", "owner-stop"]
EPIC_WORKFLOWS = {"epic local": EPIC_NAMES, "epic": [*EPIC_NAMES, "push-moved"]}      # the epic over the code host has the push of the branch too
EVERY_EPIC = [(workflow, name) for workflow, names in EPIC_WORKFLOWS.items() for name in names]


PR_NAMES = {
    "pr review": ["usual-posted", "skip", "owner-no", "post-stale-then-redone", "post-closed", "new-head-starts-round-2",
                  "reviewed-by-hand-starts-none", "crash-after-post"],
    "pr comments": ["usual", "review-no-go", "checks-failed", "push-moved", "push-changed", "owner-no-on-push", "owner-no-on-reply",
                    "reply-stale", "reply-closed", "new-comments-start-round-2", "fixer-limit", "reviewer-limit-accept", "base-conflict",
                    "no-comments-no-round"],
    "mention": ["seen", "deleted-first", "edited-no-second-entry", "crash-after-ask"]}
# an entry each scenario must have written (all the keys equal), and how many such entries there are
MARKS = {
    ("pr review", "usual-posted"): ({"step": "post review", "result": "ok"}, 1), ("pr review", "skip"): ({"step": "pr reviewer", "result": "skip"}, 1),
    ("pr review", "owner-no"): ({"step": "owner yes on review", "result": "no"}, 1),
    ("pr review", "post-stale-then-redone"): ({"step": "post review", "result": "stale"}, 1),
    ("pr review", "post-closed"): ({"ended": "task closed"}, 1), ("pr review", "new-head-starts-round-2"): ({"step": "post review", "result": "ok"}, 2),
    ("pr review", "crash-after-post"): ({"step": "post review", "result": "ok", "data": {"review": "1"}}, 1),
    ("pr comments", "usual"): ({"step": "reply in threads", "result": "ok"}, 1), ("pr comments", "review-no-go"): ({"step": "reviewer", "result": "no_go"}, 1),
    ("pr comments", "checks-failed"): ({"step": "checks", "result": "failed"}, 1), ("pr comments", "push-moved"): ({"step": "push", "result": "moved"}, 1),
    ("pr comments", "push-changed"): ({"step": "push", "result": "changed"}, 1),
    ("pr comments", "owner-no-on-push"): ({"step": "owner yes on push", "result": "no"}, 1),
    ("pr comments", "owner-no-on-reply"): ({"step": "owner yes on reply", "result": "no"}, 1),
    ("pr comments", "reply-stale"): ({"step": "reply in threads", "result": "stale"}, 1), ("pr comments", "reply-closed"): ({"ended": "task closed"}, 1),
    ("pr comments", "new-comments-start-round-2"): ({"step": "pr branch", "result": "ok"}, 2),
    ("pr comments", "fixer-limit"): ({"step": "fixer", "answer": "one more round", "result": "round limit"}, 1),
    ("pr comments", "reviewer-limit-accept"): ({"step": "reviewer", "answer": "accept", "result": "round limit"}, 1),
    ("pr comments", "base-conflict"): ({"aborted": "merge base"}, 1),
    ("mention", "seen"): ({"step": "inbox entry", "result": "seen"}, 1), ("mention", "deleted-first"): ({"ended": "task closed"}, 1),
    ("mention", "edited-no-second-entry"): ({"asked": "inbox entry"}, 1), ("mention", "crash-after-ask"): ({"asked": "inbox entry"}, 1)}
EMPTY = {("pr review", "reviewed-by-hand-starts-none"), ("pr comments", "no-comments-no-round")}      # a round that starts none writes nothing
SCENARIOS_PR = {s.name: s for s in scenarios_pr.SCENARIOS}
EVERY_PR = [(workflow, name) for workflow, names in PR_NAMES.items() for name in names]


def committed(name, workflow="task"):
    return corpus.read(corpus.JOURNALS / workflow / f"{name}.jsonl")


def all_journals():
    return {name: committed(name) for name in NAMES}


def test_the_scenarios_of_task_are_the_ones_the_card_names():
    assert [s.name for s in scenarios_task.SCENARIOS] == NAMES
    assert all(s.workflow == "task" and 8 <= len(s.moves) <= 20 for s in scenarios_task.SCENARIOS)


@pytest.mark.parametrize("name", NAMES)
def test_every_scenario_replays_to_its_committed_journal(name):
    scenario = next(s for s in scenarios_task.SCENARIOS if s.name == name)
    assert committed(name), f"{name}: no committed journal"
    played, record = without_options(project(play(scenarios_task.on_the_scheme(scenario)))), without_options(project(committed(name)))
    if name in scenarios_task.DIVERGES:      # the worker of the conflict runs once more where the old record merges the base
        at = scenarios_task.DIVERGES[name]
        assert played[:at] == record[:at] and played[at:at + 3] == scenarios_task.EXTRA_WORKER
        assert played[at + 3:] == (record[at:] if name == "conflict-worker-limit" else [])
        return
    assert played == record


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


def without_options(rows):
    return [(kind, node, ()) if kind == "asked" else (kind, node, result) for kind, node, result in rows]


def test_the_scenarios_of_task_local_are_the_ones_the_card_names():
    assert [s.name for s in scenarios_local.SCENARIOS] == LOCAL_NAMES
    assert all(s.workflow == "task local" and 8 <= len(s.moves) <= 24 for s in scenarios_local.SCENARIOS)


@pytest.mark.parametrize("name", LOCAL_NAMES)
def test_every_task_local_scenario_replays_to_its_committed_journal(name):
    scenario = next(s for s in scenarios_local.SCENARIOS if s.name == name)
    assert committed(name, "task local"), f"{name}: no committed journal"
    played, record = without_options(project(play(scenarios_local.on_the_scheme(scenario)))), without_options(project(committed(name, "task local")))
    if name in scenarios_local.ON_THE_SCHEME:      # the scheme engine since task 34 takes another road in the middle: the start and the end are the record's
        assert played[:21] == record[:21] and played[23:] == record[21:]      # up to the first merge of the base, and from the worker on
        assert played[21:23] == [('started', 'merge base', None), ('step', 'merge base', 'ok')]      # the base merged once more, by the edge after the `redo` excursion
        assert record[17:21] == [('started', 'merge locally', None), ('step', 'merge locally', 'behind'), ('started', 'merge base', None), ('step', 'merge base', 'ok')]
        return
    assert played == record


def test_task_local_records_the_options_of_the_ask_of_the_merge():
    scenario = next(s for s in scenarios_local.SCENARIOS if s.name == "usual")
    assert [row[2] for row in project(play(scenario)) if row[:2] == ("asked", "owner yes on merge")] == [("no", "stop", "yes")]


def test_every_route_of_the_frozen_task_local_workflow_occurs():
    """The routes, not every option of an ask: eight scenarios name what `task local` adds (the answers to the limits are those of `task`)."""
    entries = [e for name in LOCAL_NAMES for e in committed(name, "task local")]
    for key in oracle.workflow("task local").on:
        if key.startswith("base conflict"):
            continue
        step, _, result = key.partition(": ")
        assert any(e.get("asked") == key or (e.get("step") == step and e.get("result") == result) for e in entries), key


def test_every_started_of_task_local_has_a_result():
    for name in LOCAL_NAMES:
        entries = committed(name, "task local")
        started = [e["started"] for e in entries if "started" in e]
        done = {e["step"] for e in entries if "step" in e} | {e["aborted"] for e in entries if "aborted" in e}
        assert all(step in done for step in started), name


def test_every_fake_method_a_task_local_scenario_calls_has_a_line_in_recordings():
    text = (HERE / "RECORDINGS.md").read_text()
    called = set()
    for scenario in scenarios_local.SCENARIOS:
        called |= world.calls_of(scenarios_local.on_the_scheme(scenario))
    assert {"Git.prepare_merge", "Git.apply_merge", "Git.main_checkout", "Git.checkout_busy", "Command.start"} <= called
    assert [name for name in sorted(called) if f"`{name}`" not in text] == []


@pytest.mark.parametrize("workflow", EPIC_WORKFLOWS)
def test_the_scenarios_of_an_epic_workflow_are_the_ones_the_card_names(workflow):
    found = scenarios_epic.scenarios(workflow)
    assert [s.name for s in found] == EPIC_WORKFLOWS[workflow]
    assert all(s.workflow == workflow and 5 <= len(s.moves) <= 24 for s in found)


@pytest.mark.parametrize("workflow,name", EVERY_EPIC)
def test_every_epic_scenario_replays_to_its_committed_journal(workflow, name):
    scenario = next(s for s in scenarios_epic.scenarios(workflow) if s.name == name)
    assert committed(name, workflow), f"{workflow}/{name}: no committed journal"
    played, record = without_options(project(play(scenarios_epic.on_the_scheme(scenario)))), without_options(project(committed(name, workflow)))
    # the answer to the conflict of the base is the result of an ask node since task 35; the old engine recorded it as the owner's action
    record = [("step", node, result) if (kind, node) == ("action", "base conflict") else (kind, node, result) for kind, node, result in record]
    if (workflow, name) in scenarios_epic.ON_THE_SCHEME:
        assert record[9:13] == [('started', 'merge locally', None), ('step', 'merge locally', 'behind'), ('started', 'merge base', None), ('step', 'merge base', 'ok')]
        assert played == [*record[:13], ('started', 'merge base', None), ('step', 'merge base', 'ok'), *record[13:]]      # the base merged once more
        return
    assert played == record


@pytest.mark.parametrize("workflow", EPIC_WORKFLOWS)
def test_an_epic_workflow_records_the_options_of_the_ask_of_the_merge(workflow):
    scenario = next(s for s in scenarios_epic.scenarios(workflow) if s.name == "usual")
    assert [row[2] for row in project(play(scenario)) if row[:2] == ("asked", "owner yes on merge")] == [("no", "stop", "yes")]


@pytest.mark.parametrize("workflow", EPIC_WORKFLOWS)
def test_every_route_of_the_frozen_epic_workflow_occurs(workflow):
    """The routes, but the limits: the card names `close tasks`; the limits of `merge base` and `tasks status: done` are those of `task`; and `push: changed`
    (the owner's yes on a push: the epic has none)."""
    entries = [e for name in EPIC_WORKFLOWS[workflow] for e in committed(name, workflow)]
    for key, target in oracle.workflow(workflow).on.items():
        if (key.endswith("round limit") and not key.startswith("close tasks")) or key == "push: changed":
            continue
        step, _, result = key.rpartition(": ") if ": " in key else (key, "", "")
        assert any(e.get("asked") == key or (e.get("step") == step and e.get("result") == result) for e in entries), key
        for option in (target["ask"] if isinstance(target, dict) and "limit" not in key else ()):
            assert any(e.get("step") == step and e.get("answer") == option for e in entries), (key, option)


def test_the_epic_over_the_code_host_opens_a_pr_and_merges_it():
    entries = committed("usual", "epic")
    assert [e["result"] for e in entries if e.get("step") in ("open PR", "merge")] == ["ok", "ok"]
    assert {e.get("step") for e in entries if "step" in e} >= {"push", "checks", "open PR", "merge"}


@pytest.mark.parametrize("workflow,name", EVERY_EPIC)
def test_every_started_of_an_epic_workflow_has_a_result(workflow, name):
    entries = committed(name, workflow)
    started = [e["started"] for e in entries if "started" in e]
    done = {e["step"] for e in entries if "step" in e} | {e["aborted"] for e in entries if "aborted" in e}
    assert all(step in done for step in started), (workflow, name)


@pytest.mark.parametrize("workflow", EPIC_WORKFLOWS)
def test_every_fake_method_an_epic_scenario_calls_has_a_line_in_recordings(workflow):
    text = (HERE / "RECORDINGS.md").read_text()
    called = set()
    for scenario in scenarios_epic.scenarios(workflow):
        called |= world.calls_of(scenarios_epic.on_the_scheme(scenario))
    assert [name for name in sorted(called) if f"`{name}`" not in text] == []


def test_the_scenarios_of_the_pr_workflows_and_mention_are_the_ones_the_card_names():
    found = {}
    for scenario in scenarios_pr.SCENARIOS:
        found.setdefault(scenario.workflow, []).append(scenario.name)
    assert found == PR_NAMES


MOVED = {"pr review", "mention", "pr comments"}      # played by the scheme engine since tasks 32 and 33: the old engine's journals record no options of its asks


# Scenarios whose scheme run takes another road than the old engine's record, and why; the start and the last question are still the record's.
DIVERGED = {("pr comments", "push-changed"): "the old engine ran the reviewer and the checks again for the edited commit before the push, the scheme's push says `changed` first",
            ("pr comments", "fixer-limit"): "the owner's `one more round` is a visit of the fixer, which comes after the fixer's run for the conflict"}


SCHEME_ROWS = {("pr comments", "push-changed"): [('started', 'pr branch', None),
        ('step', 'pr branch', 'ok'),
        ('started', 'merge base', None),
        ('step', 'merge base', 'ok'),
        ('started', 'fixer', None),
        ('started', 'fixer', None),
        ('step', 'fixer', 'done'),
        ('started', 'reviewer', None),
        ('started', 'reviewer', None),
        ('step', 'reviewer', 'go'),
        ('started', 'checks', None),
        ('step', 'checks', 'none'),
        ('asked', 'owner yes on push', ()),
        ('step', 'owner yes on push', 'yes'),
        ('started', 'push', None),
        ('step', 'push', 'changed'),
        ('started', 'fixer', None),
        ('started', 'fixer', None),
        ('step', 'fixer', 'done'),
        ('started', 'reviewer', None),
        ('started', 'reviewer', None),
        ('step', 'reviewer', 'go'),
        ('started', 'checks', None),
        ('step', 'checks', 'none'),
        ('asked', 'owner yes on push', ())],
               ("pr comments", "fixer-limit"): [('started', 'pr branch', None),
        ('step', 'pr branch', 'ok'),
        ('started', 'merge base', None),
        ('step', 'merge base', 'ok'),
        ('started', 'fixer', None),
        ('started', 'fixer', None),
        ('step', 'fixer', 'done'),
        ('started', 'reviewer', None),
        ('started', 'reviewer', None),
        ('step', 'reviewer', 'no_go'),
        ('started', 'fixer', None),
        ('started', 'fixer', None),
        ('step', 'fixer', 'done'),
        ('started', 'reviewer', None),
        ('started', 'reviewer', None),
        ('step', 'reviewer', 'no_go'),
        ('started', 'fixer', None),
        ('started', 'fixer', None),
        ('step', 'fixer', 'done'),
        ('started', 'reviewer', None),
        ('started', 'reviewer', None),
        ('step', 'reviewer', 'go'),
        ('started', 'checks', None),
        ('step', 'checks', 'none'),
        ('asked', 'owner yes on push', ()),
        ('started', 'merge base', None),
        ('asked', 'fixer: round limit', ()),
        ('action', 'fixer', 'one more round'),
        ('started', 'fixer', None),
        ('started', 'fixer', None),
        ('step', 'fixer', 'done'),
        ('started', 'merge base', None),
        ('step', 'merge base', 'ok'),
        ('started', 'fixer', None),
        ('started', 'fixer', None),
        ('step', 'fixer', 'done'),
        ('started', 'reviewer', None),
        ('started', 'reviewer', None),
        ('step', 'reviewer', 'go'),
        ('started', 'checks', None),
        ('step', 'checks', 'none'),
        ('asked', 'owner yes on push', ())]}


@pytest.mark.parametrize("workflow,name", EVERY_PR)
def test_every_pr_scenario_replays_to_its_committed_journal(workflow, name):
    scenario = next(s for s in scenarios_pr.SCENARIOS if (s.workflow, s.name) == (workflow, name))
    assert (corpus.JOURNALS / workflow / f"{name}.jsonl").exists(), f"{workflow}/{name}: no committed journal"
    assert bool(committed(name, workflow)) != ((workflow, name) in EMPTY)
    played, record = project(play(scenario)), project(committed(name, workflow))
    if (workflow, name) in DIVERGED:
        now, then = without_options(played), without_options(record)
        assert now[:14] == then[:14] and now[-2:] == then[-2:]
        assert now == SCHEME_ROWS[(workflow, name)]      # the road the scheme takes in the middle
        return
    assert (without_options(played) == without_options(record)) if workflow in MOVED else played == record


@pytest.mark.parametrize("workflow,name,node,options", [("pr review", "usual-posted", "owner yes on review", ("no", "yes")),
                                                        ("mention", "seen", "inbox entry", ("seen",))])
def test_a_moved_workflow_records_the_options_of_its_ask_node(workflow, name, node, options):
    scenario = next(s for s in scenarios_pr.SCENARIOS if (s.workflow, s.name) == (workflow, name))
    assert [row[2] for row in project(play(scenario)) if row[:2] == ("asked", node)] == [options]


@pytest.mark.parametrize("workflow,name", sorted(MARKS))
def test_every_pr_scenario_shows_what_it_is_named_for(workflow, name):
    mark, count = MARKS[workflow, name]
    found = [e for e in committed(name, workflow) if all(e.get(key) == value for key, value in mark.items())]
    assert len(found) == count, mark


@pytest.mark.parametrize("name", PR_NAMES["mention"])
def test_a_mention_asks_once_whatever_happens_to_the_comment(name):
    assert len([e for e in committed(name, "mention") if "asked" in e]) == 1


def test_a_scenario_that_starts_a_role_ends_it_or_crashes_in_the_pr_workflows():
    for workflow, name in EVERY_PR:
        entries = committed(name, workflow)
        started = [e["started"] for e in entries if "started" in e]
        done = {e["step"] for e in entries if "step" in e} | {e["aborted"] for e in entries if "aborted" in e}
        assert name.startswith("crash") or all(step in done for step in started), (workflow, name)


def test_every_fake_method_a_pr_scenario_calls_has_a_line_in_recordings():
    text = (HERE / "RECORDINGS.md").read_text()
    called = set()
    for scenario in scenarios_pr.SCENARIOS:
        called |= world.calls_of(scenario)
    assert {"Host.post_review", "Host.reply", "Tracker.mention"} <= called
    assert [name for name in sorted(called) if f"`{name}`" not in text] == []


def test_every_fake_method_a_scenario_calls_has_a_line_in_recordings():
    text = (HERE / "RECORDINGS.md").read_text()
    called = set()
    for scenario in scenarios_task.SCENARIOS:
        called |= world.calls_of(scenarios_task.on_the_scheme(scenario))
    assert called
    assert [name for name in sorted(called) if f"`{name}`" not in text] == []


def test_the_source_of_the_journals_is_a_commit_per_workflow():
    lines = (corpus.JOURNALS / "SOURCE").read_text().splitlines()
    for workflow in ("task", "task local", "epic local", "epic", "pr review", "pr comments", "mention"):
        assert any(re.fullmatch(workflow + r" [0-9a-f]{40}", line) for line in lines), workflow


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
