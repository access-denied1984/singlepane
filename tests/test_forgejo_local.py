"""The Forgejo adapter of the handoff port (`forgejo_local.py`): what the local delivery needs of the acme card
process, read and written only through the workflow's guards. Another tracker implements the same port on its own;
nothing here is shared with the planning adapter except the workflow it is handed."""
import unittest

from agent_harness import handoff
from agent_harness.forgejo_local import ForgejoHandoff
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


if __name__ == "__main__":
    unittest.main()
