"""The step `qa` reaches its stand only through port `stand`: settings, the stored lease, recovery after a restart,
a release on every end and an unconfirmed release that is never counted as done."""
import json
import unittest

from test_qa_step import HEAD, OTHER, POLICY, RESOURCES, SCOPE, StepCase

from singlepane.core import qa_step
from singlepane.core.items import Store
from singlepane.ports import stand
from singlepane.settings import config
from singlepane.settings.config import Project


def raising(error):
    def call(*args):
        raise error
    return call


class FakeStand:
    """A stand adapter that records its calls."""

    def __init__(self, **answers):
        self.calls, self.answers = [], {"release": "released", "status": "active", **answers}

    def allocate(self, run, head, resources):
        self.calls.append(("allocate", run["idempotency_key"]))
        result = self.answers.get("allocate", {"id": "s-1", "lease_until": None})
        if isinstance(result, list):
            result = result.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def extend(self, id):
        self.calls.append(("extend", id))

    def release(self, id):
        self.calls.append(("release", id))
        return self.answers["release"]

    def status(self, id):
        self.calls.append(("status", id))
        return self.answers["status"]


class Settings(StepCase):
    def test_the_stand_table_names_the_adapter_and_its_options(self):
        project = Project(name="p", repo="/r", key="acme", stand={
            "adapter": "allocation_server", "url": "https://stand:9000", "policy": POLICY, "scope": SCOPE,
            "resources": RESOURCES})
        self.step(project)(HEAD, "before")
        self.assertEqual(self.server.verbs(), [("POST", "allocations")])
        self.assertEqual(self.server.calls[0][2]["initialResources"], RESOURCES)

    def test_the_old_keys_are_still_read_when_there_is_no_stand_table(self):
        self.assertEqual(config.stand_settings(self.project),
                         ("allocation_server", {"url": "https://stand:9000", "token_file": None, "policy": POLICY,
                                                "scope": SCOPE}, RESOURCES))
        self.assertEqual(config.stand_settings(Project(name="p", repo="/r", key="acme"))[0], "none")

    def test_the_stand_table_wins_over_the_old_keys(self):
        project = Project(name="p", repo="/r", key="acme", allocations="https://old:1", stand={"adapter": "none"})
        self.assertEqual(config.stand_settings(project), ("none", {}, []))

    def test_a_stand_table_without_an_adapter_is_a_config_error(self):
        with self.assertRaises(config.ConfigError):
            config.checked_settings("p", {"repo": "/r", "key": "k", "stand": {"url": "x"}})

    def test_a_given_stand_is_used_instead_of_the_settings(self):
        fake = FakeStand()
        self.step(stand=fake)(HEAD, "before")
        self.assertEqual(fake.calls[0][0], "allocate")
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.state["qa"]["allocation"], "s-1")


class Died(Exception):
    pass


class StoredLease(StepCase):
    """The lease is on the run attempt before the request and after the answer; any restart finds it."""

    def test_the_requested_lease_is_saved_before_the_request_goes_out(self):
        seen = []

        def watching(method, url, body=None, token=None, headers=None):
            if method == "POST" and url.endswith("/allocations"):
                seen.append(json.loads(json.dumps(self.state["qa"]["lease"])))
            return self.server(method, url, body, token, headers)
        self.step(http=watching)(HEAD, "before")
        (lease,) = seen
        self.assertEqual((lease["state"], lease["head"]), ("requested", HEAD))
        self.assertEqual(lease["idempotency_key"], self.server.headers[0]["Idempotency-Key"])
        self.assertEqual(self.state["qa"]["lease"]["state"], "allocated")
        self.assertEqual(self.state["qa"]["lease"]["lease_id"], "a-1")

    def test_a_crash_between_the_allocation_request_and_recording_its_answer_yields_one_allocation(self):
        disk = []

        def save(run):
            if run["qa"].get("lease", {}).get("state") == "allocated":
                raise Died("the process died after the stand answered")
            disk.append(json.dumps(run))
        with self.assertRaises(Died):
            self.step(save=save)(HEAD, "before")
        self.assertEqual(self.server.count, 1)
        run = json.loads(disk[-1])
        self.assertEqual(run["qa"]["lease"]["state"], "requested")
        self.assertNotIn("allocation", run["qa"])
        self.assertIsNone(self.step(run=run)(HEAD, "before"))
        posts = [h["Idempotency-Key"] for (m, p, *_), h in zip(self.server.calls, self.server.headers)
                 if (m, p) == ("POST", "allocations")]
        self.assertEqual((len(posts), len(set(posts)), self.server.count), (2, 1, 1))
        self.assertEqual((run["qa"]["allocation"], run["qa"]["lease"]["state"]), ("a-1", "allocated"))
        self.assertEqual(len(self.board.created), 1)
        self.assertIn("c-world", self.board.body())

    def test_a_status_the_stand_cannot_tell_is_routed_to_the_owner_with_the_lease_evidence(self):
        run = Restart.crashed(self)

        def blind(method, url, body=None, token=None, headers=None):
            if method == "GET":
                return 500, {}
            return self.server(method, url, body, token, headers)
        with self.assertRaises(qa_step.QaError):
            self.step(run=run, http=blind)(HEAD, "before")
        (item,) = Store(self.state_dir).read("run:acme-9")["items"]
        self.assertEqual((item["status"], item["source"]), ("open", "stand"))
        self.assertIn("a-1", item["text"])
        self.assertIn(run["qa"]["lease"]["idempotency_key"], item["text"])

    def test_an_unconfirmed_release_stays_recorded_is_routed_and_closes_when_the_stand_confirms(self):
        fake = FakeStand(release="unconfirmed")
        step = self.step(stand=fake)
        step(HEAD, "before")
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        with self.assertRaises(qa_step.AllocationOpen):
            step(HEAD, "before")
        self.assertEqual(self.state["qa"]["lease"]["state"], "unconfirmed")
        (item,) = Store(self.state_dir).read("run:acme-9")["items"]
        self.assertEqual((item["status"], item["source"]), ("open", "stand"))
        with self.assertRaises(qa_step.AllocationOpen):
            step(HEAD, "before")
        self.assertEqual(len(Store(self.state_dir).read("run:acme-9")["items"]), 1)      # told once
        fake.answers["release"] = "released"
        self.assertEqual(step(HEAD, "before").outcome, "pass")
        self.assertEqual(self.state["qa"]["lease"]["state"], "released")
        (item,) = Store(self.state_dir).read("run:acme-9")["items"]
        self.assertEqual(item["status"], "done")


class Stopped(StepCase):
    """A restart between the saved answer and adopt, and runs stored before the lease record existed."""

    def test_a_stop_between_the_saved_answer_and_adopt_then_a_gone_lease_takes_a_new_key(self):
        disk = []

        def save(run):
            if run["qa"].get("allocation"):
                raise Died("the process died before adopt was saved")
            disk.append(json.dumps(run))
        with self.assertRaises(Died):
            self.step(save=save)(HEAD, "before")
        run = json.loads(disk[-1])
        self.assertEqual(run["qa"]["lease"]["state"], "allocated")
        self.assertNotIn("allocation", run["qa"])
        self.server.expire()
        self.assertIsNone(self.step(run=run)(HEAD, "before"))
        keys = [h["Idempotency-Key"] for (m, p, *_), h in zip(self.server.calls, self.server.headers)
                if (m, p) == ("POST", "allocations")]
        self.assertEqual(len(set(keys)), 2)
        self.assertEqual(run["qa"]["allocation"], "a-2")
        self.assertEqual(run["qa"]["lease"]["state"], "allocated")

    def legacy(self, task):
        self.step()(HEAD, "before")
        run = json.loads(json.dumps(self.state))
        run["qa"].pop("lease")                 # stored before the lease record existed
        if not task:
            del run["qa"]["task"]
            run.pop("attempts", None)
        return run

    def test_an_active_old_record_is_released_when_the_qa_finishes(self):
        run = self.legacy(task=True)
        fake = FakeStand()
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        self.assertEqual(self.step(run=run, stand=fake)(HEAD, "before").outcome, "pass")
        self.assertIn(("release", "a-1"), fake.calls)
        self.assertTrue(run["qa"]["closed"])

    def test_an_old_record_is_finalized_with_a_release(self):
        run = self.legacy(task=True)
        fake = FakeStand()
        self.step(run=run, stand=fake).finalize(run["qa"])
        self.assertIn(("release", "a-1"), fake.calls)
        self.assertTrue(run["qa"]["cleanup_verified"])

    def test_an_old_record_before_the_task_is_recovered_not_replaced(self):
        run = self.legacy(task=False)
        before = self.server.count
        self.board.created.clear()
        self.assertIsNone(self.step(run=run)(HEAD, "before"))
        self.assertEqual((self.server.count, run["qa"]["allocation"]), (before, "a-1"))
        self.assertEqual([v for v in self.server.verbs() if v[0] == "POST"], [("POST", "allocations")])   # status only
        self.assertEqual(len(self.board.created), 1)
        self.assertEqual(run["qa"]["lease"]["lease_id"], "a-1")


class Lease(StepCase):
    def test_the_lease_is_stored_on_the_attempt_before_the_scenario_starts(self):
        seen = []
        real = self.board.kanban

        def kanban(*args):
            seen.append(json.loads(json.dumps(self.state.get("qa"))))     # what was stored when the task is created
            return real(*args)
        step = self.step()
        step.kanban = kanban
        step(HEAD, "before")
        stored = seen[0]
        self.assertEqual(stored["allocation"], "a-1")
        self.assertIn(HEAD, stored["idempotency_key"])
        self.assertIsNone(stored["lease_until"])
        self.assertTrue(any('"allocation": "a-1"' in text and '"task"' not in text for text in self.saved))

    def test_lease_until_is_stored_when_the_server_names_it_and_is_none_otherwise(self):
        def with_lease(method, url, body=None, token=None, headers=None):
            status, answer = self.server(method, url, body, token, headers)
            if method == "POST" and url.endswith("/allocations"):
                answer["allocation"]["leaseUntil"] = "2026-12-03T12:00:00Z"
            return status, answer
        self.step(http=with_lease)(HEAD, "before")
        self.assertEqual(self.state["qa"]["lease_until"], "2026-12-03T12:00:00Z")

    def test_an_allocate_with_an_unknown_outcome_is_retried_with_the_same_key(self):
        fake = FakeStand(allocate=[stand.StandError("unknown", "502"), stand.StandError("unreachable", "reset"),
                                   {"id": "s-1", "lease_until": None}])
        self.step(stand=fake)(HEAD, "before")
        keys = [key for name, key in fake.calls if name == "allocate"]
        self.assertEqual((len(keys), len(set(keys))), (3, 1))
        self.assertEqual(self.state["qa"]["idempotency_key"], keys[0])

    def test_a_refusal_is_not_retried(self):
        fake = FakeStand(allocate=[stand.StandError("refused", "no free stand")])
        with self.assertRaisesRegex(qa_step.QaError, "no free stand"):
            self.step(stand=fake)(HEAD, "before")
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.board.created, [])

    def test_an_outcome_that_stays_unknown_is_a_check_error(self):
        fake = FakeStand(allocate=[stand.StandError("unknown", "502")] * 3)
        with self.assertRaises(qa_step.QaError):
            self.step(stand=fake)(HEAD, "before")
        self.assertEqual(self.board.created, [])


class Restart(StepCase):
    def crashed(self):
        """A run whose step stored the lease and died before the QA's task existed."""
        self.step()(HEAD, "before")
        run = json.loads(json.dumps(self.state))
        del run["qa"]["task"]
        run.pop("attempts", None)
        return run

    def test_a_restart_finds_the_stored_lease_and_does_not_allocate_twice(self):
        run = self.crashed()
        self.board.created.clear()
        self.assertIsNone(self.step(run=run)(HEAD, "before"))
        self.assertEqual([v for v in self.server.verbs() if v[0] == "POST"], [("POST", "allocations")])
        self.assertEqual(run["qa"]["allocation"], "a-1")
        self.assertEqual(len(self.board.created), 1)
        self.assertIn("a-1", self.board.body())
        self.assertIn("c-world", self.board.body())              # the QA gets the resources the first answer named
        self.assertEqual(self.server.count, 1)

    def test_a_lease_the_server_answers_404_for_is_kept_and_not_replaced(self):
        run = self.crashed()
        self.server.alive.clear()
        self.server.closed.clear()
        before = self.server.count
        with self.assertRaises(qa_step.AllocationOpen):
            self.step(run=run)(HEAD, "before")
        self.assertEqual((self.server.count, run["qa"]["allocation"]), (before, "a-1"))
        self.assertFalse(run["qa"].get("closed"))
        self.assertNotIn("qa_history", run)

    def test_a_lease_the_server_reports_closed_with_cleanup_confirmed_is_replaced_by_a_new_allocation_with_a_new_key(self):
        run = self.crashed()
        self.server.expire()                # `closed` keeps a-1: the server reports it closed, its cleanup done
        self.assertIsNone(self.step(run=run)(HEAD, "before"))
        keys = [h["Idempotency-Key"] for (m, p, *_), h in zip(self.server.calls, self.server.headers)
                if (m, p) == ("POST", "allocations")]
        self.assertEqual(len(set(keys)), 2)
        self.assertEqual(run["qa"]["allocation"], "a-2")
        self.assertEqual(run["qa_history"][-1]["allocation"], "a-1")

    def test_a_lease_whose_state_cannot_be_read_is_not_replaced_and_not_reused(self):
        run = self.crashed()

        def blind(method, url, body=None, token=None, headers=None):
            if method == "GET":
                return 500, {}
            return self.server(method, url, body, token, headers)
        before = self.server.count
        with self.assertRaises(qa_step.QaError) as stopped:
            self.step(run=run, http=blind)(HEAD, "before")
        self.assertIn("a-1", str(stopped.exception))
        self.assertEqual((self.server.count, run["qa"]["allocation"]), (before, "a-1"))


class Release(StepCase):
    def started(self, **kw):
        step = self.step(**kw)
        step(HEAD, "before")
        return step

    def test_the_lease_is_released_on_a_pass_a_fail_and_a_missing_verdict(self):
        for finish in (dict(verdict="pass", sha=HEAD, evidence="x"), dict(verdict="fail", sha=HEAD, evidence="x"),
                       dict(note="no verdict")):
            with self.subTest(finish=finish):
                self.setUp()
                fake = FakeStand()
                step = self.started(stand=fake)
                self.board.finish("t_1", **finish)
                try:
                    step(HEAD, "before")
                except qa_step.QaError:
                    pass
                self.assertIn(("release", "s-1"), fake.calls)

    def test_the_lease_is_released_when_the_step_is_superseded(self):
        fake = FakeStand()
        step = self.started(stand=fake)
        step(OTHER, "before")
        self.assertIn(("release", "s-1"), fake.calls)

    def test_the_lease_is_released_when_the_qa_task_cannot_be_created(self):
        fake = FakeStand()
        step = self.step(stand=fake)
        step.kanban = raising(RuntimeError("no board"))
        with self.assertRaises(RuntimeError):
            step(HEAD, "before")
        self.assertIn(("release", "s-1"), fake.calls)
        self.assertNotIn("qa", self.state)

    def test_an_unconfirmed_release_is_never_counted_as_done_and_the_next_pass_releases_again(self):
        fake = FakeStand(release="unconfirmed")
        step = self.started(stand=fake)
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        with self.assertRaises(qa_step.AllocationOpen):
            step(HEAD, "before")
        self.assertFalse(self.state["qa"].get("closed"))
        self.assertNotIn("verdict", self.state["qa"])
        fake.answers["release"] = "released"
        self.assertEqual(step(HEAD, "before").outcome, "pass")
        self.assertTrue(self.state["qa"]["closed"])

    def test_a_release_that_fails_on_the_wire_is_a_refusal_to_close_not_a_close(self):
        fake = FakeStand()
        fake.release = raising(stand.StandError("unreachable", "reset"))
        step = self.started(stand=fake)
        self.board.finish("t_1", verdict="pass", sha=HEAD, evidence="x")
        with self.assertRaises(qa_step.AllocationOpen):
            step(HEAD, "before")


class LostLease(StepCase):
    def test_a_lost_lease_with_unconfirmed_cleanup_is_not_closed_and_keeps_the_step(self):
        fake = FakeStand(status="gone", release="unconfirmed")
        fake.extend = raising(stand.StandError("refused", "404"))
        step = self.step(stand=fake)
        step(HEAD, "before")
        with self.assertRaises(qa_step.AllocationOpen):
            step(HEAD, "before")
        self.assertNotIn("closed", self.state["qa"])
        self.assertNotIn("qa_history", self.state)
        fake.answers["release"] = "released"
        with self.assertRaises(qa_step.LeaseLost):
            step(HEAD, "before")
        self.assertEqual(self.state["qa_history"][-1]["allocation"], "s-1")
        self.assertTrue(self.state["qa_history"][-1]["closed"])

    def test_a_lost_retained_lease_is_released_before_it_is_forgotten(self):
        fake = FakeStand(status="gone", release="unconfirmed")
        fake.extend = raising(stand.StandError("refused", "404"))
        step = self.step(stand=fake, retain=True)
        step(HEAD, "before")
        with self.assertRaises(qa_step.AllocationOpen):
            step(HEAD, "before")
        self.assertIn("qa", self.state)
        self.assertIn(("release", "s-1"), fake.calls)

    def test_a_gone_lease_after_a_restart_is_replaced_only_after_its_release_is_confirmed(self):
        run = Restart.crashed(self)
        fake = FakeStand(status="gone", release="unconfirmed")
        with self.assertRaises(qa_step.AllocationOpen):
            self.step(run=run, stand=fake)(HEAD, "before")
        self.assertEqual(run["qa"]["allocation"], "a-1")
        self.assertNotIn("qa_history", run)
        self.assertNotIn("allocate", [name for name, *_ in fake.calls])
        fake.answers["release"] = "released"
        self.step(run=run, stand=fake)(HEAD, "before")
        self.assertEqual(run["qa_history"][-1]["allocation"], "a-1")
        self.assertEqual(run["qa"]["allocation"], "s-1")


class Heartbeat(StepCase):
    def test_a_refused_heartbeat_of_a_lease_that_is_still_active_is_not_a_lost_lease(self):
        fake = FakeStand()
        fake.extend = raising(stand.StandError("refused", "403"))
        step = self.step(stand=fake)
        step(HEAD, "before")
        with self.assertRaises(qa_step.QaError) as stopped:
            step(HEAD, "before")
        self.assertNotIsInstance(stopped.exception, qa_step.LeaseLost)

    def test_a_heartbeat_of_a_lease_the_stand_calls_gone_is_a_lost_lease(self):
        fake = FakeStand(status="gone")
        fake.extend = raising(stand.StandError("refused", "404"))
        step = self.step(stand=fake)
        step(HEAD, "before")
        with self.assertRaises(qa_step.LeaseLost):
            step(HEAD, "before")


if __name__ == "__main__":
    unittest.main()
