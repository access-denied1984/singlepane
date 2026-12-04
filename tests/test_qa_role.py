#!/usr/bin/env python3
"""The step `qa` (qa_role.py): the live check as a harness step, the same for every project. The harness asks the
server for an Allocation for the time of the step (`POST /allocations`, a heartbeat on every pass, `DELETE` when the step
ends), creates the board task of a QA (a profile that is neither the author nor the reviewer) with the card's
scenario and criterion, and takes `pass`/`fail` with evidence from the task's result. The result is bound to the head it
was asked for; a head or a stage that changed voids the earlier step. The board and the server are fakes here.
"""
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.adapters import allocation_server  # noqa: E402
from singlepane.core import kanban_run, qa_role  # noqa: E402
from singlepane.ports import stand  # noqa: E402
from fakes.allocation_api import (  # noqa: E402,F401
    ACTIONS, CREATE_KEYS, KINDS, POLICY, REQUEST_KEY, RESOURCES, SCOPE, SLUG, UUID, WORLD, Server, accepted, create_refusal)
from singlepane.settings.config import Project  # noqa: E402

HEAD, OTHER = "a" * 40, "b" * 40


def role_of(project):
    return kanban_run.graph_of(project).roles["qa"]
CARD = "## Цель\nОткрыть дверь.\n\n## Сценарий\n1. Зайти.\n2. Открыть дверь.\n\n## Критерий\nДверь открыта."


class Board:
    """`hermes kanban create` and `show --json`: tasks the QA has or has not finished."""

    def __init__(self):
        self.created, self.shown = [], {}

    def kanban(self, *args):
        assert args[0] == "create", args
        self.created.append(args)
        task_id = f"t_{len(self.created)}"
        self.shown[task_id] = {"task": {"id": task_id, "status": "ready"}, "runs": []}
        return json.dumps({"id": task_id})

    def board_task(self, task_id):
        return self.shown[task_id]

    def finish(self, task_id, **metadata):
        self.shown[task_id] = {"task": {"id": task_id, "status": "done"}, "runs": [
            {"profile": "qa", "outcome": "completed", "summary": "walked it", "metadata": metadata}]}

    def body(self, index=0):
        args = self.created[index]
        return args[args.index("--body") + 1]


class StepCase(unittest.TestCase):
    def setUp(self):
        self.board, self.server, self.saved = Board(), Server(), []
        self.state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state_dir, True)
        self.state = {"id": "acme-9", "ref": "ACME-9", "number": 9, "title": "Check", "worktree": "/w/acme-9",
                    "worker": "claude-a", "reviewer": "codex-r", "target": "master", "tasks": ["t_0"]}
        self.project = Project(name="p", repo="/r", key="acme", stand={
            "adapter": "allocation_server", "url": "https://stand:9000", "policy": POLICY, "scope": SCOPE,
            "resources": RESOURCES})

    def step(self, project=None, run=None, **kw):
        kw.setdefault("http", self.server)
        kw.setdefault("save", lambda s: self.saved.append(json.dumps(s)))
        project = project or self.project
        return qa_role.RoleQa(project, self.state_dir, run if run is not None else self.state,
                                     role=role_of(project), scenario=CARD, kanban=self.board.kanban, board_task=self.board.board_task,
                                     taken=kw.pop("taken", ()), qa=kw.pop("qa", self.chosen), **kw)

    def chosen(self, taken):
        self.asked = getattr(self, "asked", []) + [tuple(sorted(taken))]
        return "qa-profile"


class Start(StepCase):
    def test_the_first_call_asks_the_server_for_an_allocation_and_creates_the_qas_task_and_waits(self):
        self.assertIsNone(self.step()(HEAD, "before"))
        self.assertEqual(self.server.verbs(), [("POST", "allocations")])
        body = self.server.calls[0][2]
        self.assertEqual((body["schemaVersion"], body["policyId"], body["requestedScope"]), (1, POLICY, SCOPE))
        self.assertIn(HEAD, body["externalRef"]["key"])
        (create,) = self.board.created
        self.assertEqual(create[create.index("--assignee") + 1], "qa-profile")
        self.assertEqual(self.asked, [("claude-a", "codex-r")])
        self.assertIn("roles/qa.md", self.board.body())
        body = self.board.body()
        for wanted in (HEAD, "Открыть дверь", "Дверь открыта", "c-world", "a-1", "kanban_complete"):
            self.assertIn(wanted, body)
        self.assertEqual(self.state["qa"]["allocation"], "a-1")
        self.assertEqual(self.state["qa"]["profile"], "qa-profile")     # what holds an endpoint pool's cap

    def test_a_second_pass_while_the_qa_works_heartbeats_and_creates_nothing_more(self):
        step = self.step()
        step(HEAD, "before")
        self.assertIsNone(step(HEAD, "before"))
        self.assertEqual(self.server.verbs(), [("POST", "allocations"), ("POST", "allocations/a-1/heartbeat")])
        self.assertEqual(len(self.board.created), 1)

    def test_the_server_is_talked_to_with_the_projects_token_and_a_project_without_a_server_asks_none(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".token") as token:
            token.write("s3cret\n")
            token.flush()
            step = self.step(Project(name="p", repo="/r", key="acme", stand={
                "adapter": "allocation_server", "url": "https://stand:9000", "policy": POLICY, "scope": SCOPE,
                "resources": RESOURCES, "token_file": token.name}))
            step(HEAD, "after")
        self.assertEqual(self.server.calls[0][3], "s3cret")
        bare = Project(name="p", repo="/r", key="acme")
        run = {k: v for k, v in self.state.items() if k != "qa"}
        qa_role.RoleQa(bare, self.state_dir, run, role=role_of(bare), scenario=CARD, kanban=self.board.kanban,
                              board_task=self.board.board_task, http=self.server, save=lambda s: None, qa=self.chosen)(HEAD, "after")
        self.assertEqual(len(self.server.calls), 1)                 # the second project has nothing to allocate
        self.assertNotIn("allocation", run["qa"])
        self.assertEqual(len(self.board.created), 2)

    def test_the_qa_is_chosen_among_the_pools_by_the_chooser_given_the_profiles_that_wrote_or_reviewed(self):
        self.step(taken=("member-worker",))(HEAD, "before")
        self.assertEqual(self.asked, [("claude-a", "codex-r", "member-worker")])

    def test_no_pool_to_run_the_qa_is_a_check_error_and_asks_the_server_for_nothing(self):
        def nobody(taken):
            raise qa_role.QaError("no open pool for the QA")
        with self.assertRaises(qa_role.QaError):
            self.step(qa=nobody)(HEAD, "before")
        self.assertEqual((self.board.created, self.server.calls), ([], []))

    def test_an_allocation_the_server_refuses_creates_no_task(self):
        def refusing(method, url, body=None, token=None, headers=None):
            return 409, {"error": "no free stand"}
        with self.assertRaises(qa_role.QaError) as stopped:
            self.step(http=refusing)(HEAD, "before")
        self.assertIn("no free stand", str(stopped.exception))
        self.assertEqual(self.board.created, [])


class Result(StepCase):
    def started(self):
        step = self.step()
        step(HEAD, "before")
        return step

    def test_a_pass_is_returned_with_its_evidence_for_the_head_and_the_allocation_is_closed(self):
        step = self.started()
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence=["screen 1", "log"])
        verdict = step(HEAD, "before")
        self.assertEqual((verdict.outcome, verdict.sha, verdict.stage), ("pass", HEAD, "before"))
        self.assertIn("screen 1", verdict.evidence)
        self.assertEqual(self.server.verbs()[-2:], [("DELETE", "allocations/a-1"), ("GET", "allocations/a-1")])
        self.assertEqual(self.server.alive, set())                  # the close is read back, not taken from the DELETE

    def test_retained_checkpoint_failure_preserves_allocation_for_diagnosis(self):
        step = self.step(retain=True)
        self.assertIsNone(step(HEAD, "pre-retirement"))
        self.board.finish("t_1", verdict="fail", sha=HEAD, stage="pre-retirement", allocationId="a-1",
                          evidence=["restore failed"])
        expected = qa_role.Verdict(HEAD, "pre-retirement", "fail", "restore failed")
        self.assertEqual(step(HEAD, "pre-retirement"), expected)
        self.assertEqual(step(HEAD, "pre-retirement"), expected)
        self.assertIn("a-1", self.server.alive)
        self.assertFalse(any(method == "DELETE" for method, _ in self.server.verbs()))

    def test_checkpoint_rejects_mismatched_stage_or_allocation(self):
        step = self.step(retain=True)
        self.assertIsNone(step(HEAD, "pre-retirement"))
        for metadata in ({}, {"stage": "before", "allocationId": "a-1"},
                         {"stage": "pre-retirement", "allocationId": "a-2"}):
            with self.subTest(metadata=metadata):
                self.board.finish("t_1", verdict="pass", sha=HEAD, evidence=["restored"], **metadata)
                with self.assertRaisesRegex(qa_role.QaError, "assigned stage and Allocation"):
                    step(HEAD, "pre-retirement")
                self.assertNotIn("verdict", step.run["qa"])

    def test_a_fail_is_returned_too(self):
        step = self.started()
        self.board.finish("t_1", verdict="fail", sha=HEAD, evidence="the door stays shut")
        verdict = step(HEAD, "before")
        self.assertEqual((verdict.outcome, verdict.evidence), ("fail", "the door stays shut"))
        self.assertEqual(self.server.alive, set())

    def test_a_result_of_a_head_that_is_not_asked_is_returned_as_it_is_so_the_caller_refuses_it(self):
        step = self.started()
        self.board.finish("t_1", verdict="pass", sha=OTHER, evidence="x")
        self.assertEqual(step(HEAD, "before").sha, OTHER)

    def test_a_task_that_ends_without_a_pass_or_a_fail_is_an_error_not_a_pass(self):
        step = self.started()
        self.board.finish("t_1", note="looks fine")
        with self.assertRaises(qa_role.QaError):
            step(HEAD, "before")
        self.assertEqual(self.server.alive, set())

    def test_the_repeat_call_after_a_result_gives_the_same_result_without_asking_the_server_again(self):
        step = self.started()
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        step(HEAD, "before")
        calls = len(self.server.calls)
        self.assertEqual(step(HEAD, "before").outcome, "pass")
        self.assertEqual((len(self.server.calls), len(self.board.created)), (calls, 1))


class Refused(StepCase):
    def started(self):
        step = self.step()
        step(HEAD, "before")
        return step

    def test_a_pass_without_evidence_is_no_pass(self):
        for metadata in ({"verdict": "pass", "sha": HEAD}, {"verdict": "pass", "sha": HEAD, "evidence": []},
                         {"verdict": "pass", "sha": HEAD, "evidence": ["  "]}):
            with self.subTest(metadata=metadata):
                self.setUp()
                step = self.started()
                self.board.shown["t_1"] = {"task": {"id": "t_1", "status": "done"}, "runs": [
                    {"outcome": "completed", "summary": "", "metadata": metadata}]}
                with self.assertRaises(qa_role.QaError) as stopped:
                    step(HEAD, "before")
                self.assertIn("evidence", str(stopped.exception))
                self.assertNotIn("verdict", self.state["qa"])

    def test_an_arbitrary_summary_is_no_evidence_for_a_pass(self):
        step = self.started()
        self.board.finish("t_1", verdict="pass", sha=HEAD)          # the summary is "walked it", the metadata has no evidence
        with self.assertRaises(qa_role.QaError) as stopped:
            step(HEAD, "before")
        self.assertIn("evidence", str(stopped.exception))
        self.assertNotIn("verdict", self.state["qa"])

    def test_a_fail_without_evidence_still_returns_with_the_summary(self):
        step = self.started()
        self.board.finish("t_1", verdict="fail", sha=HEAD)
        self.assertEqual((step(HEAD, "before").outcome, step(HEAD, "before").evidence), ("fail", "walked it"))

    def test_a_delete_that_fails_keeps_the_allocation_open_and_takes_no_verdict_until_it_closes(self):
        step = self.started()
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        self.server.delete_status = 500
        with self.assertRaises(qa_role.AllocationOpen) as stopped:      # one the delivery retries by itself
            step(HEAD, "before")
        self.assertIn("a-1", str(stopped.exception))
        self.assertEqual(self.server.alive, {"a-1"})
        self.assertFalse(self.state["qa"].get("closed"))
        self.server.delete_status = 200
        self.assertEqual(step(HEAD, "before").outcome, "pass")        # the repeat closes it, then answers
        self.assertEqual(self.server.alive, set())

    def test_a_server_that_is_gone_at_the_delete_is_the_same_refusal(self):
        calls = []

        def gone(method, url, body=None, token=None, headers=None):
            calls.append(method)
            if method == "DELETE":
                raise stand.StandError("unreachable", "DELETE: connection refused")
            return self.server(method, url, body, token, headers)
        step = self.step(http=gone)
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        with self.assertRaises(qa_role.AllocationOpen):
            step(HEAD, "before")
        self.assertFalse(self.state["qa"].get("closed"))

    def test_a_delete_the_server_answers_with_404_is_not_a_close_without_a_read_back_that_shows_it(self):
        step = self.started()
        self.board.finish("t_1", verdict="fail", sha=HEAD, evidence="x")
        self.server.delete_status = 404                             # the allocation is still active on the server
        with self.assertRaises(qa_role.AllocationOpen):
            step(HEAD, "before")
        self.assertFalse(self.state["qa"].get("closed"))
        self.server.delete_status = 200
        self.assertEqual(step(HEAD, "before").outcome, "fail")
        self.assertTrue(self.state["qa"]["closed"])

    def test_a_result_for_another_head_is_not_kept_the_next_pass_asks_for_a_new_step(self):
        step = self.started()
        self.board.finish("t_1", verdict="pass", sha=OTHER, evidence="x")
        self.assertEqual(step(HEAD, "before").sha, OTHER)           # returned once, so the caller refuses it
        self.assertIsNone(step(HEAD, "before"))                      # then it is void: a new task for this head
        self.assertEqual(len(self.board.created), 2)
        self.assertEqual(self.state["qa"]["task"], "t_2")
        self.assertNotIn("verdict", self.state["qa"])
        self.assertEqual(self.server.alive, {"a-2"})


class Voided(StepCase):
    def test_a_new_head_voids_the_old_step_closes_its_allocation_and_starts_again(self):
        step = self.step()
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")      # the old result must not be reused
        self.assertIsNone(step(OTHER, "before"))
        self.assertEqual(len(self.board.created), 2)
        self.assertEqual(self.state["qa"]["sha"], OTHER)
        self.assertEqual(self.server.alive, {"a-2"})

    def test_the_step_of_the_run_leaves_the_qa_when_it_has_answered_or_is_void(self):
        step = self.step()
        step(HEAD, "before")
        self.assertEqual(self.state["step"]["name"], "agent:qa")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        step(HEAD, "before")
        self.assertEqual((self.state["step"]["name"], self.state["attempts"][-1]["state"]), ("merging", "done"))
        run = {k: v for k, v in self.state.items() if k not in ("qa", "attempts", "step")}
        failing = self.step(run=run)
        failing(OTHER, "before")
        self.assertEqual(run["step"]["name"], "agent:qa")
        self.board.finish(run["qa"]["task"], verdict="fail", sha=OTHER, evidence="x")
        failing(OTHER, "before")
        self.assertEqual((run["step"]["name"], run["attempts"][-1]["state"]), ("verify", "changes"))

    def test_a_voided_step_does_not_leave_the_run_pointing_at_a_working_qa(self):
        step = self.step()
        step(HEAD, "before")
        self.server.expire()
        with self.assertRaises(qa_role.LeaseLost):
            step(HEAD, "before")
        self.assertNotEqual(self.state["step"]["name"], "agent:qa")
        self.assertEqual(self.state["attempts"][-1]["state"], "failed")

    def test_the_other_stage_is_another_step(self):
        step = self.step()
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        self.assertIsNone(step(HEAD, "after"))
        self.assertEqual(len(self.board.created), 2)

    def test_a_lease_the_server_no_longer_knows_is_lost_and_the_next_call_starts_a_new_step(self):
        step = self.step()
        step(HEAD, "before")
        self.server.expire()                          # the lease expired on the server
        with self.assertRaises(qa_role.LeaseLost):
            step(HEAD, "before")
        self.assertNotIn("qa", self.state)
        self.assertIsNone(step(HEAD, "before"))
        self.assertEqual(len(self.board.created), 2)
        self.assertEqual(self.server.alive, {"a-2"})

    def test_a_new_attempt_after_a_lost_lease_has_its_own_key_and_gets_a_live_allocation_not_the_dead_one(self):
        step = self.step()
        step(HEAD, "before")
        self.server.expire()
        with self.assertRaises(qa_role.LeaseLost):
            step(HEAD, "before")
        self.assertIsNone(step(HEAD, "before"))
        keys = [h["Idempotency-Key"] for (m, p, *_), h in zip(self.server.calls, self.server.headers) if (m, p) == ("POST", "allocations")]
        self.assertEqual(len(set(keys)), 2)                          # the server would have handed back the dead a-1
        self.assertEqual(self.state["qa"]["allocation"], "a-2")
        self.assertIsNone(step(HEAD, "before"))                      # and its heartbeat is answered
        self.assertEqual(self.server.alive, {"a-2"})

    def test_a_voided_result_for_another_head_also_gets_a_new_key_for_the_next_attempt(self):
        step = self.step()
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=OTHER, evidence="x")
        step(HEAD, "before")
        step(HEAD, "before")
        keys = [h["Idempotency-Key"] for (m, p, *_), h in zip(self.server.calls, self.server.headers) if (m, p) == ("POST", "allocations")]
        self.assertEqual(len(set(keys)), 2)
        self.assertEqual(self.state["qa"]["allocation"], "a-2")

    def test_a_repeat_of_one_create_after_a_crash_keeps_the_key_and_the_allocation(self):
        self.step()(HEAD, "before")
        again = {k: v for k, v in self.state.items() if k != "qa"}      # the record was never saved
        self.step(run=again)(HEAD, "before")
        self.assertEqual(self.server.count, 1)
        self.assertEqual(again["qa"]["allocation"], "a-1")

    def test_a_result_that_came_after_the_lease_ran_out_is_not_taken(self):
        step = self.step()
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        self.server.expire()
        with self.assertRaises(qa_role.LeaseLost):
            step(HEAD, "before")

    def test_a_pass_after_a_failed_heartbeat_is_not_taken_even_when_the_delete_then_succeeds(self):
        for failure in (qa_role.QaError("POST heartbeat: 503 or a cut connection"), 503):
            with self.subTest(failure=failure):
                self.setUp()
                step = self.step()
                step(HEAD, "before")
                self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")

                def flaky(method, url, body=None, token=None, headers=None):
                    if method == "POST" and url.endswith("/heartbeat"):
                        if isinstance(failure, Exception):
                            raise failure
                        return failure, {}
                    return self.server(method, url, body, token, headers)
                with self.assertRaises(qa_role.QaError):
                    self.step(http=flaky, run=self.state)(HEAD, "before")
                self.assertNotIn("verdict", self.state["qa"])
                self.assertNotIn("DELETE", [m for m, _ in self.server.verbs()])     # the lease was never confirmed
                self.assertEqual(self.step(run=self.state)(HEAD, "before").outcome, "pass")    # a healthy heartbeat: taken

    def test_a_create_of_the_qas_task_that_fails_closes_the_allocation_and_the_next_attempt_has_a_new_key(self):
        broken = {"on": True}
        real = self.board.kanban

        def kanban(*args):
            if broken["on"]:
                raise RuntimeError("hermes kanban create failed")
            return real(*args)
        step = qa_role.RoleQa(self.project, self.state_dir, self.state, role=role_of(self.project), scenario=CARD, kanban=kanban,
                                     board_task=self.board.board_task, save=lambda s: self.saved.append(json.dumps(s)),
                                     taken=(), http=self.server, qa=self.chosen)
        with self.assertRaises(RuntimeError):
            step(HEAD, "before")
        self.assertEqual(self.server.alive, set())                      # closed
        broken["on"] = False
        self.assertIsNone(step(HEAD, "before"))
        keys = [h["Idempotency-Key"] for (m, p, *_), h in zip(self.server.calls, self.server.headers) if (m, p) == ("POST", "allocations")]
        self.assertEqual(len(set(keys)), 2)                             # the server would hand back the closed a-1
        self.assertEqual(self.state["qa"]["allocation"], "a-2")
        self.assertEqual(self.server.alive, {"a-2"})

    def test_the_state_is_saved_with_the_step(self):
        self.step()(HEAD, "before")
        self.assertTrue(any('"task": "t_1"' in text for text in self.saved))


class Wire(StepCase):
    """The step over real HTTP (`http_json`, no fake of the client) against a local server that answers as acme's
    allocations controller does: strict create body, `{allocation, resources}`, a heartbeat of `{}`, DELETE."""

    def setUp(self):
        super().setUp()
        import http.server
        import threading
        seen = self.seen = []
        outer, self.deleted = self, False

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, code, body):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path, json.loads(raw) if raw else None))
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                body = json.loads(self.rfile.peek(int(self.headers.get("Content-Length") or 0)) or b"null")
                if self.path == "/allocations":
                    refusal = create_refusal({"Idempotency-Key": self.headers.get("Idempotency-Key")}, body)
                    return self.reply(refusal[0], {"code": refusal[1]}) if refusal \
                        else self.reply(201, {"allocation": {"id": "a-9"}, "resources": accepted(body, 9)})
                return self.reply(200, {}) if body == {} else self.reply(400, {"code": "invalid_allocation_heartbeat"})

            def do_GET(self):
                self.reply(200, {"allocation": {"id": "a-9", "state": "closed" if outer.deleted else "active",
                                                "pendingOperationIds": [], "cleanupBlockers": []}})

            def do_DELETE(self):
                outer.deleted = True
                self.reply(200, {})

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.project = Project(name="p", repo="/r", key="acme", stand={
            "adapter": "allocation_server", "url": f"http://127.0.0.1:{self.httpd.server_port}", "policy": POLICY,
            "scope": SCOPE, "resources": RESOURCES})

    def test_a_whole_step_goes_over_the_wire_in_the_shape_the_server_accepts(self):
        step = self.step(http=allocation_server.http_json)
        self.assertIsNone(step(HEAD, "before"))
        self.assertIsNone(step(HEAD, "before"))
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="seen")
        self.assertEqual(step(HEAD, "before").outcome, "pass")
        self.assertEqual([(m, p) for m, p, _ in self.seen],
                         [("POST", "/allocations"), ("POST", "/allocations/a-9/heartbeat"),
                          ("POST", "/allocations/a-9/heartbeat"), ("GET", "/allocations/a-9"),
                          ("DELETE", "/allocations/a-9"), ("GET", "/allocations/a-9")])
        self.assertEqual(self.seen[1][2], {})


class RoleOfTheStep(StepCase):
    """The check names its role in the record of its step; a record stored before it did is finished the same way."""

    def test_a_step_names_the_role_in_its_record_and_the_brief_is_the_roles(self):
        self.assertIsNone(self.step()(HEAD, "before"))
        self.assertEqual(self.state["qa"]["role"], "qa")
        self.assertIn("roles/qa.md", self.board.body())

    def test_a_step_stored_without_a_role_is_finished_and_its_lease_is_released(self):
        self.step()(HEAD, "before")
        del self.state["qa"]["role"]                    # a record of the code that did not name the role
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="seen")
        verdict = self.step()(HEAD, "before")
        self.assertEqual((verdict.outcome, verdict.sha), ("pass", HEAD))
        self.assertTrue(self.state["qa"]["closed"])
        self.assertEqual(self.server.alive, set())

    def test_the_local_delivery_makes_its_step_with_the_role(self):
        from types import SimpleNamespace
        from singlepane.core import local_delivery
        tracker = SimpleNamespace(handoff_port=lambda project: None)       # the run is in no group: the port is not read
        step = local_delivery.step_of(self.project, self.state_dir, self.state, tracker, None, scenario=CARD)
        self.assertIsInstance(step, qa_role.RoleQa)
        self.assertEqual(step.role.name, "qa")

    def test_nothing_imports_the_old_qa_step_module(self):
        import re
        root = Path(__file__).resolve().parent.parent
        self.assertFalse((root / "singlepane" / "core" / "qa_step.py").exists())
        found = [str(path.relative_to(root)) for folder in ("singlepane", "tests") for path in (root / folder).rglob("*.py")
                 if re.search(r"\bqa_step\b", path.read_text()) and path != Path(__file__).resolve()]
        self.assertEqual(found, [])

    def test_a_project_whose_roles_have_no_qa_cannot_make_the_live_check(self):
        from types import SimpleNamespace
        from singlepane.core import local_delivery
        project = SimpleNamespace(name="p", roles=SimpleNamespace(roles={}))
        with self.assertRaisesRegex(qa_role.QaError, "no role `qa`"):
            local_delivery.qa_role_of(project)


if __name__ == "__main__":
    unittest.main()
