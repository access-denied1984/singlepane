"""The status effects of a run as rows (core/reactions.py): `human_change`, `status_is`, `owner_item` and `status(op)`
bound by core/status_journal.py, the default rows of `card.changed` and `reconcile.subject`, a run that did not end its
card, and a card the tracker confirmed deleted."""
import dataclasses

import pytest

from singlepane.core import kanban_run, reactions, run_events, status_journal
from singlepane.core.items import Store
from singlepane.settings import config, workflow
from tests.test_status_journal import EVENTS, Tracker, history, items, reload


def project_of(tmp_path, rows=None):
    document = workflow.build(project={"reactions": rows}, project_name="p") if rows else workflow.build()
    return config.Project(name="p", repo=str(tmp_path), key="SP", tracker="forgejo", delivery="pr",
                          statuses=dict(EVENTS), workflow=document)


def world_of(tmp_path, rows=None, **run):
    project = project_of(tmp_path, rows)
    state = tmp_path / "state"
    s = {"id": "SP-7", "ref": "SP-7", "number": 7, "title": "T", "phase": "RUNNING", "tasks": [], **run}
    kanban_run.write(state, s)
    return project, state


def write(world, tracker, event):
    project, state = world
    return status_journal.write_status(project, state, tracker, reload(state), event, EVENTS[event])


def sweep(world, tracker):
    project, state = world
    handlers = run_events.Handlers([project], lambda repo: state, lambda p: tracker, lambda *a, **k: None)
    sent = run_events.enqueue_reconcile([project], lambda repo: state)
    for record in sent:
        handlers.table()["reconcile.subject"](record)
    return sent


# ---- a run that did not end its card

@pytest.mark.parametrize("kind", ["sync", "fix"])
def test_a_sync_or_fix_run_of_an_open_pull_request_that_ended_gets_no_item_and_no_restore(tmp_path, kind):
    world = world_of(tmp_path, kind=kind, phase="SYNCED" if kind == "sync" else "DECLINED", pr_number=9)
    tracker = Tracker("review")
    sweep(world, tracker)
    assert items(world[1]) == [] and tracker.writes == []
    assert not run_events.owes(world[0], reload(world[1]))


def test_a_sync_run_that_wrote_a_status_is_not_restored_either(tmp_path):
    world = world_of(tmp_path, kind="sync", phase="SYNCED", pr_number=9)
    tracker = Tracker("ready")
    write(world, tracker, "started")
    sweep(world, tracker)
    assert tracker.writes == ["working"] and items(world[1]) == []
    assert status_journal.restore(world[0], world[1], tracker, reload(world[1])) == "unchanged"


def test_a_card_run_that_ended_without_a_merge_still_asks_about_a_missing_intent(tmp_path):
    world = world_of(tmp_path, phase="DECLINED")
    tracker = Tracker("working")
    sweep(world, tracker)
    assert [i["id"] for i in items(world[1])] == ["status:no-intent"] and tracker.writes == []


def test_the_run_end_row_restores_the_intent_of_a_card_run_that_ended_not_merged(tmp_path):
    world = world_of(tmp_path)
    tracker = Tracker("ready")
    status_journal.claim(world[1], reload(world[1]), tracker)
    write(world, tracker, "started")
    kanban_run.write(world[1], reload(world[1]), phase="DECLINED")
    sweep(world, tracker)
    assert tracker.cards[7]["status"] == "ready" and reload(world[1])["status_restored"] is True


def test_a_project_row_replacing_the_run_end_rows_leaves_the_card_where_it_is(tmp_path):
    rows = [{"event": "reconcile.subject", "do": ["sync"]}]
    world = world_of(tmp_path, rows)
    tracker = Tracker("ready")
    status_journal.claim(world[1], reload(world[1]), tracker)
    write(world, tracker, "started")
    kanban_run.write(world[1], reload(world[1]), phase="DECLINED")
    sweep(world, tracker)
    assert tracker.cards[7]["status"] == "working" and not run_events.owes(world[0], reload(world[1]))


# ---- the status of a run's end is owed only by a run that ended, and only as the project's row says

NO_END_ROW = {"event": "reconcile.subject", "do": ["sync"]}


def owed(world):
    return world[0], reload(world[1])


def handle(world, tracker, record):
    project, state = world
    handlers = run_events.Handlers([project], lambda repo: state, lambda p: tracker, lambda *a, **k: None)
    handlers.table()[record["kind"]](record)


def pr_closed():
    from singlepane.core import events
    return events.event("github", "pr.closed", "p", "pr:9", {"number": 9}, run="SP-7")


@pytest.mark.parametrize("known", [True, False])
def test_a_restore_in_a_row_that_also_ends_the_run_does_not_run_before_the_run_has_ended(tmp_path, known):
    rows = [{"event": "pr.closed", "do": ["decline", "status(restore_intent)"]}, NO_END_ROW]
    more = {"intent_at_claim": "ready"} if known else {}
    world = world_of(tmp_path, rows, phase="PR_OPEN", pr_number=9, last_written_status="working", **more)
    tracker = Tracker("working")
    handle(world, tracker, pr_closed())
    s = reload(world[1])
    assert s["phase"] == "DECLINED" and not s.get("status_restored")       # not restored, not asked about
    assert tracker.writes == [] and items(world[1]) == []


def test_the_restore_of_a_row_that_ends_the_run_is_made_once_the_run_has_ended(tmp_path):
    rows = [{"event": "pr.closed", "do": ["decline"]},
            {"event": "reconcile.subject", "phases": ["DECLINED"], "do": ["status(restore_intent)"]}]
    world = world_of(tmp_path, rows, phase="PR_OPEN", pr_number=9, last_written_status="working",
                     intent_at_claim="ready")
    tracker = Tracker("working")
    handle(world, tracker, pr_closed())
    assert reload(world[1])["status_restored"] is True and tracker.cards[7]["status"] == "ready"


def test_the_other_actions_of_an_end_row_run_once_on_a_live_run(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(reactions.ACTIONS["record"], "body", lambda context: calls.append(context.phase))
    rows = [{"event": "reconcile.subject", "do": ["record", "status(restore_intent)"]}]
    world = world_of(tmp_path, rows, phase="RUNNING", intent_at_claim="ready", last_written_status="working")
    tracker = Tracker("working")
    sweep(world, tracker)
    assert calls == ["RUNNING"] and tracker.writes == []              # the run has not ended: nothing is restored


def test_a_retry_of_a_deferred_restore_repeats_the_status_and_not_the_other_actions(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(reactions.ACTIONS["record"], "body", lambda context: calls.append(context.phase))
    rows = [{"event": "reconcile.subject", "phases": ["DECLINED"], "do": ["record", "status(restore_intent)"]}]
    world = world_of(tmp_path, rows, phase="DECLINED", intent_at_claim="ready", last_written_status="working")
    sweep(world, Gone(gone=False))
    assert calls == ["DECLINED"] and not reload(world[1]).get("status_restored") and run_events.owes(*owed(world))
    sweep(world, Gone(gone=False))                                    # a second sweep, the restore still deferred
    assert calls == ["DECLINED"] and run_events.owes(*owed(world))
    tracker = Tracker("working")
    sweep(world, tracker)
    assert calls == ["DECLINED"]                                      # the restore alone was retried
    assert tracker.cards[7]["status"] == "ready" and not run_events.owes(*owed(world))


def test_a_run_that_ended_owes_nothing_when_the_project_has_no_row_for_it(tmp_path):
    world = world_of(tmp_path, [NO_END_ROW], phase="DECLINED", intent_at_claim="ready", last_written_status="working")
    tracker = Tracker("working")
    assert not run_events.owes(*owed(world))
    assert run_events.enqueue_reconcile([world[0]], lambda repo: world[1]) == []     # nothing repeats it
    sweep(world, tracker)
    assert tracker.writes == [] and items(world[1]) == []


def test_a_row_whose_predicates_do_not_hold_at_the_end_settles_the_debt(tmp_path):
    rows = [{"event": "reconcile.subject", "phases": ["DECLINED"], "when": ["merged"], "do": ["status(restore_intent)"]}]
    world = world_of(tmp_path, rows, phase="DECLINED", intent_at_claim="ready", last_written_status="working")
    tracker = Tracker("working")
    handlers = run_events.Handlers([world[0]], lambda repo: world[1], lambda p: tracker, lambda *a, **k: None)
    handlers.hand_back(world[0], world[1], reload(world[1]))
    assert tracker.writes == [] and not run_events.owes(*owed(world))
    assert run_events.enqueue_reconcile([world[0]], lambda repo: world[1]) == []


# ---- the human-change rows

def test_the_default_rows_of_the_human_changes_are_in_the_workflow():
    rows = [(r.event, tuple(c.text() for c in r.when), tuple(c.text() for c in r.do))
            for r in workflow.build().reactions if r.event == "card.changed"]
    assert rows == [("card.changed", ("human_change", "status_is(intent)"), ("owner_item(stop_run)", "status(hold)")),
                    ("card.changed", ("human_change", "status_is(closed)"), ("owner_item(stop_run)", "status(hold)")),
                    ("card.changed", ("human_change",), ("status(recompute)",))]


def test_a_human_move_to_the_intent_holds_by_the_default_row(tmp_path):
    world = world_of(tmp_path)
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("idea")
    assert write(world, tracker, "pr_open") == "held"
    assert reload(world[1])["status_held"] == "idea" and [i["id"] for i in items(world[1])] == ["status:idea:1"]


def test_a_human_move_to_another_status_is_recomputed_by_the_default_row(tmp_path):
    world = world_of(tmp_path)
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("blocked")
    assert write(world, tracker, "pr_open") == "written"
    assert items(world[1]) == [] and tracker.cards[7]["status"] == "review"
    assert history(world[1])[1] == ("pr_open:human", "working", "blocked", "human")


def test_a_project_row_decides_what_a_human_move_to_the_intent_does(tmp_path):
    rows = [{"event": "card.changed", "when": ["human_change"], "do": ["status(recompute)"]}]
    world = world_of(tmp_path, rows)
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("idea")
    assert write(world, tracker, "pr_open") == "written"        # nothing holds, nobody is asked
    assert items(world[1]) == [] and tracker.cards[7]["status"] == "review"


def test_a_project_row_can_ask_without_holding(tmp_path):
    rows = [{"event": "card.changed", "when": ["human_change", "status_is(intent)"], "do": ["owner_item(stop_run)"]}]
    world = world_of(tmp_path, rows)
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("idea")
    write(world, tracker, "pr_open")
    assert [i["id"] for i in items(world[1])] == ["status:idea:1"]
    assert not reload(world[1]).get("status_held")
    assert history(world[1])[1] == ("pr_open:human", "working", "idea", "human")      # recorded even so


def test_the_write_action_puts_the_status_of_the_event_over_a_human_move(tmp_path):
    rows = [{"event": "card.changed", "when": ["human_change"], "do": ["status(write)"]}]
    world = world_of(tmp_path, rows)
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("idea")
    write(world, tracker, "pr_open")
    assert tracker.cards[7]["status"] == "review" and items(world[1]) == []


def test_the_merge_is_not_held_by_the_hold_action_but_is_asked_about(tmp_path):
    world = world_of(tmp_path)
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("idea")
    assert write(world, tracker, "merged") == "written"
    assert [i["id"] for i in items(world[1])] == ["status:idea:1"] and not reload(world[1]).get("status_held")


def test_the_status_actions_need_a_row_of_the_journal(tmp_path):
    context = status_journal.Journal(project_of(tmp_path), tmp_path, Tracker(), {"id": "SP-7", "number": 7})
    with pytest.raises(reactions.ReactionError):
        status_journal.do_status(context, "hold")
    assert status_journal.is_human_change(context) is False


# ---- a card the tracker confirmed deleted

class Gone(Tracker):
    def __init__(self, gone=True):
        super().__init__("working")
        self.gone = gone

    def status(self, number):
        raise OSError("404")

    def read_card(self, number):
        from singlepane.ports.tracker import NotFound, Unknown
        return NotFound() if self.gone else Unknown("outage")


def test_a_status_write_to_a_confirmed_deleted_card_is_skipped(tmp_path):
    world = world_of(tmp_path)
    tracker = Gone()
    assert write(world, tracker, "started") == "skipped"
    assert tracker.writes == [] and not reload(world[1]).get("status_write")


def test_an_unreadable_card_that_is_not_confirmed_deleted_is_still_deferred(tmp_path):
    world = world_of(tmp_path)
    assert write(world, Gone(gone=False), "started") == "deferred"


def test_the_restore_of_a_confirmed_deleted_card_is_skipped_and_settled(tmp_path):
    world = world_of(tmp_path, phase="DECLINED", intent_at_claim="ready", last_written_status="working")
    tracker = Gone()
    assert status_journal.restore(world[0], world[1], tracker, reload(world[1])) == "skipped"
    assert reload(world[1])["status_restored"] is True and tracker.writes == [] and items(world[1]) == []


# ---- the order of a row's actions

def test_a_status_action_runs_before_the_action_that_changes_the_phase():
    row = reactions.parse_row({"event": "pr.closed", "do": ["decline", "owner_item(stop_run)", "status(restore_intent)"]})
    assert [call.text() for call in reactions.in_order(row)] == ["status(restore_intent)", "decline", "owner_item(stop_run)"]


def test_a_row_without_a_status_action_keeps_its_order():
    row = reactions.parse_row({"event": "board.task_done", "do": ["deliver", "record"]})
    assert [call.text() for call in reactions.in_order(row)] == ["deliver", "record"]


def test_actions_before_the_phase_change_stay_before_the_status():
    row = reactions.parse_row({"event": "pr.closed", "do": ["owner_item(stop_run)", "decline", "status(hold)"]})
    assert [call.text() for call in reactions.in_order(row)] == ["owner_item(stop_run)", "status(hold)", "decline"]
