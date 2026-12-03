"""A split written to the supported Forgejo card process (`WorkflowForgejo.split_card`) over the recorded-behaviour
server of the workflow tests: the narrowed card, the new cards in the narrowed card's epic, blocked by it and by the
cards they name, found by the real planning port; a lost answer or a pass that died halfway makes nothing twice; the
guard of a public tracker sees the texts."""
import tempfile
import unittest
from pathlib import Path

from singlepane.adapters.forgejo import client as forgejo_client
from singlepane.adapters.forgejo.forgejo_plan import ForgejoPort
from singlepane.core import controls, deny_terms, planning, public_guard
from singlepane.ports.tracker import SplitRefused
from test_forgejo_issues import TOKEN
from test_forgejo_workflow import FLOW_RAW, FlowCase

KEY = "harness:nt-7:split1"
NARROWED = "Примечание: —\n\n## Цель\nТолько кэш.\n"
CARDS = [{"title": "Выдать кэш", "body": "Примечание: —\n\n## Цель\nAPI.\n", "blocked_by": []},
         {"title": "Описать кэш", "body": "Примечание: —\n\n## Цель\nДокументы.\n", "blocked_by": [1]}]
OPEN_QUESTIONS = FLOW_RAW["form"]["open_questions"]


class Fixture(FlowCase):
    def setUp(self):
        super().setUp()
        template = self.dir / FLOW_RAW["form"]["template"]
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text(self.template.read_text(encoding="utf-8"), encoding="utf-8")
        self.epic = self.add("N-1", "in-progress")
        self.narrowed = self.card_of("N-2", "ready", parent=self.epic)
        self.client = forgejo_client.WorkflowForgejo(self.api, TOKEN, None, FLOW_RAW, str(self.dir))
        self.addCleanup(self.client.disconnect)

    def card_of(self, task_id, status, parent=None):
        number = self.add(task_id, status, parent=parent)
        self.server.issues[number]["labels"].append(self.server.labels["модуль/agent"])
        return number


class SplitCard(Fixture):
    def split(self, cards=CARDS, title=None, body=NARROWED, key=KEY, card=None):
        return self.client.split_card(card or self.narrowed, title, body, cards, key)

    def members(self):
        port = ForgejoPort(self.client.workflow())
        return {member.number: member for member in port.epic(self.epic)}

    def test_the_narrowed_card_is_written_and_new_cards_are_made_in_its_epic_blocked_by_it(self):
        made = self.split()
        self.assertEqual(len(made), 2)
        self.assertIn("Только кэш.", self.issue(self.narrowed)["body"])
        first, second = (self.issue(number) for number in made)
        self.assertEqual((first["title"], second["title"]), ("N-3 — Выдать кэш", "N-4 — Описать кэш"))
        self.assertEqual(self.status_of(made[0]), ["status/ready"])
        self.assertTrue(first["body"].startswith(f"Родитель: #{self.epic}\n"))
        self.assertEqual(self.server.deps[made[0]], [self.narrowed])
        self.assertEqual(sorted(self.server.deps[made[1]]), sorted([self.narrowed, made[0]]))

    def test_the_planning_port_finds_the_new_cards_as_members_of_the_epic_with_their_blockers(self):
        made = self.split()
        members = self.members()
        self.assertTrue({self.narrowed, *made} <= set(members))
        self.assertEqual(tuple(members[made[0]].blockers), (self.narrowed,))
        self.assertEqual(sorted(members[made[1]].blockers), sorted([self.narrowed, made[0]]))

    def test_a_new_title_renames_the_narrowed_card_and_keeps_its_id(self):
        self.split(title="Кэш")
        self.assertEqual(self.issue(self.narrowed)["title"], "N-2 — Кэш")

    def test_a_repeated_call_makes_nothing_twice(self):
        made = self.split()
        count = len(self.server.issues)
        self.assertEqual(self.split(), made)
        self.assertEqual(len(self.server.issues), count)
        self.assertEqual(self.server.deps[made[0]], [self.narrowed])

    def test_a_create_whose_answer_was_lost_is_found_again_not_made_twice(self):
        handle, lost = self.server.handle, [True]

        def handle_losing_one_answer(method, rest, query, raw):
            status, payload = handle(method, rest, query, raw)
            if (method, rest) == ("POST", "/issues") and lost:
                lost.clear()
                return 500, {"message": "answer lost after the write"}      # the issue is made, the answer is not
            return status, payload
        self.server.handle = handle_losing_one_answer
        with self.assertRaises(Exception):
            self.split()
        titled = lambda: [n for n, issue in self.server.issues.items() if issue["title"] == "N-3 — Выдать кэш"]
        landed = titled()
        self.assertEqual(len(landed), 1)
        made = self.split()
        self.assertEqual(made[0], landed[0])
        self.assertEqual(titled(), landed)
        self.assertEqual(self.server.deps[made[0]], [self.narrowed])
        self.assertEqual(tuple(self.members()[made[0]].blockers), (self.narrowed,))

    def test_a_pass_that_died_before_the_edges_is_finished_by_the_next(self):
        first = self.split()
        self.server.deps.pop(first[0])
        self.server.deps[self.epic].remove(first[0])            # the edges of the first new card are lost
        self.assertEqual(self.split(), first)
        self.assertEqual(self.server.deps[first[0]], [self.narrowed])
        self.assertIn(first[0], self.server.deps[self.epic])

    def test_the_ids_of_new_cards_follow_the_highest_of_the_series(self):
        self.add("N-9", "idea")
        made = self.split()
        self.assertEqual([self.issue(n)["title"].partition(" — ")[0] for n in made], ["N-10", "N-11"])

    def test_the_tracker_refusing_a_card_is_a_split_refusal_and_no_card_is_made(self):
        bad = [{**CARDS[0], "body": f"Примечание: —\n\n{OPEN_QUESTIONS}\n- что?\n"}]
        before = len(self.server.issues)
        with self.assertRaises(SplitRefused):
            self.split(bad)
        self.assertEqual(len(self.server.issues), before)

    def test_a_card_whose_id_has_no_number_cannot_get_new_ids(self):
        self.server.issues[self.narrowed]["title"] = "Без номера"
        with self.assertRaises(SplitRefused):
            self.split()

    def test_a_card_without_an_epic_makes_new_cards_without_one(self):
        loose = self.card_of("N-5", "ready")
        made = self.split(CARDS[:1], key="harness:nt-8:split1", card=loose)
        self.assertFalse(self.issue(made[0])["body"].startswith("Родитель"))
        self.assertEqual(self.server.deps[made[0]], [loose])


class Queue(Fixture):
    """The queue after a split, read by the real planning port: the new cards are planned after the narrowed card
    whether the queue names the card or its epic, and go on after the narrowed card has left it."""

    def setUp(self):
        super().setUp()
        self.controls = self.dir / "controls.json"

    def queue_with(self, *entries):
        controls.update(self.controls, queue=list(entries))

    def card(self, number):
        return {"kind": "card", "project": "p", "number": number}

    def planned(self):
        entries = controls.project_queue(controls.load(self.controls)["queue"], "p")
        return planning.plan(ForgejoPort(self.client.workflow()), entries)

    def split_and_queue(self):
        made = self.client.split_card(self.narrowed, None, NARROWED, CARDS, KEY)
        controls.enqueue_after(self.controls, "p", self.narrowed, made)
        return made

    def test_a_card_queued_alone_gets_its_new_cards_planned_after_it(self):
        self.queue_with(self.card(self.narrowed))
        self.assertEqual(self.planned().order, [self.narrowed])
        made = self.split_and_queue()
        self.assertEqual(self.planned().order, [self.narrowed, *made])
        self.assertEqual(self.planned().ready, [self.narrowed])

    def test_the_new_cards_start_in_order_once_the_narrowed_card_is_closed_and_has_left_the_queue(self):
        self.queue_with(self.card(self.narrowed))
        made = self.split_and_queue()
        self.server.touch(self.server.issues[self.narrowed], state="closed")
        planned = self.planned()
        self.assertEqual((planned.finished, planned.ready), ([self.narrowed], [made[0]]))
        controls.update(self.controls, queue=[e for e in controls.load(self.controls)["queue"]
                                              if e["number"] not in planned.finished])
        self.assertEqual(self.planned().ready, [made[0]])
        self.server.touch(self.server.issues[made[0]], state="closed")
        self.assertEqual(self.planned().ready, [made[1]])

    def test_a_repeated_queueing_adds_no_second_entry(self):
        self.queue_with(self.card(self.narrowed))
        made = self.split_and_queue()
        before = controls.load(self.controls)["queue"]
        controls.enqueue_after(self.controls, "p", self.narrowed, self.client.split_card(
            self.narrowed, None, NARROWED, CARDS, KEY))
        self.assertEqual(controls.load(self.controls)["queue"], before)
        self.assertEqual(self.planned().order, [self.narrowed, *made])

    def test_a_card_of_a_queued_epic_is_planned_through_the_epic_and_the_queue_is_unchanged(self):
        epic = {"kind": "epic", "project": "p", "name": str(self.epic)}
        self.queue_with(epic)
        made = self.split_and_queue()
        self.assertEqual(controls.load(self.controls)["queue"], [epic])
        self.assertTrue({self.narrowed, *made} <= set(self.planned().order))

    def test_a_card_of_an_epic_queued_by_itself_gets_its_new_cards_planned_after_it(self):
        self.queue_with(self.card(self.narrowed))
        made = self.split_and_queue()
        self.assertEqual(self.planned().order, [self.narrowed, *made])
        self.assertEqual(self.issue(made[0])["body"].splitlines()[0], f"Родитель: #{self.epic}")


class Public(Fixture):
    """`tracker_public`: the text of a split is checked before the first request."""

    def test_split_card_is_a_guarded_write_that_only_a_vetting_client_may_run(self):
        self.assertIn("split_card", public_guard.WRITES)
        self.assertIn("split_card", public_guard.RENDERED)
        self.assertTrue(public_guard.vetting(self.client))

    def test_a_term_in_a_new_card_stops_the_split_before_any_write(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        terms = Path(folder.name) / "terms.txt"
        terms.write_text("acme-secret\n", encoding="utf-8")
        project = type("P", (), {"tracker_public": True})()
        env = {deny_terms.ENV: str(terms)}
        guarded = public_guard.Guarded(self.client, project)
        self.client.vet = lambda fields: public_guard.check(project, fields, env=env)
        self.writes()
        cards = [{**CARDS[0], "body": "Примечание: —\n\n## Цель\nacme-secret\n"}]
        with self.assertRaises(public_guard.Blocked):
            guarded.split_card(self.narrowed, None, NARROWED, cards, KEY)
        self.assertEqual(self.writes(), [])


if __name__ == "__main__":
    unittest.main()
