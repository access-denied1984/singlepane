#!/usr/bin/env python3
"""The step `check` (check_step.py): the live check as a harness step, the same for every project. The harness asks the
server for an Allocation for the time of the step (`POST /allocations`, a heartbeat on every pass, `DELETE` when the step
ends), creates the board task of a tester (a profile that is neither the author nor the reviewer) with the card's
scenario and criterion, and takes `pass`/`fail` with evidence from the task's result. The result is bound to the head it
was asked for; a head or a stage that changed voids the earlier step. The board and the server are fakes here.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import check_step  # noqa: E402
from agent_harness.config import Project  # noqa: E402

HEAD, OTHER = "a" * 40, "b" * 40
CARD = "## Цель\nОткрыть дверь.\n\n## Сценарий\n1. Зайти.\n2. Открыть дверь.\n\n## Критерий\nДверь открыта."


class Board:
    """`hermes kanban create` and `show --json`: tasks the tester has or has not finished."""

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
            {"profile": "tester", "outcome": "completed", "summary": "walked it", "metadata": metadata}]}

    def body(self, index=0):
        args = self.created[index]
        return args[args.index("--body") + 1]


class Server:
    """The allocation API: POST /allocations, POST /allocations/<id>/heartbeat, DELETE /allocations/<id>."""

    def __init__(self):
        self.calls, self.alive, self.count = [], set(), 0

    def __call__(self, method, url, body=None, token=None):
        self.calls.append((method, url.split("//", 1)[1].split("/", 1)[1], body, token))
        path = url.rsplit("/allocations", 1)[1]
        if method == "POST" and path == "":
            self.count += 1
            self.alive.add(f"a-{self.count}")
            return 201, {"id": f"a-{self.count}", "connection": {"host": "stand-1", "port": 7001}}
        alloc = path.split("/")[1]
        if method == "POST":
            return (200, {}) if alloc in self.alive else (404, {})
        self.alive.discard(alloc)
        return 204, {}

    def verbs(self):
        return [(m, p) for m, p, *_ in self.calls]


class StepCase(unittest.TestCase):
    def setUp(self):
        self.board, self.server, self.saved = Board(), Server(), []
        self.state = {"id": "acme-9", "ref": "ACME-9", "number": 9, "title": "Check", "worktree": "/w/acme-9",
                    "worker": "claude-a", "reviewer": "codex-r", "target": "master", "tasks": ["t_0"]}
        self.project = Project(name="p", repo="/r", key="acme", tester="tester", allocations="https://stand:9000")

    def step(self, project=None, run=None, **kw):
        kw.setdefault("http", self.server)
        return check_step.BoardCheck(project or self.project, "/state", run if run is not None else self.state,
                                     scenario=CARD, kanban=self.board.kanban, board_task=self.board.board_task,
                                     save=lambda s: self.saved.append(json.dumps(s)),
                                     taken=kw.pop("taken", ()), **kw)


class Start(StepCase):
    def test_the_first_call_asks_the_server_for_an_allocation_and_creates_the_testers_task_and_waits(self):
        self.assertIsNone(self.step()(HEAD, "before"))
        self.assertEqual(self.server.verbs(), [("POST", "allocations")])
        self.assertEqual(self.server.calls[0][2]["sha"], HEAD)
        (create,) = self.board.created
        self.assertEqual(create[create.index("--assignee") + 1], "tester")
        body = self.board.body()
        for wanted in (HEAD, "Открыть дверь", "Дверь открыта", "stand-1", "a-1", "kanban_complete"):
            self.assertIn(wanted, body)
        self.assertEqual(self.state["check"]["allocation"], "a-1")

    def test_a_second_pass_while_the_tester_works_heartbeats_and_creates_nothing_more(self):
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
            step = self.step(Project(name="p", repo="/r", key="acme", tester="tester", allocations="https://stand:9000",
                                     allocations_token_file=token.name))
            step(HEAD, "after")
        self.assertEqual(self.server.calls[0][3], "s3cret")
        bare = Project(name="p", repo="/r", key="acme", tester="tester")
        run = {k: v for k, v in self.state.items() if k != "check"}
        check_step.BoardCheck(bare, "/state", run, scenario=CARD, kanban=self.board.kanban,
                              board_task=self.board.board_task, http=self.server, save=lambda s: None)(HEAD, "after")
        self.assertEqual(len(self.server.calls), 1)                 # the second project has nothing to allocate
        self.assertNotIn("allocation", run["check"])
        self.assertEqual(len(self.board.created), 2)

    def test_the_tester_is_neither_the_author_nor_the_reviewer_of_the_run_or_of_the_batch(self):
        for profile in ("claude-a", "codex-r", "member-worker"):
            project = Project(name="p", repo="/r", key="acme", tester=profile)
            with self.assertRaises(check_step.CheckError) as stopped:
                self.step(project, taken=("member-worker",))(HEAD, "before")
            self.assertIn("tester", str(stopped.exception))
        self.assertEqual((self.board.created, self.server.calls), ([], []))

    def test_a_project_with_no_tester_has_no_check_and_asks_for_nothing(self):
        with self.assertRaises(check_step.CheckError):
            self.step(Project(name="p", repo="/r", key="acme", allocations="https://stand:9000"))(HEAD, "before")
        self.assertEqual(self.server.calls, [])

    def test_an_allocation_the_server_refuses_creates_no_task(self):
        def refusing(method, url, body=None, token=None):
            return 409, {"error": "no free stand"}
        with self.assertRaises(check_step.CheckError) as stopped:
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
        self.assertEqual(self.server.verbs()[-1], ("DELETE", "allocations/a-1"))
        self.assertEqual(self.server.alive, set())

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
        with self.assertRaises(check_step.CheckError):
            step(HEAD, "before")
        self.assertEqual(self.server.alive, set())

    def test_the_repeat_call_after_a_result_gives_the_same_result_without_asking_the_server_again(self):
        step = self.started()
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        step(HEAD, "before")
        calls = len(self.server.calls)
        self.assertEqual(step(HEAD, "before").outcome, "pass")
        self.assertEqual((len(self.server.calls), len(self.board.created)), (calls, 1))


class Voided(StepCase):
    def test_a_new_head_voids_the_old_step_closes_its_allocation_and_starts_again(self):
        step = self.step()
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")      # the old result must not be reused
        self.assertIsNone(step(OTHER, "before"))
        self.assertEqual(len(self.board.created), 2)
        self.assertEqual(self.state["check"]["sha"], OTHER)
        self.assertEqual(self.server.alive, {"a-2"})

    def test_the_other_stage_is_another_step(self):
        step = self.step()
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        self.assertIsNone(step(HEAD, "after"))
        self.assertEqual(len(self.board.created), 2)

    def test_a_lease_the_server_no_longer_knows_is_lost_and_the_next_call_starts_a_new_step(self):
        step = self.step()
        step(HEAD, "before")
        self.server.alive.clear()                          # the lease expired on the server
        with self.assertRaises(check_step.LeaseLost):
            step(HEAD, "before")
        self.assertNotIn("check", self.state)
        self.assertIsNone(step(HEAD, "before"))
        self.assertEqual(len(self.board.created), 2)
        self.assertEqual(self.server.alive, {"a-2"})

    def test_a_result_that_came_after_the_lease_ran_out_is_not_taken(self):
        step = self.step()
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        self.server.alive.clear()
        with self.assertRaises(check_step.LeaseLost):
            step(HEAD, "before")

    def test_the_state_is_saved_with_the_step(self):
        self.step()(HEAD, "before")
        self.assertTrue(any('"task": "t_1"' in text for text in self.saved))


class Http(unittest.TestCase):
    """`http_json` against a real local server: what a refusal, an empty answer and a dead server look like."""

    def setUp(self):
        import http.server
        import threading
        seen = self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, code, body=b""):
                seen.append((self.command, self.path, self.headers.get("Authorization"), self.rfile.read(
                    int(self.headers.get("Content-Length") or 0))))
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                self.reply(201, b'{"id": "a-7"}') if self.path == "/allocations" else self.reply(404)

            def do_DELETE(self):
                self.reply(204)

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    def test_a_call_carries_the_token_and_the_body_and_a_refusal_is_a_status(self):
        self.assertEqual(check_step.http_json("POST", f"{self.url}/allocations", {"sha": HEAD}, "tok"), (201, {"id": "a-7"}))
        self.assertEqual(self.seen[0][2], "Bearer tok")
        self.assertEqual(json.loads(self.seen[0][3]), {"sha": HEAD})
        self.assertEqual(check_step.http_json("POST", f"{self.url}/allocations/a-7/heartbeat"), (404, {}))
        self.assertEqual(check_step.http_json("DELETE", f"{self.url}/allocations/a-7"), (204, {}))

    def test_a_server_that_is_not_there_is_a_check_error(self):
        self.httpd.shutdown()
        with self.assertRaises(check_step.CheckError):
            check_step.http_json("POST", f"{self.url}/allocations", {}, timeout=2)


if __name__ == "__main__":
    unittest.main()
