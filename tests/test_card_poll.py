"""The tracker poll as an event source: the snapshot of the watched cards, the diff of two polls as `card.*` events,
the order of append and snapshot, and what a poll watches."""
import json

import pytest

from singlepane.core import card_poll, events
from singlepane.ports.tracker import Found, NotFound, Unknown, card_record


def record(number=1, **more):
    base = dict(state="open", title="T", body="B", labels=["a"], depends_on=[], status="ready", updated="u1")
    return card_record(number, **{**base, **more})


class Tracker:
    """What the tracker answers for each card; a card not set is `not_found`."""

    def __init__(self, **cards):
        self.cards = {int(k.lstrip("c")): v for k, v in cards.items()}
        self.asked = []

    def read(self, number):
        self.asked.append(number)
        return self.cards.get(number, NotFound())


def run(tmp_path, tracker, epic=(), held=()):
    return card_poll.poll("p", tmp_path, tracker.read, set(epic), set(held))


def kinds(tmp_path):
    return [(e["kind"], e["subject"], e["data"]) for e in events.read(tmp_path)[0]]


def snapshot(tmp_path):
    return json.loads((tmp_path / "card-snapshot.json").read_text())["cards"]


def seen(*cards):
    return Tracker(**{f"c{r['number']}": Found(r) for r in cards})


def test_the_first_poll_only_learns_the_snapshot(tmp_path):
    assert run(tmp_path, seen(record(1), record(2)), epic={1, 2}) == []
    assert kinds(tmp_path) == []
    assert set(snapshot(tmp_path)) == {"1", "2"}


def test_a_poll_with_nothing_changed_gives_no_event(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    assert run(tmp_path, seen(record(1)), epic={1}) == []


def test_closing_a_card_is_card_closed_with_its_reason(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, seen(record(1, state="closed", state_reason="completed", status=None)), epic={1})
    [(kind, subject, data)] = kinds(tmp_path)
    assert (kind, subject) == ("card.closed", "card:1")
    assert (data["number"], data["state"], data["state_reason"]) == (1, "closed", "completed")
    assert snapshot(tmp_path)["1"]["state"] == "closed"


def test_reopening_a_card_is_a_change_of_state(tmp_path):
    run(tmp_path, seen(record(1, state="closed", state_reason="completed")), epic={1})
    run(tmp_path, seen(record(1, state="open", updated="u2")), epic={1})
    [(kind, _, data)] = kinds(tmp_path)
    assert kind == "card.changed" and set(data["fields"]) == {"state", "state_reason", "updated"}


@pytest.mark.parametrize("change, fields", [
    ({"title": "T2"}, ["title_sha", "updated"]), ({"body": "B2"}, ["body_sha", "updated"]),
    ({"labels": ["a", "b"]}, ["labels", "updated"]), ({"depends_on": [5]}, ["depends_on", "updated"]),
    ({"status": "working"}, ["status", "updated"]), ({"order": 1.5}, ["order", "updated"]),
    ({"title": "T2", "body": "B2"}, ["title_sha", "body_sha", "updated"])])
def test_an_edit_is_card_changed_naming_what_differs(tmp_path, change, fields):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, seen(record(1, updated="u2", **change)), epic={1})
    [(kind, subject, data)] = kinds(tmp_path)
    assert (kind, subject, data["number"], data["fields"]) == ("card.changed", "card:1", 1, fields)
    assert data["status"] == change.get("status", "ready") and data["state"] == "open"


def test_a_new_update_stamp_alone_is_card_changed_naming_updated(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, seen(record(1, updated="u2")), epic={1})
    [(kind, _, data)] = kinds(tmp_path)
    assert (kind, data["fields"], data["updated"]) == ("card.changed", ["updated"], "u2")


def test_a_new_card_of_a_queued_epic_is_card_changed_new(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, seen(record(1), record(2)), epic={1, 2})
    [(kind, subject, data)] = kinds(tmp_path)
    assert (kind, subject, data["fields"]) == ("card.changed", "card:2", ["new"])


def test_a_card_known_only_as_held_by_a_run_is_not_new(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, seen(record(1), record(9)), epic={1}, held={9})
    assert kinds(tmp_path) == [] and "9" in snapshot(tmp_path)


def test_a_card_deleted_with_access_ok_is_card_deleted_once(tmp_path):
    run(tmp_path, seen(record(1), record(2)), epic={1, 2})
    run(tmp_path, seen(record(1)), epic={1, 2})
    assert [(k, s) for k, s, _ in kinds(tmp_path)] == [("card.deleted", "card:2")]
    assert "2" not in snapshot(tmp_path)
    run(tmp_path, seen(record(1)), epic={1, 2})
    assert len(kinds(tmp_path)) == 1


def test_an_unknown_read_gives_no_event_and_keeps_the_card_in_the_snapshot(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, Tracker(c1=Unknown("404 and the repository does not read")), epic={1})
    assert kinds(tmp_path) == [] and snapshot(tmp_path)["1"] == record(1)


def test_a_deletion_is_still_found_after_an_unknown_poll(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, Tracker(c1=Unknown("down")), epic={1})
    run(tmp_path, Tracker(), epic={1})
    assert [k for k, _, _ in kinds(tmp_path)] == ["card.deleted"]


def test_an_unknown_new_card_gives_no_event_now_and_new_when_it_reads(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, Tracker(c1=Found(record(1)), c2=Unknown("down")), epic={1, 2})
    assert kinds(tmp_path) == []
    run(tmp_path, seen(record(1), record(2)), epic={1, 2})
    assert [(k, d["fields"]) for k, _, d in kinds(tmp_path)] == [("card.changed", ["new"])]


def test_a_card_that_leaves_the_watch_but_still_reads_leaves_the_snapshot_without_an_event(tmp_path):
    run(tmp_path, seen(record(1), record(2)), epic={1, 2})
    tracker = seen(record(1), record(2))
    run(tmp_path, tracker, epic={1})
    assert kinds(tmp_path) == [] and set(snapshot(tmp_path)) == {"1"}
    assert 2 in tracker.asked                                   # it was asked about, not dropped unseen


def test_a_card_gone_from_the_listing_and_absent_is_card_deleted(tmp_path):
    run(tmp_path, seen(record(1), record(2)), epic={1, 2})
    run(tmp_path, seen(record(1)), epic={1})                    # the epic no longer lists #2, the tracker has no #2
    assert [(k, s) for k, s, _ in kinds(tmp_path)] == [("card.deleted", "card:2")]
    assert set(snapshot(tmp_path)) == {"1"}


def test_a_card_gone_from_the_listing_with_an_unknown_read_keeps_its_entry_and_gives_no_event(tmp_path):
    run(tmp_path, seen(record(1), record(2)), epic={1, 2})
    run(tmp_path, Tracker(c1=Found(record(1)), c2=Unknown("repository does not read")), epic={1})
    assert kinds(tmp_path) == [] and set(snapshot(tmp_path)) == {"1", "2"}
    run(tmp_path, Tracker(c1=Found(record(1))), epic={1})       # access is back and the card is not there
    assert [(k, s) for k, s, _ in kinds(tmp_path)] == [("card.deleted", "card:2")]


def test_a_card_deleted_again_after_it_came_back_is_a_new_event(tmp_path):
    run(tmp_path, seen(record(1), record(2)), epic={1, 2})
    run(tmp_path, seen(record(1)), epic={1, 2})
    run(tmp_path, seen(record(1), record(2, updated="u7")), epic={1, 2})    # restored
    run(tmp_path, seen(record(1)), epic={1, 2})
    deleted = [e for e in events.read(tmp_path)[0] if e["kind"] == "card.deleted"]
    assert len(deleted) == 2 and deleted[0]["id"] != deleted[1]["id"]


def test_the_same_deletion_found_again_after_a_restart_is_one_event(tmp_path, monkeypatch):
    run(tmp_path, seen(record(1), record(2)), epic={1, 2})
    with monkeypatch.context() as crash:
        crash.setattr(card_poll, "save", lambda *a: (_ for _ in ()).throw(OSError("killed")))
        with pytest.raises(OSError):
            run(tmp_path, seen(record(1)), epic={1, 2})
    run(tmp_path, seen(record(1)), epic={1, 2})
    assert [k for k, _, _ in kinds(tmp_path)] == ["card.deleted"]


def test_two_polls_of_one_project_do_not_overlap(tmp_path):
    import threading
    run(tmp_path, seen(record(1)), epic={1})
    entered, release, order = threading.Event(), threading.Event(), []

    def slow(number):
        order.append("old-read")
        entered.set()
        release.wait(5)
        return Found(record(1, title="old", updated="u2"))

    def fresh(number):
        order.append("new-read")
        return Found(record(1, title="new", updated="u3"))
    port = Port(**{"10": [1]})
    entries = [{"kind": "epic", "project": "p", "name": "10"}]
    old = threading.Thread(target=card_poll.run, args=("p", tmp_path, slow, port, entries, []),
                           kwargs=dict(every=1, now=1000, force=True))
    new = threading.Thread(target=card_poll.run, args=("p", tmp_path, fresh, port, entries, []),
                           kwargs=dict(every=1, now=1001, force=True))
    old.start()
    assert entered.wait(5)
    new.start()
    new.join(0.3)
    assert order == ["old-read"]                                # the second poll waits for the first
    release.set()
    old.join(5), new.join(5)
    assert order == ["old-read", "new-read"]
    assert snapshot(tmp_path)["1"]["updated"] == "u3"           # the last read is the last saved


def test_events_are_appended_before_the_snapshot_is_replaced(tmp_path, monkeypatch):
    run(tmp_path, seen(record(1)), epic={1})
    inbox_at_save = []
    real = card_poll.save
    monkeypatch.setattr(card_poll, "save", lambda *a: (inbox_at_save.append(len(kinds(tmp_path))), real(*a))[1])
    run(tmp_path, seen(record(1, title="T2", updated="u2")), epic={1})
    assert inbox_at_save == [1]


def test_a_restart_between_append_and_snapshot_gives_each_event_once(tmp_path, monkeypatch):
    run(tmp_path, seen(record(1), record(2)), epic={1, 2})
    changed = seen(record(1, title="T2", updated="u2"), record(2, state="closed", state_reason="completed"))
    with monkeypatch.context() as crash:
        crash.setattr(card_poll, "save", lambda *a: (_ for _ in ()).throw(OSError("killed")))
        with pytest.raises(OSError):
            run(tmp_path, changed, epic={1, 2})
    assert snapshot(tmp_path)["1"] == record(1)                 # the old snapshot is intact
    assert len(kinds(tmp_path)) == 2
    run(tmp_path, changed, epic={1, 2})                         # the restarted poll finds the same diff
    assert len(kinds(tmp_path)) == 2
    assert snapshot(tmp_path)["2"]["state"] == "closed"
    run(tmp_path, changed, epic={1, 2})
    assert len(kinds(tmp_path)) == 2


def test_an_event_already_handled_before_the_restart_is_not_appended_again(tmp_path, monkeypatch):
    run(tmp_path, seen(record(1)), epic={1})
    changed = seen(record(1, state="closed", state_reason="completed"))
    with monkeypatch.context() as crash:
        crash.setattr(card_poll, "save", lambda *a: (_ for _ in ()).throw(OSError("killed")))
        with pytest.raises(OSError):
            run(tmp_path, changed, epic={1})
    [event] = events.read(tmp_path)[0]
    events.mark_done(tmp_path, event["id"])
    events.compact(tmp_path, 86400, now=10 ** 12)                      # the handled event has left the inbox
    run(tmp_path, changed, epic={1})
    assert kinds(tmp_path) == []


def test_the_same_edit_back_and_forth_is_a_new_event_each_time(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, seen(record(1, title="T2", updated="u2")), epic={1})
    run(tmp_path, seen(record(1, updated="u3")), epic={1})
    run(tmp_path, seen(record(1, title="T2", updated="u4")), epic={1})
    assert len(kinds(tmp_path)) == 3


def test_an_event_names_its_source_project_and_card(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    run(tmp_path, seen(record(1, title="T2", updated="u2")), epic={1})
    [event] = events.read(tmp_path)[0]
    assert (event["source"], event["project"], event["subject"]) == ("tracker-poll", "p", "card:1")


def test_a_failed_read_that_raises_changes_nothing(tmp_path):
    run(tmp_path, seen(record(1)), epic={1})
    boom = Tracker(c1=Found(record(1, title="T2")))
    boom.read = lambda number: (_ for _ in ()).throw(RuntimeError("tracker down"))
    with pytest.raises(RuntimeError):
        run(tmp_path, boom, epic={1})
    assert kinds(tmp_path) == [] and snapshot(tmp_path)["1"] == record(1)


# ---- what is watched and when

class Port:
    def __init__(self, **epics):
        self.epics, self.asked = epics, []

    def epic(self, name):
        self.asked.append(name)
        return [type("Member", (), {"number": n})() for n in self.epics[name]]


def test_the_watched_cards_are_the_queued_epics_and_the_cards_runs_hold():
    entries = [{"kind": "epic", "project": "p", "name": "10"}, {"kind": "card", "project": "p", "number": 77}]
    runs = [{"number": 3, "phase": "RUNNING"}, {"number": 4, "phase": "PR_OPEN"}, {"number": 5, "phase": "MERGED"},
            {"number": 6, "phase": "PREPARE_FAILED"}, {"phase": "RUNNING"}]
    assert card_poll.watched(Port(**{"10": [1, 2]}), entries, runs) == ({1, 2}, {3, 4})


def test_a_poll_is_due_after_poll_every(tmp_path):
    assert card_poll.due(tmp_path, 300, now=1000)
    card_poll.mark(tmp_path, now=1000)
    assert not card_poll.due(tmp_path, 300, now=1299)
    assert card_poll.due(tmp_path, 300, now=1300)


def test_a_clock_that_went_back_makes_the_poll_due(tmp_path):
    card_poll.mark(tmp_path, now=1000)
    assert card_poll.due(tmp_path, 300, now=500)


def test_a_poll_not_due_reads_nothing_and_a_forced_one_does(tmp_path):
    tracker = seen(record(1))
    entries = [{"kind": "epic", "project": "p", "name": "10"}]
    card_poll.run("p", tmp_path, tracker.read, Port(**{"10": [1]}), entries, [], every=300, now=1000)
    assert tracker.asked == [1]
    card_poll.run("p", tmp_path, tracker.read, Port(**{"10": [1]}), entries, [], every=300, now=1100)
    assert tracker.asked == [1]
    card_poll.run("p", tmp_path, tracker.read, Port(**{"10": [1]}), entries, [], every=300, now=1100, force=True)
    assert tracker.asked == [1, 1]


def test_a_poll_that_failed_is_due_again_at_once(tmp_path):
    tracker = seen(record(1))
    entries = [{"kind": "epic", "project": "p", "name": "10"}]

    class Down(Port):
        def epic(self, name):
            raise RuntimeError("tracker down")
    with pytest.raises(RuntimeError):
        card_poll.run("p", tmp_path, tracker.read, Down(), entries, [], every=300, now=1000)
    assert card_poll.due(tmp_path, 300, now=1001)


def test_the_cli_poll_reads_each_project_and_reports_one_that_fails(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from singlepane import cli
    from singlepane.core import alarms
    reads, reports = [], []
    good = NS(read_card=lambda n: reads.append(n) or NotFound(), planning_port=lambda project: NS(epic=lambda name: []))
    bad = NS(read_card=None, planning_port=lambda project: (_ for _ in ()).throw(cli.planning.PortError("down")))
    clients = {"good": good, "bad": bad}
    machine = NS(projects={n: NS(name=n, repo=str(tmp_path / n), poll_every=300) for n in clients})
    monkeypatch.setattr(cli, "tracker_for", lambda project: clients[project.name])
    monkeypatch.setattr(cli, "state_dir_of", lambda repo: tmp_path / repo.rsplit("/", 1)[-1])
    monkeypatch.setattr(cli.controls, "load", lambda path: {"queue": []})
    monkeypatch.setattr(alarms, "report", reports.append)
    for name in clients:
        (tmp_path / name).mkdir()
    cli.poll_cards(machine, tmp_path / "mode.json", force=True, now=1000)
    assert (tmp_path / "good" / "card-poll.json").exists()
    assert not (tmp_path / "bad" / "card-poll.json").exists()
    assert len(reports) == 1 and "bad" in reports[0]


def test_the_cli_poll_names_a_tracker_without_read_card_once_and_polls_the_others(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from singlepane import cli
    from singlepane.core import alarms
    reports = []
    bare = NS(planning_port=lambda project: NS(epic=lambda name: []))          # no `read_card`
    fine = NS(read_card=lambda n: NotFound(), planning_port=lambda project: NS(epic=lambda name: []))
    clients = {"bare": bare, "fine": fine}
    machine = NS(projects={n: NS(name=n, repo=str(tmp_path / n), poll_every=300, tracker=n) for n in clients})
    monkeypatch.setattr(cli, "tracker_for", lambda project: clients[project.name])
    monkeypatch.setattr(cli, "state_dir_of", lambda repo: tmp_path / repo.rsplit("/", 1)[-1])
    monkeypatch.setattr(cli.controls, "load", lambda path: {"queue": []})
    monkeypatch.setattr(alarms, "report", reports.append)
    for name in clients:
        (tmp_path / name).mkdir()
    cli.poll_cards(machine, tmp_path / "mode.json", force=True, now=1000)
    cli.poll_cards(machine, tmp_path / "mode.json", force=True, now=2000)
    assert (tmp_path / "fine" / "card-poll.json").exists()
    assert len(reports) == 1 and "bare" in reports[0] and "read_card" in reports[0]    # told, and told once


def test_github_epic_member_deleted_before_the_run_is_card_deleted_through_the_real_listing(tmp_path):
    """The epic lists its sub-issues; a deleted issue leaves that list, and only a read of the old number says why."""
    from fakes.github_server import Server, issue
    from singlepane.adapters.github import issues_client
    from singlepane.settings import config
    server = Server().add(issue(10, "Epic"), issue(11, "A"), issue(12, "B"))
    server.subs[10] = [11, 12]
    project = config.Project(name="p", repo="/nowhere", key="SP", tracker="github", delivery="preview")
    client = issues_client.GitHubIssues(project, "o/r", lambda: "test-token", server)
    entries = [{"kind": "epic", "project": "p", "name": "10"}]
    card_poll.run("p", tmp_path, client.read_card, client.planning_port(project), entries, [], every=1, now=1)
    del server.issues[12]
    server.subs[10] = [11]
    client = issues_client.GitHubIssues(project, "o/r", lambda: "test-token", server)
    card_poll.run("p", tmp_path, client.read_card, client.planning_port(project), entries, [], every=1, now=2)
    assert [(k, s) for k, s, _ in kinds(tmp_path)] == [("card.deleted", "card:12")]
