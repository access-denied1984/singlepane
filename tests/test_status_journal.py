"""The journal of a run's tracker status writes (core/status_journal.py): intent at claim, a marker around every
write, recovery after a failed write, human changes told apart from our own, the status restored when a run ends
without a merge, and the history that keeps all of it."""
import json

import pytest

from singlepane.core import events, kanban_run, run_events, status_journal
from singlepane.core.items import Store
from singlepane.settings import config

EVENTS = {"started": "working", "fix": "working", "published": "review", "pr_open": "review", "merged": "done"}


class Tracker:
    """A card tracker with one status per card, as `tracker.status` and `tracker.set_status` show it. `lose` makes
    the next write raise without applying it, `land` makes it raise after applying it."""

    def __init__(self, status="ready"):
        self.cards = {7: {"status": status, "state": "open"}}
        self.writes, self.lose, self.land, self.race = [], False, False, None

    def status(self, number):
        return self.cards[number]["status"]

    def issue(self, number):
        return {"number": number, "state": self.cards[number]["state"]}

    def set_status(self, number, slug):
        if self.lose:
            self.lose = False
            raise OSError("tracker down")
        self.writes.append(slug)
        self.cards[number]["status"] = self.race or slug
        self.race = None
        if self.land:
            self.land = False
            raise OSError("tracker answered too late")

    def human(self, status, state="open"):
        self.cards[7].update(status=status, state=state)


@pytest.fixture
def world(tmp_path):
    project = config.Project(name="p", repo=str(tmp_path), key="SP", tracker="ctrln", delivery="pr",
                             statuses=dict(EVENTS))
    state = tmp_path / "state"
    run = {"id": "SP-7", "ref": "SP-7", "number": 7, "title": "T", "phase": "RUNNING", "tasks": []}
    kanban_run.write(state, run)
    return project, state, run


def reload(state):
    """What a restarted process sees: the run as the file holds it."""
    return kanban_run.load(state, "SP-7")


def items(state):
    try:
        return Store(state).read("run:SP-7")["items"]
    except KeyError:
        return []


def write(world, tracker, event, run=None):
    project, state, s = world
    return status_journal.write_status(project, state, tracker, run if run is not None else reload(state), event,
                                       EVENTS[event])


def history(state):
    return [(h["event"], h["before"], h["after"], h["by"]) for h in reload(state)["history"]]


# ---- the claim and the journal of a write

def test_the_claim_stores_the_status_the_card_had(world):
    project, state, s = world
    status_journal.claim(state, s, Tracker("ready"))
    assert reload(state)["intent_at_claim"] == "ready"


def test_a_second_claim_keeps_the_first_intent(world):
    project, state, s = world
    status_journal.claim(state, s, Tracker("ready"))
    status_journal.claim(state, reload(state), Tracker("working"))
    assert reload(state)["intent_at_claim"] == "ready"


def test_a_claim_of_a_tracker_that_cannot_be_read_stores_no_intent(world):
    project, state, s = world
    status_journal.claim(state, s, object())
    assert "intent_at_claim" not in reload(state)


def test_the_marker_is_stored_before_the_write_and_cleared_after_it(world):
    project, state, s = world
    seen = {}

    class Watching(Tracker):
        def set_status(self, number, slug):
            seen.update(reload(state)["status_write"])
            super().set_status(number, slug)

    tracker = Watching("ready")
    assert write(world, tracker, "started") == "written"
    assert seen == {"pending_status": "working", "previous_status": "ready", "event": "started"}
    after = reload(state)
    assert after["last_written_status"] == "working" and after["status_write"] is None
    assert history(state) == [("started", "ready", "working", "singlepane")]


def test_the_history_records_the_time_and_survives_a_restart(world):
    tracker = Tracker("ready")
    write(world, tracker, "started")
    write(world, tracker, "pr_open")
    rows = reload(world[1])["history"]
    assert [r["event"] for r in rows] == ["started", "pr_open"] and all(r["at"] for r in rows)
    assert set(rows[0]) == {"at", "event", "before", "after", "by"}


def test_a_card_that_already_shows_the_status_is_not_written_again(world):
    tracker = Tracker("working")
    assert write(world, tracker, "started") == "unchanged"
    assert tracker.writes == []


# ---- a failed write and a restart

def test_a_failed_write_leaves_the_marker(world):
    tracker = Tracker("ready")
    tracker.lose = True
    with pytest.raises(OSError):
        write(world, tracker, "started")
    assert reload(world[1])["status_write"] == {"pending_status": "working", "previous_status": "ready",
                                                "event": "started"}


def test_after_a_failed_write_that_landed_the_next_write_confirms_it(world):
    tracker = Tracker("ready")
    tracker.land = True
    with pytest.raises(OSError):
        write(world, tracker, "started")
    assert write(world, tracker, "pr_open") == "written"
    assert tracker.writes == ["working", "review"]
    assert history(world[1]) == [("started:confirmed", "ready", "working", "singlepane"),
                                 ("pr_open", "working", "review", "singlepane")]
    assert reload(world[1])["last_written_status"] == "review"


def test_after_a_failed_write_that_landed_the_same_event_again_writes_nothing(world):
    tracker = Tracker("ready")
    tracker.land = True
    with pytest.raises(OSError):
        write(world, tracker, "started")
    assert write(world, tracker, "started") == "unchanged"
    assert tracker.writes == ["working"]


def test_after_a_failed_write_that_did_not_land_the_status_is_recomputed(world):
    tracker = Tracker("ready")
    tracker.lose = True
    with pytest.raises(OSError):
        write(world, tracker, "started")
    assert write(world, tracker, "pr_open") == "written"
    assert tracker.writes == ["review"]
    assert history(world[1]) == [("started:lost", "ready", "ready", "singlepane"),
                                 ("pr_open", "ready", "review", "singlepane")]
    assert reload(world[1])["status_write"] is None


def test_after_a_failed_write_and_another_status_the_change_is_a_human_one(world):
    tracker = Tracker("ready")
    tracker.lose = True
    with pytest.raises(OSError):
        write(world, tracker, "started")
    tracker.human("in qa")
    assert write(world, tracker, "pr_open") == "written"
    assert tracker.writes == ["review"]
    assert history(world[1]) == [("started:human", "ready", "in qa", "human"),
                                 ("pr_open", "in qa", "review", "singlepane")]


def test_after_a_failed_write_and_a_human_move_to_the_intent_the_run_is_held(world):
    tracker = Tracker("ready")
    tracker.lose = True
    with pytest.raises(OSError):
        write(world, tracker, "started")
    tracker.human("idea")
    assert write(world, tracker, "pr_open") == "held"
    assert tracker.writes == [] and [i["id"] for i in items(world[1])] == ["status:idea"]


# ---- human changes

def test_a_status_changed_by_a_human_to_another_execution_status_is_written_back_and_recorded(world):
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("blocked")
    assert write(world, tracker, "pr_open") == "written"
    assert tracker.cards[7]["status"] == "review"
    assert history(world[1])[1:] == [("pr_open:human", "working", "blocked", "human"),
                                     ("pr_open", "blocked", "review", "singlepane")]
    assert items(world[1]) == []


@pytest.mark.parametrize("status", ["ready", "idea", "To Do"])
def test_a_human_move_to_the_intent_asks_the_owner_and_writes_nothing(world, status):
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human(status)
    assert write(world, tracker, "pr_open") == "held"
    assert tracker.cards[7]["status"] == status and tracker.writes == ["working"]
    [item] = items(world[1])
    assert item["status"] == "open" and item["source"] == "status" and "SP-7" in item["text"]
    assert history(world[1])[-1] == ("pr_open:human", "working", status, "human")


def test_a_human_close_asks_the_owner_and_writes_nothing(world):
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("working", state="closed")
    assert write(world, tracker, "pr_open") == "held"
    assert tracker.writes == ["working"] and [i["id"] for i in items(world[1])] == ["status:closed"]
    assert history(world[1])[-1] == ("pr_open:human", "working", "closed", "human")


def test_the_owner_item_and_the_history_are_not_repeated_by_the_next_event(world):
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("idea")
    for event in ("pr_open", "fix", "published"):
        assert write(world, tracker, event) == "held"
    assert len(items(world[1])) == 1 and len(history(world[1])) == 2


def test_the_run_writes_again_once_the_owner_has_closed_the_item(world):
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("idea")
    write(world, tracker, "pr_open")
    Store(world[1]).mark("run:SP-7", "status:idea", "not_doing", "keep going")
    assert write(world, tracker, "pr_open") == "written"
    assert tracker.cards[7]["status"] == "review"


def test_a_hold_ends_when_the_human_moves_the_card_to_an_execution_status(world):
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("idea")
    write(world, tracker, "pr_open")
    tracker.human("working")
    assert write(world, tracker, "pr_open") == "written"


def test_a_race_between_the_read_and_the_write_shows_in_the_history_as_unknown(world):
    tracker = Tracker("ready")
    tracker.race = "blocked"            # the card changed between our read and our write (known limit K1)
    write(world, tracker, "started")
    assert history(world[1]) == [("started", "ready", "working", "singlepane"),
                                 ("started:race", "working", "blocked", "unknown")]


def test_the_merge_writes_the_merged_status_even_over_a_human_close(world):
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("working", state="closed")
    assert write(world, tracker, "merged") == "written"
    assert tracker.cards[7]["status"] == "done" and items(world[1]) == []


def test_a_tracker_that_cannot_be_read_is_written_without_a_journal_of_what_it_showed(world):
    class Blind:
        moves = []

        def set_status(self, number, slug):
            self.moves.append(slug)

    assert write(world, Blind(), "started") == "written"
    assert Blind.moves == ["working"] and history(world[1])[0][3] == "singlepane"


# ---- the end of a run without a merge

def claimed(world, tracker):
    status_journal.claim(world[1], world[2], tracker)
    write(world, tracker, "started")


def test_a_run_that_ends_without_a_merge_puts_the_card_back_to_its_intent(world):
    tracker = Tracker("ready")
    claimed(world, tracker)
    assert status_journal.restore(world[0], world[1], tracker, reload(world[1])) == "written"
    assert tracker.cards[7]["status"] == "ready"
    assert history(world[1])[-1] == ("restored", "working", "ready", "singlepane")
    assert reload(world[1])["status_restored"] is True


def test_the_restore_happens_once(world):
    tracker = Tracker("ready")
    claimed(world, tracker)
    status_journal.restore(world[0], world[1], tracker, reload(world[1]))
    assert status_journal.restore(world[0], world[1], tracker, reload(world[1])) == "unchanged"
    assert tracker.writes == ["working", "ready"]


def test_a_run_that_never_wrote_a_status_restores_nothing(world):
    tracker = Tracker("ready")
    status_journal.claim(world[1], world[2], tracker)
    assert status_journal.restore(world[0], world[1], tracker, reload(world[1])) == "unchanged"
    assert tracker.writes == []


def test_a_run_without_an_intent_leaves_the_status_and_asks_the_owner(world):
    tracker = Tracker("ready")
    write(world, tracker, "started")             # a run of before the journal: no intent_at_claim
    assert status_journal.restore(world[0], world[1], tracker, reload(world[1])) == "held"
    assert tracker.cards[7]["status"] == "working"
    assert [i["id"] for i in items(world[1])] == ["status:no-intent"]
    assert history(world[1])[-1][0] == "restore:no_intent"


def test_the_restore_leaves_a_card_the_human_closed(world):
    tracker = Tracker("ready")
    claimed(world, tracker)
    tracker.human("working", state="closed")
    assert status_journal.restore(world[0], world[1], tracker, reload(world[1])) == "held"
    assert tracker.writes == ["working"]


def test_the_restore_finishes_a_failed_write_first(world):
    tracker = Tracker("ready")
    status_journal.claim(world[1], world[2], tracker)
    tracker.land = True
    with pytest.raises(OSError):
        write(world, tracker, "started")
    status_journal.restore(world[0], world[1], tracker, reload(world[1]))
    assert tracker.cards[7]["status"] == "ready"
    assert ("started:confirmed", "ready", "working", "singlepane") in history(world[1])


# ---- where it is wired

def test_kanban_run_move_goes_through_the_journal(world):
    project, state, s = world
    tracker = Tracker("ready")
    kanban_run.move(project, tracker, s, "started", state_dir=state)
    assert reload(state)["last_written_status"] == "working" and tracker.writes == ["working"]


def test_the_start_of_a_run_stores_the_intent_and_the_ended_run_hands_the_card_back(world, monkeypatch):
    project, state, s = world
    tracker = Tracker("ready")
    status_journal.claim(state, s, tracker)
    kanban_run.move(project, tracker, reload(state), "started", state_dir=state)
    kanban_run.write(state, reload(state), phase="DECLINED")
    handlers = run_events.Handlers([project], lambda repo: state, lambda p: tracker, lambda *a, **k: None)
    handlers.table()["run.resume"](events.event("t", "run.resume", "p", "run:SP-7", {}, run="SP-7"))
    assert tracker.cards[7]["status"] == "ready"


def test_a_merged_run_is_not_handed_back(world):
    project, state, s = world
    tracker = Tracker("ready")
    status_journal.claim(state, s, tracker)
    kanban_run.move(project, tracker, reload(state), "started", state_dir=state)
    kanban_run.move(project, tracker, reload(state), "merged", state_dir=state)
    kanban_run.write(state, reload(state), phase="MERGED")
    handlers = run_events.Handlers([project], lambda repo: state, lambda p: tracker, lambda *a, **k: None)
    handlers.table()["run.resume"](events.event("t", "run.resume", "p", "run:SP-7", {}, run="SP-7"))
    assert tracker.cards[7]["status"] == "done"


# ---- what `singlepane status` shows

def test_the_status_lines_list_human_and_unknown_changes_of_every_run(world):
    project, state, s = world
    tracker = Tracker("ready")
    tracker.race = "blocked"
    write(world, tracker, "started")
    tracker.human("idea")
    write(world, tracker, "pr_open")
    rows = status_journal.summary(state)
    assert [r["run"] for r in rows] == ["SP-7"]
    assert [(h["event"], h["by"]) for h in rows[0]["changes"]] == [("started:race", "unknown"),
                                                                    ("pr_open:human", "human")]
    assert rows[0]["held"] == "idea"
    text = "\n".join(status_journal.lines(rows))
    assert "SP-7" in text and "human" in text and "unknown" in text and "held" in text


def test_a_run_with_only_its_own_writes_is_not_listed(world):
    write(world, Tracker("ready"), "started")
    assert status_journal.summary(world[1]) == []


def test_the_summary_survives_a_corrupt_run_file(world):
    (world[1] / "kanban" / "BAD.json").write_text("{")
    assert status_journal.summary(world[1]) == []


def test_the_status_command_prints_the_changes_of_each_project(world, monkeypatch):
    from types import SimpleNamespace

    from singlepane import cli
    project, state, s = world
    tracker = Tracker("ready")
    write(world, tracker, "started")
    tracker.human("idea")
    write(world, tracker, "pr_open")
    monkeypatch.setattr(cli, "state_dir_of", lambda repo: state)
    lines = cli.card_status_lines(SimpleNamespace(projects={"p": project}))
    assert lines[0].startswith("p/SP-7: card status held at «idea»")
    assert any("pr_open:human working -> idea by human" in line for line in lines)
