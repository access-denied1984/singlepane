"""The writes a role's card edit needs from the Forgejo tracker client: create with labels, assignee and blockers,
edit of title and body, assign, block and close with a reason, on a flat project and on a project whose card process
is data (`WorkflowForgejo`), where each write goes through the workflow's own guards. Over the fake Forgejo of the
relations tests."""
import json
import unittest

from singlepane.adapters.forgejo import client as forgejo_client
from singlepane.adapters.forgejo.forgejo_plan import ForgejoPort
from singlepane.ports import tracker
from singlepane.settings import config
from test_forgejo_workflow import FLOW_RAW, FlowCase

BODY = "Примечание: на стенде\n\n## Цель\nСделать.\n"


class Cards(FlowCase):
    def built(self, statuses=None):
        (self.dir / "token").write_text("card-write-token\n")
        (self.dir / ".forgejo" / "issue_template").mkdir(parents=True, exist_ok=True)
        (self.dir / ".forgejo" / "issue_template" / "task.md").write_text(self.template.read_text(encoding="utf-8"),
                                                                       encoding="utf-8")
        project = config.Project(name="acme", repo=str(self.dir), key="ACME", token_file=str(self.dir / "token"),
                                 api=self.api, statuses=FLOW_RAW if statuses is None else statuses)
        return tracker.build(project)

    def sent(self, method, prefix):
        return [json.loads(raw) for m, rest, raw in self.server.log if m == method and rest.startswith(prefix) and raw]

    def writes_of(self, client_call):
        self.writes()
        client_call()
        return self.writes()


class Flat(Cards):
    def built(self, statuses=None):
        return super().built({})

    def test_create_sends_labels_assignee_and_makes_the_blocker_edges(self):
        blocker = self.add("F-1", None)
        bug = self.server.add_label("bug")
        number = self.built().create("A title", "A body", labels=["bug"], assignee="dev", blocked_by=[blocker])
        issue = self.issue(number)
        self.assertEqual((issue["title"], issue["body"], [x["name"] for x in issue["labels"]],
                          [a["login"] for a in issue["assignees"]]), ("A title", "A body", ["bug"], ["dev"]))
        self.assertEqual(self.server.deps[number], [blocker])
        self.assertEqual(self.sent("POST", "/issues")[0]["labels"], [bug["id"]])

    def test_create_with_a_label_the_repository_lacks_writes_nothing(self):
        self.writes()
        with self.assertRaisesRegex(tracker.TrackerError, "nope"):
            self.built().create("t", "b", labels=["nope"])
        self.assertEqual(self.writes(), [])

    def test_create_with_a_status_is_refused_because_a_flat_project_has_none(self):
        self.writes()
        with self.assertRaisesRegex(tracker.TrackerError, "status"):
            self.built().create("t", "b", status="ready")
        self.assertEqual(self.writes(), [])

    def test_a_flat_card_needs_no_readiness_field(self):
        number = self.built().create("t", "b")
        self.assertEqual((self.issue(number)["labels"], self.issue(number)["assignees"]), ([], []))

    def test_create_with_a_missing_blocker_writes_nothing(self):
        self.writes()
        with self.assertRaises(tracker.TrackerError):
            self.built().create("t", "b", blocked_by=[99])
        self.assertEqual(self.writes(), [])

    def test_create_whose_blocker_edge_fails_names_the_card(self):
        blocker = self.add("F-2", None)
        self.server.refusals[("POST", f"/issues/{blocker + 1}/dependencies")] = (422, "no")
        with self.assertRaisesRegex(tracker.TrackerError, rf"#{blocker + 1} was created"):
            self.built().create("t", "b", blocked_by=[blocker])

    def test_edit_writes_the_title_and_the_body_in_one_patch(self):
        number = self.add("F-3", None)
        self.writes()
        self.built().edit(number, "new body", title="new title")
        patches = self.writes()
        self.assertEqual([(m, rest, json.loads(raw)) for m, rest, raw in patches],
                         [("PATCH", f"/issues/{number}", {"body": "new body", "title": "new title"})])
        self.assertEqual((self.issue(number)["title"], self.issue(number)["body"]), ("new title", "new body"))

    def test_edit_with_nothing_to_change_is_refused(self):
        number = self.add("F-4", None)
        self.writes()
        with self.assertRaises(tracker.TrackerError):
            self.built().edit(number)
        self.assertEqual(self.writes(), [])

    def test_assign_adds_the_login_and_keeps_the_others(self):
        number = self.add("F-5", None)
        self.issue(number)["assignees"] = [{"login": "first"}]
        self.built().assign(number, "second")
        self.assertEqual([a["login"] for a in self.issue(number)["assignees"]], ["first", "second"])
        self.writes()
        self.built().assign(number, "second")
        self.assertEqual(self.writes(), [])

    def test_block_makes_the_edge_once_and_refuses_a_card_that_blocks_itself(self):
        first, second = self.add("F-6", None), self.add("F-7", None)
        client = self.built()
        client.block(first, second)             # first blocks second
        self.assertEqual(self.server.deps[second], [first])
        self.writes()
        client.block(first, second)
        self.assertEqual(self.writes(), [])
        with self.assertRaises(tracker.TrackerError):
            client.block(first, first)
        with self.assertRaises(tracker.TrackerError):
            client.block(99, second)
        self.assertEqual(self.writes(), [])

    def test_close_completed_only_closes(self):
        number = self.add("F-8", None)
        self.built().close(number)
        self.assertEqual((self.issue(number)["state"], self.server.comments.get(number)), ("closed", None))

    def test_close_not_planned_closes_and_says_so_in_a_comment(self):
        number = self.add("F-9", None)
        self.built().close(number, "not_planned")
        self.assertEqual(self.issue(number)["state"], "closed")
        self.assertEqual([c["body"] for c in self.server.comments[number]], ["Closed as not planned."])

    def test_close_with_another_reason_writes_nothing(self):
        number = self.add("F-10", None)
        self.writes()
        with self.assertRaises(tracker.TrackerError):
            self.built().close(number, "duplicate")
        self.assertEqual(self.writes(), [])


class Process(Cards):
    def test_a_ready_card_is_takeable_at_once_with_no_field_set_by_hand(self):
        blocker = self.add("P-1", "ready")
        client = self.built()
        number = client.create("P-2 — Made by a role", BODY, labels=["модуль/agent"], blocked_by=[blocker])
        issue = self.issue(number)
        self.assertEqual((issue["title"], sorted(x["name"] for x in issue["labels"])),
                         ("P-2 — Made by a role", ["status/ready", "модуль/agent"]))
        self.assertEqual(self.server.deps[number], [blocker])
        self.assertEqual([c["body"] for c in self.server.comments[number]],
                         ["Слово владельца: created by a role through a card edit"])
        card = ForgejoPort(client.workflow()).card(number)
        self.assertEqual((card.takeable, card.why), (True, None))
        self.assertEqual([(b.number, b.settled) for b in card.blockers], [(blocker, False)])

    def test_a_card_with_no_status_is_ready_and_a_named_status_is_used(self):
        made = self.built().create("P-3 — Plain", BODY, labels=["модуль/agent"])
        draft = self.built().create("P-4 — Draft", BODY, labels=["agent"], status="idea")
        named = self.built().create("P-5 — Named", BODY, labels=["agent"], status="ready")
        self.assertEqual([self.status_of(n) for n in (made, draft, named)],
                         [["status/ready"], ["status/idea"], ["status/ready"]])

    def test_a_mixed_set_of_a_module_and_ordinary_labels_is_kept_whole(self):
        triaged, bug = self.server.add_label("triaged"), self.server.add_label("bug")
        number = self.built().create("P-15 — Mixed", BODY, labels=["agent", "triaged", "bug"])
        self.assertEqual(sorted(x["name"] for x in self.issue(number)["labels"]),
                         sorted(["status/ready", "модуль/agent", "triaged", "bug"]))
        self.assertEqual(sorted(self.sent("POST", "/issues")[0]["labels"]),
                         sorted(x["id"] for x in self.server.labels.values() if x["name"] in
                                ("status/ready", "модуль/agent", "triaged", "bug")))

    def test_an_ordinary_label_the_repository_lacks_or_a_status_label_writes_nothing(self):
        self.server.add_label("triaged")
        self.writes()
        for labels in (["agent", "nope"], ["agent", "status/done"]):
            with self.subTest(labels=labels):
                with self.assertRaises(tracker.TrackerError):
                    self.built().create("P-16 — Refused", BODY, labels=labels)
        self.assertEqual(self.writes(), [])

    def test_the_whole_contract_in_one_call_goes_through_the_planning_pass(self):
        from singlepane.core import planning
        settled, open_blocker = self.add("P-17", "done", state="closed"), self.add("P-18", "in-progress")
        self.server.add_label("triaged")
        client = self.built()
        free = client.create("P-19 — Free", BODY, labels=["agent", "triaged"], assignee="dev", status="ready", blocked_by=[settled])
        held = client.create("P-20 — Held", BODY, labels=["agent", "triaged"], assignee="dev", status="ready", blocked_by=[open_blocker])
        port = ForgejoPort(client.workflow())
        plan = planning.plan(port, [{"kind": "card", "number": n} for n in (free, held)])
        self.assertEqual(plan.ready, [free])
        self.assertEqual((plan.waiting[held].kind, plan.waiting[held].cards), ("external-blocker", (open_blocker,)))

    def test_a_title_without_an_id_and_a_label_that_is_no_module_write_nothing(self):
        self.writes()
        for title, labels in (("No id here", ["agent"]), ("P-6 — Name", ["bug"]), ("P-6 — Name", [])):
            with self.subTest(title=title, labels=labels):
                with self.assertRaises(tracker.TrackerError):
                    self.built().create(title, BODY, labels=labels)
        self.assertEqual(self.writes(), [])

    def test_create_assigns_the_login_after_the_workflow_made_the_card(self):
        number = self.built().create("P-7 — Assigned", BODY, labels=["agent"], assignee="dev")
        self.assertEqual([a["login"] for a in self.issue(number)["assignees"]], ["dev"])

    def test_edit_goes_through_the_guards_of_the_workflow(self):
        number = self.add("P-8", "ready")
        client = self.built()
        client.edit(number, BODY + "Ещё строка.\n", title="P-8 — Renamed")
        self.assertEqual((self.issue(number)["title"], self.issue(number)["body"].endswith("Ещё строка.\n")),
                         ("P-8 — Renamed", True))
        self.writes()
        for call in (lambda: client.edit(number, title="P-9 — Other id"), lambda: client.edit(number, title="no id"),
                     lambda: client.edit(number, "x\n## Открытые вопросы\n- q\n")):
            with self.assertRaises(tracker.TrackerError):
                call()
        self.assertEqual(self.writes(), [])

    def test_a_title_the_workflow_would_refuse_writes_not_even_the_body(self):
        number = self.add("P-21", "ready")
        before = self.issue(number)["body"]
        self.writes()
        with self.assertRaises(tracker.TrackerError):
            self.built().edit(number, BODY + "Ещё.\n", title="P-21 —  ")
        self.assertEqual((self.writes(), self.issue(number)["body"]), ([], before))

    def test_a_rename_that_fails_after_the_body_was_written_says_so(self):
        from unittest import mock
        from singlepane.adapters.forgejo import forgejo_workflow
        number = self.add("P-22", "ready")
        refusal = tracker.TrackerError("server said no")
        with mock.patch.object(forgejo_workflow.Workflow, "rename", side_effect=refusal):
            with self.assertRaisesRegex(tracker.TrackerError, f"body of #{number} was written but the title was not"):
                self.built().edit(number, BODY + "Ещё.\n", title="P-22 — New")
        self.assertTrue(self.issue(number)["body"].endswith("Ещё.\n"))

    def test_close_completed_moves_the_card_to_the_done_status(self):
        number = self.add("P-10", "in-progress")
        self.built().close(number)
        self.assertEqual((self.status_of(number), self.issue(number)["state"]), (["status/done"], "closed"))

    def test_close_not_planned_moves_the_card_to_the_other_closing_status(self):
        number = self.add("P-11", "ready")
        self.built().close(number, "not_planned")
        self.assertEqual((self.status_of(number), self.issue(number)["state"]), (["status/cancelled"], "closed"))

    def test_close_not_planned_with_no_single_other_closing_status_writes_nothing(self):
        raw = json.loads(json.dumps(FLOW_RAW))
        del raw["definitions"]["cancelled"]
        number = self.add("P-12", "ready")
        self.writes()
        with self.assertRaisesRegex(tracker.TrackerError, "not_planned"):
            self.built(raw).close(number, "not_planned")
        self.assertEqual(self.writes(), [])

    def test_block_and_assign_go_through_the_relations_of_the_workflow(self):
        first, second = self.add("P-13", "ready"), self.add("P-14", "idea")
        client = self.built()
        client.block(first, second)
        self.assertEqual(self.server.deps[second], [first])
        client.assign(second, "dev")
        self.assertEqual([a["login"] for a in self.issue(second)["assignees"]], ["dev"])
        with self.assertRaises(tracker.TrackerError):
            client.block(second, first)           # the cycle is the workflow's refusal

    def test_the_ordinary_calls_are_the_same_whatever_the_process(self):
        self.assertIsInstance(self.built(), forgejo_client.WorkflowForgejo)
        self.assertNotIsInstance(self.built({}), forgejo_client.WorkflowForgejo)


if __name__ == "__main__":
    unittest.main()
