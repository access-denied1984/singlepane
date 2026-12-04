"""The Forgejo adapter of the handoff port (`forgejo_local.py`): what the local delivery needs of the acme card
process, read and written only through the workflow's guards. Another tracker implements the same port on its own;
nothing here is shared with the planning adapter except the workflow it is handed."""
import unittest

from singlepane.core import handoff
from singlepane.adapters.forgejo.forgejo_local import ForgejoBatch, ForgejoHandoff
from test_forgejo_workflow import FlowCase

EXECUTOR = "harness:acme-1"


class Port(FlowCase):
    def port(self):
        return ForgejoHandoff(self.flow())

    def fresh_card(self, status="ready", **kw):
        return self.add("C-1", status, **kw)

    def test_look_names_the_card_as_the_trailer_does_and_says_what_holds_it(self):
        number = self.fresh_card()
        look = self.port().look(number)
        self.assertEqual((look.reference, look.title, look.open, look.live, look.holder, look.takeable, look.settled),
                         (f"C-1 #{number}", "c-1", True, False, None, True, False))

    def test_a_live_step_is_a_filled_qa_block(self):
        for extra, expected in (("", False), ("\n## QA\nОткрыть страницу входа.\n", True), ("\n## QA\n", False)):
            with self.subTest(extra=extra):
                number = self.add(f"L-{len(extra)}", "ready", extra=extra)
                self.assertEqual(self.port().look(number).live, expected)

    def test_a_claim_takes_the_card_and_the_look_shows_the_holder(self):
        number = self.fresh_card()
        self.port().claim(number, EXECUTOR)
        look = self.port().look(number)
        self.assertEqual((look.holder, look.takeable), (EXECUTOR, False))
        self.assertEqual(self.status_of(number), ["status/in-progress"])

    def test_a_claim_lost_to_another_holder_is_the_neutral_error(self):
        number = self.fresh_card()
        self.server.comments[number] = [{"id": 1, "body": "Занята: hermes:task", "html_url": "x", "assets": []}]
        with self.assertRaises(handoff.Claimed) as lost:
            self.port().claim(number, EXECUTOR)
        self.assertEqual(lost.exception.holder, "hermes:task")

    def test_a_card_the_process_refuses_is_the_neutral_refusal(self):
        number = self.add("C-2", "idea")
        with self.assertRaises(handoff.Refused):
            self.port().claim(number, EXECUTOR)

    def test_finish_releases_the_executor_and_closes_the_card_as_merged(self):
        number = self.fresh_card()
        self.port().claim(number, EXECUTOR)
        self.port().finish(number, EXECUTOR)
        look = self.port().look(number)
        self.assertEqual((look.open, look.settled, look.holder), (False, True, None))
        self.assertEqual(self.status_of(number), ["status/done"])
        self.assertIn("Исполнитель: —", self.issue(number)["body"])

    def test_a_finished_card_is_finished_again_without_a_write(self):
        number = self.fresh_card()
        self.port().claim(number, EXECUTOR)
        self.port().finish(number, EXECUTOR)
        self.writes()
        self.port().finish(number, EXECUTOR)
        self.assertEqual(self.writes(), [])

    def test_a_finish_that_stops_midway_is_pending_and_the_repeat_adds_one_marker_only(self):
        number = self.fresh_card()
        self.port().claim(number, EXECUTOR)
        self.server.refusals[("PUT", f"/issues/{number}/labels")] = (500, "boom")
        with self.assertRaises(handoff.SettlePending):
            self.port().finish(number, EXECUTOR)
        self.assertFalse(self.port().look(number).settled)
        self.port().finish(number, EXECUTOR)
        self.assertEqual([c["body"] for c in self.server.comments[number]].count(f"Освобождена: {EXECUTOR}"), 1)
        self.assertTrue(self.port().look(number).settled)

    def test_another_executor_cannot_finish_the_card(self):
        number = self.fresh_card()
        self.port().claim(number, EXECUTOR)
        with self.assertRaises(handoff.Refused):
            self.port().finish(number, "hermes:task")
        self.assertEqual(self.status_of(number), ["status/in-progress"])

    def test_release_gives_the_card_back_to_the_pool(self):
        number = self.fresh_card()
        self.port().claim(number, EXECUTOR)
        self.port().release(number, EXECUTOR)
        look = self.port().look(number)
        self.assertEqual((look.holder, look.takeable), (None, True))

    def test_a_dead_tracker_is_a_handoff_error_not_a_guess(self):
        number = self.fresh_card()
        self.server.refusals[("PUT", f"/issues/{number}/labels")] = (500, "boom")
        with self.assertRaises(handoff.HandoffError):
            self.port().claim(number, EXECUTOR)


class BatchPort(FlowCase):
    """The batch port (handoff.py) over the same workflow: the batch is the open epic of the card, read fresh, a status
    is written through the guards."""

    def port(self):
        return ForgejoBatch(self.flow())

    def batch(self, *statuses, qa="\n## QA\nПройти сценарий.\n"):
        epic = self.add("B-0", "idea")
        ids = [self.add(f"B-{i}", status, parent=epic, extra=qa) for i, status in enumerate(statuses, 1)]
        return epic, ids

    def test_the_batch_is_read_with_its_branch_the_order_and_the_qa_blocks(self):
        epic, ids = self.batch("in-progress", "in-progress", "ready")
        view = self.port().batch(ids[1])
        self.assertEqual((view.epic, view.branch, view.live), (epic, "batch/b-0", False))
        self.assertEqual([(m.task_id, m.number, m.open, m.live) for m in view.members],
                         [("B-1", ids[0], True, True), ("B-2", ids[1], True, True), ("B-3", ids[2], True, True)])
        self.assertEqual(view.members[0].reference, f"B-1 #{ids[0]}")

    def test_the_qa_block_of_the_epic_is_the_batch_s_own(self):
        epic = self.add("E-0", "idea", extra="\n## QA\nСценарий партии.\n")
        card = self.add("E-1", "ready", parent=epic)
        self.assertTrue(self.port().batch(card).live)

    def test_the_number_order_against_a_blocker_is_what_the_guards_cannot_run(self):
        """Real guards: 2 is blocked by 3, so the batch order is [3, 2]; 2 is not taken while 3 is open and not in the
        batch, and by number 3 would wait for 2 as the last card. The number order is refused for this view; the epic
        order is the one the guards allow."""
        from singlepane.core import group_delivery
        _, ids = self.batch("ready", "ready")
        self.server.deps[ids[0]] = [ids[1]]
        view = self.port().batch(ids[0])
        self.assertEqual([m.number for m in view.members], [ids[1], ids[0]])
        with self.assertRaises(handoff.HandoffError):
            self.port().claim(ids[0], EXECUTOR)
        group_delivery.require_order(view, "epic")
        with self.assertRaisesRegex(group_delivery.Refused, "number order puts a card before its blocker"):
            group_delivery.require_order(view, "number")

    def test_a_member_holds_the_executor_that_took_it(self):
        _, ids = self.batch("ready", "ready")
        self.port().claim(ids[0], EXECUTOR)
        self.assertEqual([m.holder for m in self.port().batch(ids[1]).members], [EXECUTOR, None])

    def test_a_card_in_no_batch_has_none(self):
        self.batch("ready", "ready")
        stranger = self.add("X-1", "ready")
        self.assertIsNone(self.port().batch(stranger))

    def test_a_subtask_without_a_card_id_is_a_refusal(self):
        epic = self.add("B-0", "idea")
        self.server.add_issue("no id here", body=f"Родитель: #{epic}\n", labels=["status/ready"])
        self.server.deps.setdefault(epic, []).append(max(self.server.issues))
        card = self.add("B-1", "ready", parent=epic)
        with self.assertRaises(handoff.Refused):
            self.port().batch(card)

    def test_settle_releases_a_held_card_into_the_status_and_sets_the_status_of_a_free_one(self):
        _, ids = self.batch("ready", "in-progress", "in-progress")
        self.port().claim(ids[0], EXECUTOR)
        self.port().settle(ids[0], "merged", EXECUTOR)
        self.assertEqual((self.status_of(ids[0]), self.port().look(ids[0]).holder), (["status/done"], None))
        self.port().settle(ids[1], "merged", EXECUTOR)
        self.assertEqual(self.status_of(ids[1]), ["status/done"])
        self.assertFalse(self.port().batch(ids[0]).members[1].open)

    def test_settle_again_writes_nothing(self):
        _, ids = self.batch("done", "in-progress")
        self.port().settle(ids[0], "merged", EXECUTOR)
        self.assertEqual(self.writes(), [])

    def test_a_status_the_table_does_not_have_is_the_neutral_error(self):
        _, ids = self.batch("in-progress", "in-progress")
        with self.assertRaises(handoff.HandoffError):
            self.port().settle(ids[0], "nonsense", EXECUTOR)

    def test_the_owner_s_word_is_not_a_comment_of_the_card_any_more(self):
        """The owner's Yes is `approvals.gate` (controls.json): the port has no ask, no word and no owner logins."""
        from singlepane.adapters.forgejo.forgejo_local import ForgejoBatch
        for name in ("ask_word", "owner_word", "asked"):
            self.assertFalse(hasattr(ForgejoBatch, name), name)
        with self.assertRaises(TypeError):
            ForgejoBatch(self.flow(), owners=("owner",))

    def test_the_scenario_is_the_qa_blocks_of_the_epic_and_of_the_members_in_order(self):
        epic = self.add("E-0", "idea", extra="\n## QA\nСценарий партии.\n")
        first = self.add("E-1", "ready", parent=epic, extra="\n## QA\nШаг первой.\n")
        self.add("E-2", "ready", parent=epic)
        last = self.add("E-3", "ready", parent=epic, extra="\n## QA\nШаг последней.\n")
        text = self.port().scenario(last)
        self.assertEqual(text, "### E-0\nСценарий партии.\n\n### E-1\nШаг первой.\n\n### E-3\nШаг последней.")
        single = self.add("S-1", "ready", extra="\n## QA\nОдна карточка.\n")
        self.assertEqual(self.port().scenario(single), "### S-1\nОдна карточка.")
        self.assertIsNotNone(first)

    def test_a_member_of_a_batch_has_no_live_step_of_its_own_in_the_look_but_a_single_card_keeps_it(self):
        _, ids = self.batch("ready", "ready", "ready")
        self.assertFalse(self.port().look(ids[0]).live)
        single = self.add("S-1", "ready", extra="\n## QA\nПройти сценарий.\n")
        self.assertTrue(self.port().look(single).live)

    def test_a_checkpoint_is_a_separate_scenario_and_an_accepted_proof_releases_the_edge(self):
        from singlepane.core import delivery, planning
        from singlepane.adapters.forgejo.forgejo_plan import ForgejoPort
        epic = self.add("E-0", "idea")
        proof = self.add("E-1", "in-progress", parent=epic,
                         extra="\n## QA\nПроверить до удаления.\n\n## QA checkpoint\npre-retirement\n")
        final = self.add("E-2", "ready", parent=epic)
        self.server.deps[final] = [proof]
        flow = self.flow(probe=lambda flow, task, tasks=None: task.number == proof)
        accepted = lambda number, branch, scenario: (number, branch, scenario) == (
            proof, flow.batch_branch(flow.task(epic)), "Проверить до удаления.")
        port = ForgejoPort(flow, checkpoint_passed=accepted)
        self.assertEqual(self.port().checkpoint(final), "")
        self.assertEqual(self.port().checkpoint(proof), "Проверить до удаления.")
        self.assertEqual(planning.plan(port, [{"kind": "card", "number": final}], delivery.Local()).ready, [final])
        self.assertEqual(ForgejoBatch(flow, checkpoint_passed=accepted).checkpoint_blockers(final), ())

    def plan(self, numbers, delivery_, in_batch=()):
        from singlepane.core import planning
        from singlepane.adapters.forgejo.forgejo_plan import ForgejoPort
        flow = self.flow(probe=lambda flow, task, tasks=None: task.number in in_batch)
        return planning.plan(ForgejoPort(flow), [{"kind": "card", "number": n} for n in numbers], delivery_)

    def test_the_planner_takes_a_live_card_like_any_other_card_since_the_check_is_a_step_of_the_harness(self):
        from singlepane.core import delivery
        _, ids = self.batch("ready", "ready", "ready")
        single = self.add("S-2", "ready", extra="\n## QA\nПройти сценарий.\n")
        plan = self.plan([ids[0], ids[1], single], delivery.Local())
        self.assertEqual(plan.ready, [ids[0], ids[1], single])
        self.assertNotIn(single, plan.waiting)

    def test_no_delivery_keeps_the_notion_of_a_card_the_harness_may_not_take_for_its_live_step(self):
        from singlepane.core import delivery, planning
        self.assertFalse(hasattr(delivery.Local, "refuses_live"))
        self.assertFalse(hasattr(planning.Free, "refuses_live"))
        self.assertFalse(hasattr(planning.Card, "live"))

    def test_the_last_card_waits_as_batch_waiting_until_every_other_member_is_in_the_batch_or_closed(self):
        from singlepane.core import delivery
        _, ids = self.batch("in-progress", "ready", "ready")
        plan = self.plan([ids[2]], delivery.Local(), in_batch=[ids[0]])
        self.assertEqual((plan.ready, plan.waiting[ids[2]].kind), ([], "batch-waiting"))

    def test_checkpoint_dependency_is_not_settled_by_batch_integration_or_closing(self):
        from singlepane.core import delivery, kanban_run, local_delivery
        for index, status in enumerate(("in-progress", "done"), start=1):
            with self.subTest(status=status):
                epic = self.add(f"E-{index}", "idea")
                proof = self.add(f"P-{index}", status, parent=epic,
                                 extra="\n## QA\nПроверить замену.\n\n## QA checkpoint\npre-retirement\n")
                retirement = self.add(f"R-{index}", "ready", parent=epic)
                self.server.deps[retirement] = [proof]
                plan = self.plan([retirement], delivery.Local(), in_batch=[proof])
                self.assertNotIn(retirement, plan.ready)
                self.assertEqual(plan.waiting[retirement].kind, "qa-checkpoint")
                port = self.port()
                self.assertEqual(port.checkpoint_blockers(retirement), (proof,))
                with self.assertRaisesRegex(kanban_run.KanbanError, f"no verified QA checkpoint for #{proof}"):
                    local_delivery.take(None, retirement, f"acme-{retirement}", port)
                self.assertEqual(self.status_of(retirement), ["status/ready"])

    def test_checkpoint_scenario_is_not_repeated_in_final_qa(self):
        epic = self.add("E-0", "idea")
        self.add("E-1", "ready", parent=epic,
                 extra="\n## QA\nПроверить до удаления.\n\n## QA checkpoint\npre-retirement\n")
        final = self.add("E-2", "ready", parent=epic, extra="\n## QA\nПроверить после удаления.\n")
        self.assertEqual(self.port().scenario(final), "### E-2\nПроверить после удаления.")
        view = self.port().batch(final)
        assert view is not None
        self.assertEqual([member.live for member in view.members], [False, True])

    def test_the_group_head_checkpoint_stays_in_final_qa(self):
        epic = self.add("E-0", "idea")
        self.add("E-1", "ready", parent=epic,
                 extra="\n## QA\nПроверить до удаления.\n\n## QA checkpoint\npre-retirement\n")
        head = self.add("E-2", "ready", parent=epic,
                        extra="\n## QA\nПроверить голову.\n\n## QA checkpoint\npre-retirement\n")
        self.assertEqual(self.port().scenario(head), "### E-2\nПроверить голову.")
        view = self.port().batch(head)
        assert view is not None
        self.assertEqual([member.live for member in view.members], [False, True])

    def test_the_last_card_is_ready_once_every_other_member_is_in_the_batch(self):
        from singlepane.core import delivery
        _, ids = self.batch("in-progress", "in-progress", "ready")
        self.assertEqual(self.plan([ids[2]], delivery.Local(), in_batch=[ids[0], ids[1]]).ready, [ids[2]])


if __name__ == "__main__":
    unittest.main()
