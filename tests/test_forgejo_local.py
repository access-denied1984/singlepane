"""The Forgejo adapter of the handoff port (`forgejo_local.py`): what the local delivery needs of the acme card
process, read and written only through the workflow's guards. Another tracker implements the same port on its own;
nothing here is shared with the planning adapter except the workflow it is handed."""
import unittest

from agent_harness import handoff
from agent_harness.forgejo_local import ForgejoBatch, ForgejoHandoff
from test_forgejo_workflow import FlowCase

EXECUTOR = "harness:acme-1"


class Port(FlowCase):
    def port(self):
        return ForgejoHandoff(self.flow())

    def fresh_card(self, status="ready", live="Живая проверка: —", **kw):
        return self.add("C-1", status, body=self.body(live=live), **kw)

    def test_look_names_the_card_as_the_trailer_does_and_says_what_holds_it(self):
        number = self.fresh_card()
        look = self.port().look(number)
        self.assertEqual((look.reference, look.title, look.open, look.live, look.holder, look.takeable, look.settled),
                         (f"C-1 #{number}", "c-1", True, False, None, True, False))

    def test_a_live_step_is_read_from_the_header_and_a_missing_line_counts_as_live(self):
        for live, expected in (("Живая проверка: —", False), ("Живая проверка: на стенде", True),
                               ("", True), ("Живая проверка:", True)):
            with self.subTest(live=live):
                number = self.add(f"L-{len(live)}", "ready", body=f"{live}\n\n## Цель\nСделать.\n")
                self.assertEqual(self.port().look(number).live, expected)

    def test_the_planning_adapter_reads_the_same_live_step_from_the_same_header(self):
        from agent_harness.forgejo_plan import ForgejoPort
        plain = self.add("P-1", "ready", body=self.body(live="Живая проверка: —"))
        live = self.add("P-2", "ready", body=self.body(live="Живая проверка: на стенде"))
        port = ForgejoPort(self.flow())
        self.assertEqual((port.card(plain).live, port.card(live).live), (False, True))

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
        self.assertEqual(self.status_of(number), ["status/merged"])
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
    """The batch port (handoff.py) over the same workflow: the batch is read fresh, a status is written through the
    guards and the batch line goes with one body write."""

    def port(self, owners=("owner",)):
        return ForgejoBatch(self.flow(), owners=owners)

    def batch(self, *statuses, live="Живая проверка: проверяется сценарием в B-3"):
        ids = [self.add(f"B-{i}", status, body=self.body(live=live)) for i, status in enumerate(statuses, 1)]
        order = ", ".join(f"B-{i}" for i in range(1, len(ids) + 1))
        holder = self.add("B-0", "epic", body=f"Партия: batch/x\nОчередь: {order}\n\n## Цель\nx\n")
        return holder, ids

    def test_the_batch_is_read_with_its_branch_the_order_the_statuses_and_the_live_steps(self):
        holder, ids = self.batch("in-batch", "in-batch", "ready")
        view = self.port().batch(ids[1])
        self.assertEqual((view.holder, view.branch), (holder, "batch/x"))
        self.assertEqual([(m.task_id, m.number, m.status, m.open, m.live) for m in view.members],
                         [("B-1", ids[0], "in-batch", True, True), ("B-2", ids[1], "in-batch", True, True),
                          ("B-3", ids[2], "ready", True, True)])
        self.assertEqual(view.members[0].reference, f"B-1 #{ids[0]}")

    def test_a_card_in_no_batch_has_none(self):
        self.batch("ready", "ready")
        stranger = self.add("X-1", "ready")
        self.assertIsNone(self.port().batch(stranger))

    def test_a_card_that_the_queue_names_without_a_card_is_a_refusal(self):
        self.add("B-1", "ready")
        self.add("B-0", "epic", body="Партия: batch/x\nОчередь: B-1, B-9\n\n## Цель\nx\n")
        with self.assertRaises(handoff.Refused):
            self.port().batch(self.flow().by_id("B-1").number)

    def test_settle_releases_a_held_card_into_the_status_and_sets_the_status_of_a_free_one(self):
        _, ids = self.batch("ready", "in-batch", "in-batch")
        self.port().claim(ids[0], EXECUTOR)
        self.port().settle(ids[0], "in-batch", EXECUTOR)
        self.assertEqual((self.status_of(ids[0]), self.port().look(ids[0]).holder), (["status/in-batch"], None))
        self.port().settle(ids[1], "merged", EXECUTOR)
        self.assertEqual(self.status_of(ids[1]), ["status/merged"])
        self.assertFalse(self.port().batch(ids[0]).members[1].open)

    def test_settle_again_writes_nothing(self):
        _, ids = self.batch("in-batch", "in-batch")
        self.port().settle(ids[1], "in-batch", EXECUTOR)
        self.assertEqual(self.writes(), [])

    def test_a_status_the_table_does_not_have_is_the_neutral_error(self):
        _, ids = self.batch("in-batch", "in-batch")
        with self.assertRaises(handoff.HandoffError):
            self.port().settle(ids[0], "nonsense", EXECUTOR)

    def test_dropping_the_batch_line_takes_the_card_out_of_every_batch_and_repeats_without_a_write(self):
        holder, ids = self.batch("in-batch", "in-batch")
        self.port().drop_batch(holder)
        self.assertIn("Партия: —", self.issue(holder)["body"])
        self.assertIn("Очередь: B-1, B-2", self.issue(holder)["body"])
        self.assertIsNone(self.port().batch(ids[0]))
        self.writes()
        self.port().drop_batch(holder)
        self.assertEqual(self.writes(), [])

    def say(self, number, text, login="owner"):
        """A comment of somebody else (by default the owner), numbered as the server numbers them."""
        self.server.comments[number].append({"id": self.server.next_id, "body": text, "html_url": "x", "assets": [],
                                             "user": {"login": login}})
        self.server.next_id += 1

    def comments(self, number):
        return [c["body"] for c in self.server.comments.get(number, [])]

    def test_the_owner_is_asked_once_per_head_and_a_word_before_the_ask_does_not_count(self):
        _, ids = self.batch("in-batch", "in-batch", "in-batch")
        head, check = "a" * 40, ids[2]
        self.port().ask_word(check, "b" * 40)                        # an old ask
        self.say(check, "Слово владельца: влей")
        self.assertIsNone(self.port().owner_word(check, head))        # no ask for this head yet
        self.port().ask_word(check, head)
        self.port().ask_word(check, head)
        self.assertEqual(len([c for c in self.comments(check) if head[:12] in c]), 1)
        self.assertIsNone(self.port().owner_word(check, head))        # the word above came before the ask
        self.say(check, "Слово владельца: влей")
        self.assertEqual(self.port().owner_word(check, head), "Слово владельца: влей")

    def test_a_word_for_another_head_or_a_plain_comment_is_no_word(self):
        _, ids = self.batch("in-batch", "in-batch", "in-batch")
        check, head = ids[2], "c" * 40
        self.port().ask_word(check, head)
        self.say(check, "ok, влейте")
        self.assertIsNone(self.port().owner_word(check, head))
        self.port().ask_word(check, "d" * 40)                          # a newer head: asked again, the word is for it
        self.say(check, "Слово владельца: влей")
        self.assertIsNone(self.port().owner_word(check, head))
        self.assertEqual(self.port().owner_word(check, "d" * 40), "Слово владельца: влей")

    def test_a_word_counts_only_from_a_configured_owner_login(self):
        _, ids = self.batch("in-batch", "in-batch", "in-batch")
        check, head = ids[2], "e" * 40
        self.port().ask_word(check, head)
        self.say(check, "Слово владельца: влей", login="somebody-else")
        self.assertIsNone(self.port().owner_word(check, head))
        self.say(check, "Слово владельца: влей", login="Owner")           # logins compare without case
        self.assertEqual(self.port().owner_word(check, head), "Слово владельца: влей")

    def test_with_no_owner_login_configured_no_word_counts(self):
        _, ids = self.batch("in-batch", "in-batch", "in-batch")
        check, head = ids[2], "f" * 40
        self.port(owners=()).ask_word(check, head)
        self.say(check, "Слово владельца: влей")
        self.assertIsNone(self.port(owners=()).owner_word(check, head))
        self.assertIsNone(ForgejoBatch(self.flow()).owner_word(check, head))

    def test_a_member_of_a_batch_has_no_live_step_of_its_own_in_the_look_but_a_single_card_keeps_it(self):
        _, ids = self.batch("ready", "ready", "ready")
        self.assertFalse(self.port().look(ids[0]).live)
        single = self.add("S-1", "ready", body=self.body(live="Живая проверка: на стенде"))
        self.assertTrue(self.port().look(single).live)

    def plan(self, numbers, delivery_):
        from agent_harness import planning
        from agent_harness.forgejo_plan import ForgejoPort
        return planning.plan(ForgejoPort(self.flow()), [{"kind": "card", "number": n} for n in numbers], delivery_)

    def test_the_planner_takes_the_members_of_a_batch_under_a_local_delivery_and_still_holds_a_live_single_card(self):
        from agent_harness import delivery
        _, ids = self.batch("ready", "ready", "ready")
        single = self.add("S-2", "ready", body=self.body(live="Живая проверка: на стенде"))
        plan = self.plan([ids[0], ids[1], single], delivery.Local())
        self.assertEqual(plan.ready, [ids[0], ids[1]])
        self.assertEqual(plan.waiting[single].kind, "live")

    def test_a_delivery_that_does_not_run_batches_keeps_a_member_with_a_live_step_on_the_manual_boundary(self):
        from agent_harness import planning
        class NoBatches(planning.Free):
            refuses_live = True
        _, ids = self.batch("ready", "ready", "ready")
        self.assertEqual(self.plan([ids[0]], NoBatches()).waiting[ids[0]].kind, "live")

    def test_the_check_task_waits_as_batch_waiting_until_every_other_member_is_in_batch_or_closed(self):
        from agent_harness import delivery
        _, ids = self.batch("in-batch", "ready", "ready")
        plan = self.plan([ids[2]], delivery.Local())
        self.assertEqual((plan.ready, plan.waiting[ids[2]].kind), ([], "batch-waiting"))

    def test_the_check_task_is_ready_once_every_other_member_is_in_batch(self):
        from agent_harness import delivery
        _, ids = self.batch("in-batch", "in-batch", "ready")
        self.assertEqual(self.plan([ids[2]], delivery.Local()).ready, [ids[2]])


if __name__ == "__main__":
    unittest.main()
