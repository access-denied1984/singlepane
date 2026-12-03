"""The status journal (core/status_journal.py) on the real paths that write a card's status, over the adapters' own
interfaces and fake servers instead of a stand-in tracker: the Forgejo client (`WorkflowForgejo`, its handoff port
`ForgejoBatch`, the local delivery's start / finish / restore) and the GitHub issue client behind the stored
projection. Each path keeps its own checks and gates; the journal sits around them."""
import json

import pytest

from fakes.github_server import Server, issue
from singlepane.adapters.forgejo import client as forgejo_client
from singlepane.adapters.github import issues_client
from singlepane.core import handoff, kanban_run, local_delivery, projection, run_events, status_journal
from singlepane.core.items import Store
from singlepane.settings import config
from test_forgejo_issues import TOKEN
from test_forgejo_workflow import FLOW_RAW, FlowCase

GH_EVENTS = {"started": "working", "fix": "working", "published": "review", "pr_open": "review", "merged": "done"}


def go(project, action, subject, **question):
    return "go"


def make_run(state, **fields):
    run = {"id": "SP-7", "ref": "SP-7", "number": 7, "title": "T", "phase": "RUNNING", "tasks": [], **fields}
    kanban_run.write(state, run)
    return run


def reload(state):
    return kanban_run.load(state, "SP-7")


def items(state):
    try:
        return [i["id"] for i in Store(state).read("run:SP-7")["items"] if i["status"] == "open"]
    except KeyError:
        return []


def trace(state):
    return [(h["event"], h["before"], h["after"], h["by"]) for h in reload(state).get("history", [])]


# ---- the Forgejo client and its handoff port: the card process of a local delivery

class ForgejoPaths(FlowCase):
    def setUp(self):
        super().setUp()
        self.state = self.dir / "state"
        self.client = forgejo_client.WorkflowForgejo(self.api, TOKEN, None, FLOW_RAW, str(self.dir))
        self.addCleanup(self.client.disconnect)
        self.project = config.Project(name="acme", repo=str(self.dir), key="C", tracker="forgejo", delivery="local",
                                      statuses=FLOW_RAW)
        self.client.workflow = lambda **kw: self.flow()          # the real Workflow over the fake server, with the test's template

    def run_of(self, number, **fields):
        run = {"id": f"C-{number}", "ref": f"C-{number}", "number": number, "title": "T", "phase": "RUNNING",
               "tasks": [], **fields}
        kanban_run.write(self.state, run)
        return run

    def history(self, run_id):
        return [(h["event"], h["before"], h["after"], h["by"])
                for h in kanban_run.load(self.state, run_id).get("history", [])]

    def claim(self, number, run_id="C-1"):
        """What `local_delivery.start` does around the port: the intent is read, then the executor takes the card."""
        intent = status_journal.read(self.client, number)
        port = handoff.build(self.client, self.project)
        port.claim(number, local_delivery.executor_of(run_id))
        run = self.run_of(number)
        status_journal.claimed(self.state, run, self.client, intent)
        return port, kanban_run.load(self.state, run["id"])

    def test_the_client_reads_the_one_status_of_a_card_fresh_and_none_when_it_shows_no_or_two(self):
        number = self.add("C-1", "ready")
        self.assertEqual(self.client.status(number), "ready")
        self.server.issues[number]["labels"] = []
        self.assertIsNone(self.client.status(number))
        self.server.issues[number]["labels"] = [{"id": 1, "name": "status/ready"}, {"id": 2, "name": "status/idea"}]
        self.assertIsNone(self.client.status(number))

    def test_the_claim_of_a_local_delivery_stores_the_status_the_card_had_and_journals_the_claims_own_write(self):
        number = self.add("C-1", "ready")
        _, run = self.claim(number)
        self.assertEqual(run["intent_at_claim"], "ready")
        self.assertEqual(run["last_written_status"], "in-progress")
        self.assertEqual(self.history("C-1"), [("claimed", "ready", "in-progress", "singlepane")])

    def test_start_reads_the_intent_before_the_claim_moves_the_card(self):
        number = self.add("C-1", "ready")
        seen = {}

        def make(**kw):
            seen.update(kw)
            return {}

        local_delivery.start(self.project, number, self.state, self.client, make=make)
        self.assertEqual(seen["intent"], "ready")
        self.assertEqual(self.status_of(number), ["status/in-progress"])

    def test_the_merge_write_of_the_port_is_journaled_and_a_second_pass_writes_nothing(self):
        number = self.add("C-1", "ready")
        port, run = self.claim(number)
        local_delivery.finish(self.project, self.state, run, self.client, port, local_delivery.executor_of("C-1"))
        self.assertEqual(self.status_of(number), ["status/done"])
        self.assertEqual(self.history("C-1")[-1], ("merged", "in-progress", "done", "singlepane"))
        self.writes()
        local_delivery.finish(self.project, self.state, kanban_run.load(self.state, "C-1"), self.client, port,
                              local_delivery.executor_of("C-1"))
        self.assertEqual(self.writes(), [])

    def test_a_merge_write_stopped_midway_is_finished_by_the_next_pass_after_a_restart(self):
        number = self.add("C-1", "ready")
        port, run = self.claim(number)
        executor = local_delivery.executor_of("C-1")
        self.server.refusals[("PUT", f"/issues/{number}/labels")] = (500, "boom")
        with self.assertRaises(handoff.SettlePending):
            local_delivery.finish(self.project, self.state, run, self.client, port, executor)
        stopped = kanban_run.load(self.state, "C-1")
        self.assertEqual(stopped["status_write"]["pending_status"], "done")
        self.assertEqual(stopped["status_write"]["previous_status"], "in-progress")
        local_delivery.finish(self.project, self.state, stopped, self.client, port, executor)       # the restart
        self.assertEqual(self.status_of(number), ["status/done"])
        after = kanban_run.load(self.state, "C-1")
        self.assertIsNone(after["status_write"])
        self.assertEqual(after["last_written_status"], "done")

    def test_a_human_change_between_the_claim_and_the_merge_is_recorded_and_the_merge_is_still_written(self):
        number = self.add("C-1", "ready")
        port, run = self.claim(number)
        self.server.issues[number]["labels"] = [{"id": 9, "name": "status/idea"}]
        local_delivery.finish(self.project, self.state, run, self.client, port, local_delivery.executor_of("C-1"))
        self.assertEqual(self.status_of(number), ["status/done"])        # `merged` is always written
        self.assertEqual(self.history("C-1")[-1], ("merged", "idea", "done", "singlepane"))

    def test_a_run_that_ended_without_a_merge_gives_the_card_back_through_the_port(self):
        number = self.add("C-1", "ready")
        port, run = self.claim(number)
        run = kanban_run.write(self.state, run, phase="DECLINED") or kanban_run.load(self.state, "C-1")
        outcome = status_journal.restore(self.project, self.state, self.client, run,
                                         run_events.restoring_setter(self.project, self.client, run))
        self.assertEqual(outcome, status_journal.WRITTEN)
        self.assertEqual(self.status_of(number), ["status/ready"])
        self.assertEqual(port.look(number).holder, None)                 # the executor's claim is released with it
        self.assertTrue(kanban_run.load(self.state, "C-1")["status_restored"])

    def test_a_restore_that_failed_is_made_by_the_next_pass(self):
        number = self.add("C-1", "ready")
        port, run = self.claim(number)
        kanban_run.write(self.state, run, phase="DECLINED")
        run = kanban_run.load(self.state, "C-1")
        setter = run_events.restoring_setter(self.project, self.client, run)
        self.server.refusals[("PUT", f"/issues/{number}/labels")] = (500, "boom")
        with self.assertRaises(handoff.HandoffError):
            status_journal.restore(self.project, self.state, self.client, run, setter)
        self.assertTrue(run_events.owes(self.project, kanban_run.load(self.state, "C-1")))
        run = kanban_run.load(self.state, "C-1")
        status_journal.restore(self.project, self.state, self.client, run, setter)
        self.assertEqual(self.status_of(number), ["status/ready"])
        self.assertFalse(run_events.owes(self.project, kanban_run.load(self.state, "C-1")))

    def test_a_human_move_of_the_card_to_the_intent_during_the_run_asks_the_owner_and_the_restore_waits(self):
        number = self.add("C-1", "ready")
        port, run = self.claim(number)
        self.server.issues[number]["labels"] = [{"id": 8, "name": "status/idea"}]
        kanban_run.write(self.state, run, phase="DECLINED")
        run = kanban_run.load(self.state, "C-1")
        outcome = status_journal.restore(self.project, self.state, self.client, run,
                                         run_events.restoring_setter(self.project, self.client, run))
        self.assertEqual(outcome, status_journal.HELD)
        self.assertEqual(self.status_of(number), ["status/idea"])
        self.assertIn(("restore:human", "in-progress", "idea", "human"), self.history("C-1"))
        self.assertEqual([i for i in Store(self.state).read("run:C-1")["items"]][0]["status"], "open")

    def test_a_run_file_of_before_the_journal_leaves_the_card_alone_and_asks_the_owner(self):
        number = self.add("C-1", "in-progress")
        run = self.run_of(number, phase="DECLINED")          # none of the journal's fields
        outcome = status_journal.restore(self.project, self.state, self.client, run)
        self.assertEqual(outcome, status_journal.HELD)
        self.assertEqual(self.status_of(number), ["status/in-progress"])
        self.assertEqual(len(Store(self.state).read("run:C-1")["items"]), 1)

    def claim_stopped(self, number, how, run_id="C-1"):
        """A start that stops inside the executor's claim: `landed` (the claim is written, the process dies before it
        returns) or `lost` (it dies before anything is written)."""
        port = handoff.build(self.client, self.project)
        real = port.claim

        def claim(n, who):
            if how == "landed":
                real(n, who)
            raise KeyboardInterrupt

        port.claim = claim
        self.client.handoff_port = lambda project: port
        with self.assertRaises(KeyboardInterrupt):
            local_delivery.start(self.project, number, self.state, self.client, make=lambda **kw: {})
        del self.client.handoff_port

    def restart(self, number):
        seen = {}

        def make(**kw):
            seen.update(kw)
            run = self.run_of(number)
            status_journal.claimed(self.state, run, self.client, kw["intent"])
            return run

        local_delivery.start(self.project, number, self.state, self.client, make=make)
        return seen

    def claim_file(self):
        return kanban_run.runs_dir(self.state) / "C-1.claim.json"

    def test_a_claim_stopped_after_it_landed_keeps_the_intent_the_card_had_and_confirms_the_write(self):
        number = self.add("C-1", "ready")
        self.claim_stopped(number, "landed")
        self.assertEqual(self.status_of(number), ["status/in-progress"])
        self.assertEqual(json.loads(self.claim_file().read_text())["pending_status"], "in-progress")
        seen = self.restart(number)
        self.assertEqual(seen["intent"], "ready")                # not the status the claim itself wrote
        self.assertEqual(kanban_run.load(self.state, "C-1")["intent_at_claim"], "ready")
        self.assertIn(("claimed:confirmed", "ready", "in-progress", "singlepane"), self.history("C-1"))
        self.assertFalse(self.claim_file().exists())

    def test_a_claim_stopped_before_it_landed_is_cleared_and_made_again_by_the_restart(self):
        number = self.add("C-1", "ready")
        self.claim_stopped(number, "lost")
        self.assertEqual(self.status_of(number), ["status/ready"])
        self.assertTrue(self.claim_file().exists())              # the marker was stored before the claim
        seen = self.restart(number)
        self.assertEqual(seen["intent"], "ready")
        self.assertEqual(self.status_of(number), ["status/in-progress"])
        self.assertIn(("claimed:lost", "ready", "ready", "singlepane"), self.history("C-1"))
        self.assertFalse(self.claim_file().exists())

    def test_a_claim_stopped_and_a_card_a_human_moved_meanwhile_is_a_human_change_not_the_claims(self):
        number = self.add("C-1", "ready")
        self.claim_stopped(number, "lost")
        self.server.issues[number]["labels"] = [{"id": 8, "name": "status/idea"}]
        with self.assertRaises(kanban_run.KanbanError):          # an idea is not taken
            self.restart(number)
        self.assertFalse(self.claim_file().exists())             # the marker is settled, not left to mislead
        self.server.issues[number]["labels"] = [{"id": 9, "name": "status/ready"}]
        self.assertEqual(self.restart(number)["intent"], "ready")


# ---- the GitHub issue client behind the stored projection

def github(tmp_path, labels=("status/ready",)):
    server = Server().add(issue(7, labels=labels, assignees=("Me",)))
    server.extra_labels |= {"status/working", "status/review", "status/done", "status/idea"}
    project = config.Project(name="p", repo="/nowhere", key="SP", tracker="github", delivery="pr",
                             statuses=dict(GH_EVENTS))
    client = issues_client.GitHubIssues(project, "o/r", lambda: "test-token", server)
    state = tmp_path / "state"
    return server, project, client, state


def labels(server):
    return sorted(label["name"] for label in server.issues[7]["labels"])


def move(project, state, client, run, event, gate=go, **more):
    record = projection.propose(project, state, run, event, **more)
    return projection.process(project, state, client, run["number"], gate, run=run) if record else None


def test_the_projection_writes_through_the_journal_and_keeps_its_marker_and_history(tmp_path):
    server, project, client, state = github(tmp_path)
    run = make_run(state)
    status_journal.claim(state, run, client)
    assert reload(state)["intent_at_claim"] == "ready"
    assert move(project, state, client, reload(state), "started", head="abc123456789") == "done"
    after = reload(state)
    assert labels(server) == ["status/working"]
    assert (after["last_written_status"], after["status_write"]) == ("working", None)
    assert trace(state) == [("started", "ready", "working", "singlepane")]


def test_a_human_move_to_the_intent_holds_the_projection_pending_and_asks_the_owner(tmp_path):
    server, project, client, state = github(tmp_path)
    run = make_run(state)
    status_journal.claim(state, run, client)
    move(project, state, client, reload(state), "started")
    server.issues[7]["labels"] = [{"id": 4, "name": "status/idea"}]
    writes = len(server.sent)
    assert move(project, state, client, reload(state), "pr_open") == "pending"
    assert labels(server) == ["status/idea"] and len(server.sent) == writes        # nothing is written over it
    assert trace(state)[-1] == ("pr_open:human", "working", "idea", "human")
    assert items(state) == ["status:idea:1"]
    assert projection.load(state, 7)["state"] == "pending"                          # the move waits, not lost


def test_a_human_move_to_another_status_is_recorded_and_the_next_event_is_written_over_it(tmp_path):
    server, project, client, state = github(tmp_path)
    run = make_run(state)
    status_journal.claim(state, run, client)
    move(project, state, client, reload(state), "started")
    server.issues[7]["labels"] = [{"id": 5, "name": "status/done"}]
    server.issues[7]["state"] = "open"
    assert move(project, state, client, reload(state), "pr_open") == "done"
    assert labels(server) == ["status/review"]
    assert ("pr_open:human", "working", "done", "human") in trace(state)
    assert items(state) == []


def test_a_human_close_during_the_run_asks_the_owner_and_nothing_reopens_the_issue(tmp_path):
    server, project, client, state = github(tmp_path)
    run = make_run(state)
    status_journal.claim(state, run, client)
    move(project, state, client, reload(state), "started")
    server.issues[7]["state"] = "closed"
    server.issues[7]["state_reason"] = "not_planned"
    assert move(project, state, client, reload(state), "pr_open") == "skipped"
    assert items(state) == ["status:closed:1"]
    assert ("pr_open:human", "working", "closed", "human") in trace(state)
    assert server.issues[7]["state"] == "closed"


@pytest.mark.parametrize("how", ["pending", "previous", "other"])
def test_a_projection_write_that_failed_is_judged_by_the_tracker_after_a_restart(tmp_path, how):
    server, project, client, state = github(tmp_path)
    run = make_run(state)
    status_journal.claim(state, run, client)
    move(project, state, client, reload(state), "started")
    real = client.set_status

    def failing(number, slug):
        if how == "pending":
            real(number, slug)                                  # the write lands, the answer is lost
        elif how == "other":
            server.issues[7]["labels"] = [{"id": 6, "name": "status/idea"}]
        raise OSError("tracker down")

    client.set_status = failing
    assert move(project, state, client, reload(state), "pr_open") == "pending"
    assert reload(state)["status_write"]["pending_status"] == "review"
    client.set_status = real
    assert move(project, state, client, reload(state), "pr_open") in ("done", "pending")        # the restart
    after = reload(state)
    names = [t[0] for t in trace(state)]
    if how == "pending":
        assert "pr_open:confirmed" in names and labels(server) == ["status/review"]
    elif how == "previous":
        assert "pr_open:lost" in names and labels(server) == ["status/review"]
    else:
        assert "pr_open:human" in names and labels(server) == ["status/idea"]
        assert items(state) == ["status:idea:1"]
    assert after["status_write"] is None or how == "other"


def test_a_projection_whose_card_cannot_be_read_writes_nothing_and_keeps_the_marker(tmp_path):
    server, project, client, state = github(tmp_path)
    run = make_run(state)
    status_journal.claim(state, run, client)
    move(project, state, client, reload(state), "started")
    marker = {"pending_status": "review", "previous_status": "working", "event": "pr_open"}
    kanban_run.write(state, reload(state), status_write=marker)
    real = client.status

    def unreadable(number):
        raise OSError("tracker unreadable")

    client.status = unreadable
    writes = len(server.sent)
    assert move(project, state, client, reload(state), "pr_open") == "pending"
    assert len(server.sent) == writes and reload(state)["status_write"] == marker
    client.status = real
    server.issues[7]["labels"] = [{"id": 7, "name": "status/review"}]
    move(project, state, client, reload(state), "pr_open")
    assert "pr_open:confirmed" in [t[0] for t in trace(state)]


def test_the_history_of_a_projected_run_is_read_after_a_restart(tmp_path):
    server, project, client, state = github(tmp_path)
    run = make_run(state)
    status_journal.claim(state, run, client)
    move(project, state, client, reload(state), "started")
    server.issues[7]["labels"] = [{"id": 4, "name": "status/idea"}]
    move(project, state, client, reload(state), "pr_open")
    on_disk = json.loads((kanban_run.runs_dir(state) / "SP-7.json").read_text())
    assert [h["by"] for h in on_disk["history"]] == ["singlepane", "human"]
    assert status_journal.summary(state)[0]["held"] == "idea"
