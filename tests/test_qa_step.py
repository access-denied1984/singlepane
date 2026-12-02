#!/usr/bin/env python3
"""The step `qa` (qa_step.py): the live check as a harness step, the same for every project. The harness asks the
server for an Allocation for the time of the step (`POST /allocations`, a heartbeat on every pass, `DELETE` when the step
ends), creates the board task of a QA (a profile that is neither the author nor the reviewer) with the card's
scenario and criterion, and takes `pass`/`fail` with evidence from the task's result. The result is bound to the head it
was asked for; a head or a stage that changed voids the earlier step. The board and the server are fakes here.
"""
import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import qa_step  # noqa: E402
from singlepane.settings.config import Project  # noqa: E402

HEAD, OTHER = "a" * 40, "b" * 40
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


POLICY = "11111111-1111-4111-8111-111111111111"
WORLD = "22222222-2222-4222-8222-222222222222"
SCOPE = {"resourceSelectors": [{"kind": "world", "ids": [WORLD]}], "actions": ["game.read", "game.operate"]}
RESOURCES = [{"requestKey": "world", "type": "world", "source": {"kind": "template", "version": 1, "selector": "grant-default"},
              "spec": {"name": "check-world"}}]
CREATE_KEYS = {"schemaVersion", "purpose", "externalRef", "policyId", "requestedScope", "initialResources"}
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
REQUEST_KEY = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
KINDS = {"world", "game", "server", "service", "workspace", "gateway", "farm", "template", "artifact"}
ACTIONS = {"game.read", "game.operate", "results.read", "events.read"}


def create_refusal(headers, body):
    """`(status, code)` the real `POST /allocations` gives, or None when it accepts: the `Idempotency-Key` check of
    allocations.service.create, then `createAllocationSchema` (contract/src/allocations.ts, strict) with the
    resource registry of contract/src/resource-requests.ts (`world`/`template` takes a `grant-default` or a
    `templateId` source and a copy spec: a required slug `name`), then the selector a pool cannot satisfy."""
    key = (headers or {}).get("Idempotency-Key")
    if not key or not key.strip() or len(key) > 200:
        return 400, "idempotency_key_required"
    bad = (400, "invalid_allocation")
    if not isinstance(body, dict) or not body.keys() <= CREATE_KEYS or not {"schemaVersion", "purpose", "policyId", "requestedScope"} <= body.keys():
        return bad
    if body["schemaVersion"] != 1 or not isinstance(body["purpose"], str) or not 1 <= len(body["purpose"]) <= 200:
        return bad
    ref = body.get("externalRef", {"namespace": "x", "key": "x"})
    if not isinstance(ref, dict) or not ref.keys() <= {"namespace", "key", "url"} or not all(
            isinstance(ref.get(k), str) and 1 <= len(ref[k]) <= 200 for k in ("namespace", "key")):
        return bad
    if not isinstance(body["policyId"], str) or not UUID.match(body["policyId"]):
        return bad
    scope = body["requestedScope"]
    if not isinstance(scope, dict) or set(scope) != {"resourceSelectors", "actions"} or not isinstance(scope["actions"], list) \
            or not set(scope["actions"]) <= ACTIONS or len(set(scope["actions"])) != len(scope["actions"]):
        return bad
    for selector in scope["resourceSelectors"]:
        if not isinstance(selector, dict) or not selector.keys() <= {"kind", "ids", "poolId"} or selector.get("kind") not in KINDS \
                or ("ids" not in selector and "poolId" not in selector):
            return bad
        if "ids" in selector and (not isinstance(selector["ids"], list) or not selector["ids"]
                                  or not all(isinstance(i, str) and UUID.match(i) for i in selector["ids"])):
            return bad
        if "poolId" in selector and not (isinstance(selector["poolId"], str) and UUID.match(selector["poolId"])):
            return bad
    requests = body.get("initialResources", [])
    if not isinstance(requests, list) or len(requests) > 100:
        return bad
    for request in requests:
        if not isinstance(request, dict) or not request.keys() <= {"requestKey", "type", "source", "spec", "placement", "dependsOn", "references"} \
                or not isinstance(request.get("requestKey"), str) or not REQUEST_KEY.match(request["requestKey"]):
            return bad
        source, spec = request.get("source"), request.get("spec")
        if request.get("type") != "world" or not isinstance(source, dict) or source.get("kind") != "template" or source.get("version") != 1:
            return bad                                   # only world/template is registered here
        if source.keys() not in ({"kind", "version", "selector"}, {"kind", "version", "templateId"}) \
                or source.get("selector", "grant-default") != "grant-default" or not UUID.match(source.get("templateId", WORLD)):
            return bad
        if not isinstance(spec, dict) or not spec.keys() <= {"name", "worldName", "realm", "snapshotOf"} \
                or not isinstance(spec.get("name"), str) or not 1 <= len(spec["name"]) <= 64 or not SLUG.match(spec["name"]):
            return bad
    if len({r["requestKey"] for r in requests}) != len(requests):
        return bad
    if any("poolId" in s for s in scope["resourceSelectors"]):
        return 409, "capability_unavailable"
    return None


def accepted(body, count):
    """`resources`: one `ContainerMutationAccepted` per `initialResources`, in order (allocations.service.create)."""
    return [{"requestKey": r["requestKey"], "containerId": f"c-{r['requestKey']}", "operationId": f"op-{count}-{i}",
             "state": "waiting_executor"} for i, r in enumerate(body.get("initialResources") or [])]


class Server:
    """The real allocation API of acme (contract/src/allocations.ts, allocations.controller.ts): the strict create body
    (`schemaVersion`, `purpose`, `policyId`, `requestedScope`, `externalRef`), the answer `{allocation: {id, ...},
    resources}`, a heartbeat that takes `{}` and nothing else, DELETE of the id. `down` makes a DELETE fail."""

    def __init__(self):
        self.calls, self.headers, self.alive, self.count, self.delete_status = [], [], set(), 0, 200
        self.keys, self.down = {}, False            # Idempotency-Key -> (digest, id), like the server's allocation rows

    def __call__(self, method, url, body=None, token=None, headers=None):
        self.calls.append((method, url.split("//", 1)[1].split("/", 1)[1], body, token))
        self.headers.append(dict(headers or {}))
        if self.down:
            raise qa_step.QaError(f"{method} {url}: connection refused")
        path = url.rsplit("/allocations", 1)[1]
        if method == "POST" and path == "":
            refusal = create_refusal(headers, body)
            if refusal:
                return refusal[0], {"code": refusal[1]}
            key, digest = headers["Idempotency-Key"], json.dumps(body, sort_keys=True)
            if key in self.keys:                    # a repeat of the key: the earlier Allocation, open or not
                prior, known = self.keys[key]
                return (200, {"allocation": {"id": known, "state": "active"}, "resources": accepted(body, 0)}) if prior == digest \
                    else (409, {"code": "idempotency_conflict"})
            self.count += 1
            self.alive.add(f"a-{self.count}")
            self.keys[key] = (digest, f"a-{self.count}")
            return 201, {"allocation": {"id": f"a-{self.count}", "state": "active"}, "resources": accepted(body, self.count)}
        alloc = path.split("/")[1]
        if method == "POST":
            if body != {}:
                return 400, {"code": "invalid_allocation_heartbeat"}
            return (200, {}) if alloc in self.alive else (404, {})
        if self.delete_status >= 400:
            return self.delete_status, {}
        self.alive.discard(alloc)
        return 200, {}

    def verbs(self):
        return [(m, p) for m, p, *_ in self.calls]


class StepCase(unittest.TestCase):
    def setUp(self):
        self.board, self.server, self.saved = Board(), Server(), []
        self.state = {"id": "acme-9", "ref": "ACME-9", "number": 9, "title": "Check", "worktree": "/w/acme-9",
                    "worker": "claude-a", "reviewer": "codex-r", "target": "master", "tasks": ["t_0"]}
        self.project = Project(name="p", repo="/r", key="acme", allocations="https://stand:9000",
                               allocation_policy=POLICY, allocation_scope=SCOPE, allocation_resources=RESOURCES)

    def step(self, project=None, run=None, **kw):
        kw.setdefault("http", self.server)
        return qa_step.BoardQa(project or self.project, "/state", run if run is not None else self.state,
                                     scenario=CARD, kanban=self.board.kanban, board_task=self.board.board_task,
                                     save=lambda s: self.saved.append(json.dumps(s)),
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

    def test_the_create_request_carries_the_idempotency_key_and_the_resources_the_server_is_to_hand_out(self):
        step = self.step()
        step(HEAD, "before")
        (headers,), (body,) = self.server.headers[:1], [self.server.calls[0][2]]
        self.assertTrue(headers["Idempotency-Key"].strip())
        self.assertIn(HEAD, headers["Idempotency-Key"])
        self.assertEqual(body["initialResources"], RESOURCES)
        self.assertIn("c-world", self.board.body())             # what the server accepted, not an empty list

    def test_a_server_that_wants_the_key_refuses_a_request_without_it_and_the_step_sends_it_again_the_same(self):
        self.step()(HEAD, "before")
        again = {k: v for k, v in self.state.items() if k != "qa"}
        self.step(run=again)(HEAD, "before")
        self.assertEqual(self.server.headers[0], self.server.headers[1])   # a retry is the same request to the server

    def test_the_project_settings_of_the_tests_are_a_request_the_real_contract_accepts(self):
        headers = {"Idempotency-Key": "k"}
        body = {"schemaVersion": 1, "purpose": "p", "policyId": POLICY, "requestedScope": SCOPE, "initialResources": RESOURCES}
        self.assertIsNone(create_refusal(headers, body))
        for name, broken in (("a spec without the name", [{**RESOURCES[0], "spec": {}}]),
                             ("a pool selector", None), ("no key", None), ("no resources key slug", [{**RESOURCES[0], "requestKey": "World"}])):
            with self.subTest(name):
                if name == "a pool selector":
                    refused = create_refusal(headers, {**body, "requestedScope": {**SCOPE, "resourceSelectors": [{"kind": "world", "poolId": WORLD}]}})
                    self.assertEqual(refused, (409, "capability_unavailable"))
                elif name == "no key":
                    self.assertEqual(create_refusal({}, body), (400, "idempotency_key_required"))
                else:
                    self.assertEqual(create_refusal(headers, {**body, "initialResources": broken}), (400, "invalid_allocation"))

    def test_a_server_without_the_key_header_is_refused_by_the_fake_like_the_real_one(self):
        status, answer = self.server("POST", "https://stand:9000/allocations",
                                     {"schemaVersion": 1, "purpose": "x", "policyId": POLICY, "requestedScope": SCOPE})
        self.assertEqual((status, answer), (400, {"code": "idempotency_key_required"}))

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
            step = self.step(Project(name="p", repo="/r", key="acme", allocations="https://stand:9000",
                                     allocation_policy=POLICY, allocation_scope=SCOPE,
                                     allocation_resources=RESOURCES, allocations_token_file=token.name))
            step(HEAD, "after")
        self.assertEqual(self.server.calls[0][3], "s3cret")
        bare = Project(name="p", repo="/r", key="acme")
        run = {k: v for k, v in self.state.items() if k != "qa"}
        qa_step.BoardQa(bare, "/state", run, scenario=CARD, kanban=self.board.kanban,
                              board_task=self.board.board_task, http=self.server, save=lambda s: None, qa=self.chosen)(HEAD, "after")
        self.assertEqual(len(self.server.calls), 1)                 # the second project has nothing to allocate
        self.assertNotIn("allocation", run["qa"])
        self.assertEqual(len(self.board.created), 2)

    def test_the_qa_is_chosen_among_the_pools_by_the_chooser_given_the_profiles_that_wrote_or_reviewed(self):
        self.step(taken=("member-worker",))(HEAD, "before")
        self.assertEqual(self.asked, [("claude-a", "codex-r", "member-worker")])

    def test_no_pool_to_run_the_qa_is_a_check_error_and_asks_the_server_for_nothing(self):
        def nobody(taken):
            raise qa_step.QaError("no open pool for the QA")
        with self.assertRaises(qa_step.QaError):
            self.step(qa=nobody)(HEAD, "before")
        self.assertEqual((self.board.created, self.server.calls), ([], []))

    def test_an_allocation_the_server_refuses_creates_no_task(self):
        def refusing(method, url, body=None, token=None, headers=None):
            return 409, {"error": "no free stand"}
        with self.assertRaises(qa_step.QaError) as stopped:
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

    def test_retained_checkpoint_failure_preserves_allocation_for_diagnosis(self):
        step = self.step(retain=True)
        self.assertIsNone(step(HEAD, "pre-retirement"))
        self.board.finish("t_1", verdict="fail", sha=HEAD, stage="pre-retirement", allocationId="a-1",
                          evidence=["restore failed"])
        expected = qa_step.Verdict(HEAD, "pre-retirement", "fail", "restore failed")
        self.assertEqual(step(HEAD, "pre-retirement"), expected)
        self.assertEqual(step(HEAD, "pre-retirement"), expected)
        self.assertIn("a-1", self.server.alive)
        self.assertFalse(any(method == "DELETE" for method, _ in self.server.verbs()))

    def test_unknown_cleanup_never_becomes_done_without_authoritative_readback(self):
        for status in (403, 404, 410):
            with self.subTest(status=status):
                step = self.step(http=lambda *args: (status, {}), retain=True)
                record = {"allocation": "a-1", "expired": True}
                with self.assertRaises(qa_step.CleanupBlocked):
                    step.finalize(record)
                self.assertNotIn("cleanup_verified", record)

    def test_checkpoint_rejects_mismatched_stage_or_allocation(self):
        step = self.step(retain=True)
        self.assertIsNone(step(HEAD, "pre-retirement"))
        for metadata in ({}, {"stage": "before", "allocationId": "a-1"},
                         {"stage": "pre-retirement", "allocationId": "a-2"}):
            with self.subTest(metadata=metadata):
                self.board.finish("t_1", verdict="pass", sha=HEAD, evidence=["restored"], **metadata)
                with self.assertRaisesRegex(qa_step.QaError, "assigned stage and Allocation"):
                    step(HEAD, "pre-retirement")
                self.assertNotIn("verdict", step.run["qa"])

    def test_finalization_requires_readback_and_does_not_repeat_an_accepted_delete(self):
        allocation = {"id": "a-1", "state": "active", "pendingOperationIds": [], "cleanupBlockers": []}
        calls = []

        def http(method, url, body=None, token=None, headers=None):
            calls.append(method)
            if method == "DELETE":
                allocation.update(state="closing", pendingOperationIds=["remove-1"])
                return 202, {"allocation": dict(allocation)}
            self.assertEqual(method, "GET")
            return 200, {"allocation": dict(allocation)}

        step = self.step(http=http, retain=True)
        record = {"allocation": "a-1"}
        with self.assertRaisesRegex(qa_step.AllocationOpen, "has not settled"):
            step.finalize(record)
        self.assertNotIn("cleanup_verified", record)
        allocation.update(state="closed", pendingOperationIds=[])
        step.finalize(record)
        step.finalize(record)
        self.assertTrue(record["cleanup_verified"])
        self.assertEqual(calls, ["GET", "DELETE", "GET", "GET"])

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
        with self.assertRaises(qa_step.QaError):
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
                with self.assertRaises(qa_step.QaError) as stopped:
                    step(HEAD, "before")
                self.assertIn("evidence", str(stopped.exception))
                self.assertNotIn("verdict", self.state["qa"])

    def test_an_arbitrary_summary_is_no_evidence_for_a_pass(self):
        step = self.started()
        self.board.finish("t_1", verdict="pass", sha=HEAD)          # the summary is "walked it", the metadata has no evidence
        with self.assertRaises(qa_step.QaError) as stopped:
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
        with self.assertRaises(qa_step.AllocationOpen) as stopped:      # one the delivery retries by itself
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
                raise qa_step.QaError("DELETE: connection refused")
            return self.server(method, url, body, token, headers)
        step = self.step(http=gone)
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        with self.assertRaises(qa_step.AllocationOpen):
            step(HEAD, "before")
        self.assertFalse(self.state["qa"].get("closed"))

    def test_an_allocation_that_is_already_gone_at_the_delete_counts_as_closed(self):
        step = self.started()
        self.board.finish("t_1", verdict="fail", sha=HEAD, evidence="x")
        self.server.delete_status = 404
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

    def test_a_project_with_a_server_and_no_policy_or_scope_asks_nothing(self):
        for kw in ({"allocation_policy": None}, {"allocation_scope": {}}, {"allocation_resources": []}):
            with self.subTest(kw=kw):
                self.setUp()
                project = Project(name="p", repo="/r", key="acme", allocations="https://stand:9000",
                                  **{"allocation_policy": POLICY, "allocation_scope": SCOPE,
                                     "allocation_resources": RESOURCES, **kw})
                with self.assertRaises(qa_step.QaError) as stopped:
                    self.step(project)(HEAD, "before")
                self.assertIn("allocation_", str(stopped.exception))
                self.assertEqual((self.server.calls, self.board.created), ([], []))

    def test_the_answer_of_the_real_server_nests_the_allocation_and_a_refusal_is_quoted(self):
        def refusing(method, url, body=None, token=None, headers=None):
            return 400, {"code": "invalid_allocation", "errors": [{"path": ["policyId"]}]}
        with self.assertRaises(qa_step.QaError) as stopped:
            self.step(http=refusing)(HEAD, "before")
        self.assertIn("invalid_allocation", str(stopped.exception))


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
        self.server.alive.clear()
        with self.assertRaises(qa_step.LeaseLost):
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
        self.server.alive.clear()                          # the lease expired on the server
        with self.assertRaises(qa_step.LeaseLost):
            step(HEAD, "before")
        self.assertNotIn("qa", self.state)
        self.assertIsNone(step(HEAD, "before"))
        self.assertEqual(len(self.board.created), 2)
        self.assertEqual(self.server.alive, {"a-2"})

    def test_a_new_attempt_after_a_lost_lease_has_its_own_key_and_gets_a_live_allocation_not_the_dead_one(self):
        step = self.step()
        step(HEAD, "before")
        self.server.alive.clear()
        with self.assertRaises(qa_step.LeaseLost):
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
        self.server.alive.clear()
        with self.assertRaises(qa_step.LeaseLost):
            step(HEAD, "before")

    def test_a_pass_after_a_failed_heartbeat_is_not_taken_even_when_the_delete_then_succeeds(self):
        for failure in (qa_step.QaError("POST heartbeat: 503 or a cut connection"), 503):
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
                with self.assertRaises(qa_step.QaError):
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
        step = qa_step.BoardQa(self.project, "/state", self.state, scenario=CARD, kanban=kanban,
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
        self.assertEqual(qa_step.http_json("POST", f"{self.url}/allocations", {"sha": HEAD}, "tok"), (201, {"id": "a-7"}))
        self.assertEqual(self.seen[0][2], "Bearer tok")
        self.assertEqual(json.loads(self.seen[0][3]), {"sha": HEAD})
        self.assertEqual(qa_step.http_json("POST", f"{self.url}/allocations/a-7/heartbeat"), (404, {}))
        self.assertEqual(qa_step.http_json("DELETE", f"{self.url}/allocations/a-7"), (204, {}))

    def test_a_server_that_is_not_there_is_a_check_error(self):
        self.httpd.shutdown()
        with self.assertRaises(qa_step.QaError):
            qa_step.http_json("POST", f"{self.url}/allocations", {}, timeout=2)


class Wire(StepCase):
    """The step over real HTTP (`http_json`, no fake of the client) against a local server that answers as acme's
    allocations controller does: strict create body, `{allocation, resources}`, a heartbeat of `{}`, DELETE."""

    def setUp(self):
        super().setUp()
        import http.server
        import threading
        seen = self.seen = []
        outer = self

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

            def do_DELETE(self):
                self.reply(200, {})

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.project = Project(name="p", repo="/r", key="acme", allocation_policy=POLICY,
                               allocation_scope=SCOPE, allocation_resources=RESOURCES, allocations=f"http://127.0.0.1:{self.httpd.server_port}")

    def test_a_whole_step_goes_over_the_wire_in_the_shape_the_server_accepts(self):
        step = self.step(http=qa_step.http_json)
        self.assertIsNone(step(HEAD, "before"))
        self.assertIsNone(step(HEAD, "before"))
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="seen")
        self.assertEqual(step(HEAD, "before").outcome, "pass")
        self.assertEqual([(m, p) for m, p, _ in self.seen],
                         [("POST", "/allocations"), ("POST", "/allocations/a-9/heartbeat"),
                          ("POST", "/allocations/a-9/heartbeat"), ("DELETE", "/allocations/a-9")])
        self.assertEqual(self.seen[1][2], {})


if __name__ == "__main__":
    unittest.main()
