"""The owner's queue intents live in the queue store: `sync` never sweeps one, every reader takes the queue from the store
(never from controls.json), `controls set` writes it there, and `doctor` reports a controls file that still has a queue."""
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from singlepane import cli
from singlepane.core import card_poll, controls, doctor, kanban_run, queue_intents, queue_rule, queue_store

import test_queue_tick as ticks

LIVE = json.loads((Path(__file__).resolve().parent / "fixtures" / "controls_live.json").read_text())["queue"]   # the owner's real queue


@pytest.fixture
def store(tmp_path):
    return queue_store.Store(tmp_path / "queue.json")


def test_an_intent_survives_a_sync_that_lists_nothing(store):
    store.set_intents([("card_intent", "a", 5), ("epic_intent", "a", "E")], now=1.0)
    store.add("card", "a", 5, {"number": 5}, now=2.0)
    assert store.sync("a", tuple(queue_store.KINDS), [], now=3.0) == []
    assert [e["id"] for e in store.entries()] == ["card_intent:a:5", "epic_intent:a:E"]


def test_the_intent_of_a_card_and_its_startable_entry_are_two_entries(store):
    store.set_intents([("card_intent", "a", 5)], now=1.0)
    queued = store.sync("a", tuple(queue_store.KINDS), [("card", 5, {"number": 5})], now=2.0)
    assert [e["id"] for e in queued] == ["card:a:5"]
    assert {e["id"] for e in store.entries()} == {"card:a:5", "card_intent:a:5"}


def test_sync_refuses_to_be_given_an_intent_as_work(store):
    with pytest.raises(queue_store.QueueError):
        store.sync("a", tuple(queue_store.KINDS), [("card_intent", 5, {})], now=1.0)


def test_set_intents_replaces_the_list_in_the_owners_order_and_keeps_what_stays(store):
    store.set_intents([("card_intent", "a", 1), ("card_intent", "a", 2)], now=1.0)
    store.add("pr_fix", "a", 9, now=1.0)
    store.set_intents([("card_intent", "a", 2), ("epic_intent", "b", "E"), ("card_intent", "a", 1)], now=5.0)
    assert [(e["id"], e["added_at"]) for e in store.intents()] == [
        ("card_intent:a:2", 1.0), ("epic_intent:b:E", 5.0), ("card_intent:a:1", 1.0)]
    assert "pr_fix:a:9" in {e["id"] for e in store.entries()}


@pytest.mark.parametrize("bad", [[("card_intent", "a", "5")], [("card", "a", 5)], [("epic_intent", "a", " ")],
                                 [("card_intent", "", 5)], [("card_intent", "a", 5), ("card_intent", "a", 5)]])
def test_a_bad_intent_writes_nothing(store, bad):
    store.set_intents([("card_intent", "a", 1)], now=1.0)
    with pytest.raises(queue_store.QueueError):
        store.set_intents(bad, now=2.0)
    assert [e["id"] for e in store.entries()] == ["card_intent:a:1"]


def test_an_intent_never_starts_and_drop_removes_only_it(store):
    store.set_intents([("card_intent", "a", 1)], now=1.0)
    facts = queue_rule.Facts(settings={}, machine_limit=5, project_limits={})
    assert queue_rule.next(store.entries(), [], facts) is None
    assert queue_intents.drop(store, {"kind": "card", "project": "a", "number": 1}) is True
    assert queue_intents.drop(store, {"kind": "card", "project": "a", "number": 1}) is False
    assert store.entries() == []


# the readers return what the file gave

def test_the_store_gives_back_the_live_queue_entry_by_entry(store):
    queue_intents.save(store, LIVE, now=1.0)
    assert queue_intents.load(store) == LIVE


def test_a_bad_queue_is_refused_and_writes_nothing(store):
    queue_intents.save(store, LIVE, now=1.0)
    with pytest.raises(controls.ControlsError):
        queue_intents.save(store, [LIVE[0], dict(LIVE[0])], now=2.0)
    assert queue_intents.load(store) == LIVE


def test_poll_cards_reads_the_queue_from_the_store(tmp_path, monkeypatch):
    queue_intents.save(queue_intents.of_machine(tmp_path / "controls.json"), LIVE, now=1.0)
    given = []
    machine = SimpleNamespace(projects={"alpha": SimpleNamespace(name="alpha", repo=str(tmp_path), poll_every=300, tracker="t")})
    client = SimpleNamespace(read_card=lambda n: None, planning_port=lambda project: None)
    monkeypatch.setattr(cli, "tracker_for", lambda project: client)
    monkeypatch.setattr(cli, "state_dir_of", lambda repo: tmp_path)
    monkeypatch.setattr(card_poll, "run", lambda name, state, read, port, queue, runs, **kw: given.append(queue))
    cli.poll_cards(machine, tmp_path / "mode.json", force=True, now=1000)
    assert given == [controls.project_queue(LIVE, "alpha")]


def test_tick_plans_and_sweeps_the_queue_of_the_store_and_not_of_the_file(tmp_path):
    tick = ticks.Tick(tmp_path, names=("alpha",))
    queue_intents.save(queue_intents.of_machine(tick.controls_file), LIVE, now=1.0)
    tick.controls_file.write_text(json.dumps({"queue": [{"kind": "card", "project": "alpha", "number": 999}]}))
    seen = []
    plan = tick.plan
    tick.plan = lambda port, entries, ways, **kw: seen.append(entries) or plan(port, entries, ways, **kw)
    tick.run()
    assert [e for entries in seen for e in entries] == LIVE


def test_the_sweep_is_given_the_queue_of_the_store_and_not_of_the_file(tmp_path):
    import test_tick_reexec as reexec
    tick = reexec.Tick(tmp_path)
    tick.controls_file.write_text(json.dumps({"queue": [{"kind": "card", "project": "a", "number": 999}]}))
    given = {}
    tick.run(lambda *a, **kw: given.update(kw) or {})
    assert [(e["project"], e["number"]) for e in given["queue"]] == [("a", 1), ("b", 1)]


def test_a_closed_card_leaves_the_store_through_the_plan(tmp_path):
    tick = ticks.Tick(tmp_path, names=("alpha",))
    queue_intents.save(queue_intents.of_machine(tick.controls_file), LIVE, now=1.0)
    plan = tick.plan
    tick.plan = lambda port, entries, ways, **kw: SimpleNamespace(**{**vars(plan(port, entries, ways, **kw)), "finished": [71]})
    tick.run()
    assert [e.get("number") for e in queue_intents.load(queue_intents.of_machine(tick.controls_file))
            if e["kind"] == "card"] == [57, 63, 72]


# the card of the task

def test_an_intent_for_a_card_that_waits_on_a_blocker_survives_the_sync_and_starts_when_the_blocker_merges(tmp_path):
    tick = ticks.Tick(tmp_path, {"a": {"kinds": ["card"]}}, names=("a",))
    ticks.queue(tick, {"kind": "card", "number": 1})
    tick.ready = {1: []}                                    # a blocker holds the card: the plan returns nothing to start
    assert tick.run() == []
    store = queue_intents.of_machine(tick.controls_file)
    assert queue_intents.load(store) == [{"kind": "card", "project": "a", "number": 1}]
    tick.ready = {1: [1]}                                   # the blocker merged
    assert tick.run() == [("card", "a", 1)]


# writers and the file

def test_controls_set_writes_the_queue_to_the_store_and_leaves_the_file_without_one(tmp_path):
    path = tmp_path / "controls.json"
    cli.set_controls(path, json.dumps({"queue": LIVE, "jobs": {"stack_sync": False}}))
    assert queue_intents.load(queue_intents.of_machine(path)) == LIVE
    assert "queue" not in json.loads(path.read_text())
    cli.set_controls(path, json.dumps({"queue": LIVE[:1]}))
    assert queue_intents.load(queue_intents.of_machine(path)) == LIVE[:1]


def test_a_bad_queue_change_writes_neither_file(tmp_path):
    path = tmp_path / "controls.json"
    cli.set_controls(path, json.dumps({"queue": LIVE[:2]}))
    with pytest.raises(controls.ControlsError):
        cli.set_controls(path, json.dumps({"queue": [{"kind": "card"}], "jobs": {"stack_sync": False}}))
    assert queue_intents.load(queue_intents.of_machine(path)) == LIVE[:2]
    assert controls.load(path)["jobs"]["stack_sync"] is True


def test_a_per_project_queue_change_is_refused(tmp_path):
    with pytest.raises(controls.ControlsError):
        cli.set_controls(tmp_path / "controls.json", json.dumps({"queue": [], "project": "a"}), {"a": object()})


def test_controls_show_gives_the_queue_of_the_store(tmp_path, capsys):
    machine = tmp_path / "machine.toml"
    machine.write_text("[pools.c]\nclient = \"claude\"\n[projects.alpha]\nrepo = \"/a\"\nkey = \"A\"\ndelivery = \"push\"\n")
    machine.chmod(0o600)
    queue_intents.save(queue_intents.of_machine(tmp_path / "controls.json"), LIVE, now=1.0)
    assert cli.main(["--config", str(machine), "controls", "show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["queue"] == LIVE


def test_doctor_reports_a_controls_file_that_still_has_a_queue(tmp_path):
    path = tmp_path / "controls.json"
    path.write_text(json.dumps({"queue": LIVE}))
    ok, detail = doctor.controls_queue(path)()
    assert not ok and "queue" in detail
    path.write_text(json.dumps({"jobs": {}}))
    assert doctor.controls_queue(path)()[0]
    assert doctor.controls_queue(tmp_path / "none.json")()[0]
    assert "controls queue" in [name for name, _, _ in doctor.checks(SimpleNamespace(pools={}, projects={}, owner_channel=None), path)]


def test_the_real_pass_hands_the_controls_file_to_the_checks(tmp_path):
    seen = []
    with patch.object(cli, "DOCTOR_LAST", tmp_path / "last.json"), \
            patch.object(cli.doctor, "checks", lambda machine, controls_file=None: seen.append(controls_file) or []):
        cli.doctor_pass(None, False, tmp_path / "controls.json")
    assert seen == [tmp_path / "controls.json"]


# review round: a queue migrated before the switch, the real planner, a write that stops half way

def test_a_queue_migrated_before_the_switch_is_still_read_and_survives_the_sync(tmp_path):
    from singlepane.core import controls_migration
    where = tmp_path
    (where / "controls.json").write_text(json.dumps({"queue": LIVE}))          # the old migration left the file as it was
    ids = [f"{e['kind']}:{e['project']}:{queue_intents.ref_of(e)}" for e in LIVE]
    (where / controls_migration.MARKER).write_text(json.dumps({"queue": ids, "ignored": [], "settings": [], "kept": [],
                                                              "left": [], "backup": "b"}))
    old = queue_store.Store(where / "queue.json")
    old.adopt([(e["kind"], e["project"], queue_intents.ref_of(e)) for e in LIVE], now=1.0)      # `card`/`epic` entries
    store = queue_intents.of_machine(where / "controls.json")
    assert queue_intents.load(store) == LIVE
    for project in {e["project"] for e in LIVE}:
        store.sync(project, tuple(queue_store.KINDS), [], now=2.0)
    assert queue_intents.load(store) == LIVE
    assert {e["kind"] for e in store.entries()} <= {"card_intent", "epic_intent"}      # no leftover startable copy


def test_the_owners_later_change_is_not_overwritten_by_the_upgrade_of_a_migrated_queue(tmp_path):
    from singlepane.core import controls_migration
    where = tmp_path
    (where / "controls.json").write_text("{}")
    ids = [f"{e['kind']}:{e['project']}:{queue_intents.ref_of(e)}" for e in LIVE]
    (where / controls_migration.MARKER).write_text(json.dumps({"queue": ids}))
    store = queue_intents.of_machine(where / "controls.json")
    queue_intents.load(store)                                                    # the upgrade runs once
    queue_intents.save(store, LIVE[:1], now=3.0)
    assert queue_intents.load(queue_intents.of_machine(where / "controls.json")) == LIVE[:1]
    queue_intents.save(store, [], now=4.0)
    assert queue_intents.load(queue_intents.of_machine(where / "controls.json")) == []


def test_a_card_behind_a_blocker_starts_when_the_blocker_merges_with_the_real_planner(tmp_path):
    from fakes.acme_tracker import AcmePort
    from singlepane.core import planning
    fake, real = AcmePort(), planning.plan              # card 3 is blocked by card 2, both to-do
    tick = ticks.Tick(tmp_path, {"a": {"kinds": ["card"]}}, names=("a",))
    tick.plan = lambda port, entries, ways, **kw: real(
        fake, entries, planning.Free(), skip=kw["skip"], busy=kw["busy"], failed=kw["failed"], skip_tags=kw["skip_tags"])
    ticks.queue(tick, {"kind": "card", "number": 3})
    tick.run()
    store = queue_intents.of_machine(tick.controls_file)
    assert tick.events == [] and queue_intents.load(store) == [{"kind": "card", "project": "a", "number": 3}]
    fake.cards[2] = ("done", True, [], [])                  # the blocker merged
    tick.run()
    assert tick.events == [("card", "a", 3)]


def test_a_corrupt_store_stops_a_joint_change_before_the_settings_are_written(tmp_path):
    path = tmp_path / "controls.json"
    (tmp_path / "queue.json").write_text("{not json")
    with pytest.raises(controls.ControlsError):
        cli.set_controls(path, json.dumps({"queue": LIVE, "jobs": {"stack_sync": False}}))
    assert controls.load(path)["jobs"]["stack_sync"] is True


def test_a_settings_error_puts_the_queue_back(tmp_path):
    path = tmp_path / "controls.json"
    cli.set_controls(path, json.dumps({"queue": LIVE[:2]}))
    with pytest.raises(controls.ControlsError):
        cli.set_controls(path, json.dumps({"queue": LIVE[2:3], "approvals": {"merge": "no-such-choice"}}))
    assert queue_intents.load(queue_intents.of_machine(path)) == LIVE[:2]


def test_a_settings_error_keeps_an_intent_a_reaction_added_meanwhile(tmp_path):
    path = tmp_path / "controls.json"
    cli.set_controls(path, json.dumps({"queue": LIVE[:2]}))
    store = queue_intents.of_machine(path)
    real_update = controls.update

    def update_after_a_reaction(*args, **kwargs):       # a reaction enqueues a card between the queue write and the refusal
        store.add("card_intent", "zz", 99, now=5.0)
        return real_update(*args, **kwargs)
    with patch.object(controls, "update", update_after_a_reaction), pytest.raises(controls.ControlsError):
        cli.set_controls(path, json.dumps({"queue": LIVE[2:3], "approvals": {"merge": "no-such-choice"}}))
    assert queue_intents.load(store) == LIVE[:2] + [{"kind": "card", "project": "zz", "number": 99}]


def test_a_settings_error_keeps_an_intent_added_right_after_the_queue_write(tmp_path):
    path = tmp_path / "controls.json"
    cli.set_controls(path, json.dumps({"queue": LIVE[:2]}))
    store = queue_intents.of_machine(path)
    real_swap = type(store).swap_intents

    def swap_then_a_reaction(self, *args, **kwargs):        # a reaction enqueues a card the moment the queue write is done
        result = real_swap(self, *args, **kwargs)
        self.add("card_intent", "zz", 99, now=5.0)
        return result
    with patch.object(type(store), "swap_intents", swap_then_a_reaction), pytest.raises(controls.ControlsError):
        cli.set_controls(path, json.dumps({"queue": LIVE[2:3], "approvals": {"merge": "no-such-choice"}}))
    assert queue_intents.load(store) == LIVE[:2] + [{"kind": "card", "project": "zz", "number": 99}]


def test_a_settings_error_gives_a_reaction_intent_its_mark_back(tmp_path):
    path = tmp_path / "controls.json"
    store = queue_intents.of_machine(path)
    queue_intents.save(store, [{"kind": "card", "project": "a", "number": 5, "origin": "reaction"}], now=0.0)
    with pytest.raises(controls.ControlsError):
        cli.set_controls(path, json.dumps({"queue": [{"kind": "card", "project": "a", "number": 5}],
                                           "approvals": {"merge": "no-such-choice"}}))
    assert queue_intents.load(store) == [{"kind": "card", "project": "a", "number": 5, "origin": "reaction"}]


def test_a_card_a_reaction_asked_for_keeps_its_mark_through_the_store(tmp_path):
    store = queue_intents.of_machine(tmp_path / 'controls.json')
    queue_intents.save(store, [{'kind': 'card', 'project': 'a', 'number': 5, 'origin': 'reaction'},
                               {'kind': 'card', 'project': 'a', 'number': 6}], now=0.0)
    assert queue_intents.load(store) == [{'kind': 'card', 'project': 'a', 'number': 5, 'origin': 'reaction'},
                                         {'kind': 'card', 'project': 'a', 'number': 6}]
    queue_intents.update(store, lambda q: [{**e, 'origin': 'reaction'} if e['number'] == 6 else e for e in q], now=1.0)
    assert [e.get('origin') for e in queue_intents.load(store)] == ['reaction', 'reaction']
