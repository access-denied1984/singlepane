"""What a command line over the Forgejo workflow needs from it: refusals that name their case and values, the whole
comment journal in one request, the queue and batch reads of the process, the neighbours of a card, the modules of a
card, and the failure behind a stopped multi-write change."""
import pickle
import unittest

from agent_harness.forgejo_issues import Refused
from agent_harness.forgejo_relations import ClaimLost
from agent_harness.forgejo_workflow import PartialTransition
from test_forgejo_workflow import GOAL, LIVE, FlowCase


def case(failure):
    return failure.exception.case, failure.exception.params


class Cases(FlowCase):
    def test_a_refusal_names_its_case_and_values(self):
        self.add("R-1", "ready")
        with self.assertRaises(Refused) as caught:
            self.flow().set_status("R-1", "nope")
        self.assertEqual(case(caught), ("unknown_status", {"status": "nope", "known": list(self.statuses.definitions)}))
        with self.assertRaises(Refused) as caught:
            self.flow().find("Z-9")
        self.assertEqual(case(caught), ("no_card", {"reference": "Z-9"}))

    def test_a_readiness_refusal_carries_what_is_missing(self):
        self.add("R-2", "idea", body="Живая проверка:\n\n## Цель\n")
        with self.assertRaises(Refused) as caught:
            self.flow().set_status("R-2", "ready")
        name, params = case(caught)
        self.assertEqual(name, "not_ready")
        self.assertEqual((params["name"], params["missing_header"], params["empty_sections"]),
                         ("R-2", ["Живая проверка:"], ["Цель"]))

    def test_a_repeated_section_is_a_case_of_its_own(self):
        self.add("R-3", "idea", body=self.body() + "\n## Цель\nдва\n")
        with self.assertRaises(Refused) as caught:
            self.flow().set_status("R-3", "ready")
        self.assertEqual(case(caught), ("not_confirmed", {"name": "R-3", "kind": "section", "key": "## Цель"}))

    def test_a_blocked_card_names_its_blockers_as_cards(self):
        blocker = self.add("R-4", "ready")
        self.add("R-5", "ready", deps=[blocker])
        with self.assertRaises(Refused) as caught:
            self.flow().claim("R-5", "me")
        name, params = case(caught)
        self.assertEqual((name, params["label"], [t.number for t in params["blockers"]]), ("blocked", "R-5", [blocker]))

    def test_a_lost_claim_names_the_card(self):
        number = self.add("R-6", "ready")
        self.server.comments[number] = [{"id": 1, "body": "Занята: other", "html_url": "x", "assets": []}]
        with self.assertRaises(ClaimLost) as caught:
            self.flow().claim("R-6", "me")
        self.assertEqual((caught.exception.case, caught.exception.params["holder"], caught.exception.params["task"].number),
                         ("claimed", "other", number))

    def test_a_relation_refusal_names_both_cards(self):
        first, second = self.add("R-7", "ready"), self.add("R-8", "ready")
        self.flow().block(first, second)
        with self.assertRaises(Refused) as caught:
            self.flow().block(second, first)
        name, params = case(caught)
        self.assertEqual((name, params["task"].number, params["blocker"].number), ("block_cycle", second, first))
        with self.assertRaises(Refused) as caught:
            self.flow().unblock(second, first)
        self.assertEqual(case(caught)[0], "unblock_absent")
        with self.assertRaises(Refused) as caught:
            self.flow().set_parent(first, first)
        self.assertEqual(case(caught)[0], "parent_not_epic")

    def test_the_case_and_values_survive_pickling(self):
        self.add("R-9", "ready")
        with self.assertRaises(Refused) as caught:
            self.flow().set_status("R-9", "nope")
        copy = pickle.loads(pickle.dumps(caught.exception))
        self.assertEqual((copy.case, copy.params), (caught.exception.case, caught.exception.params))

    def test_a_stopped_change_keeps_the_failure_behind_it(self):
        number = self.add("R-10", "ready")
        self.server.faults[("PUT", f"/issues/{number}/labels")] = "drop"
        with self.assertRaises(PartialTransition) as caught:
            self.flow().set_status("R-10", "idea")
        self.assertIsNotNone(caught.exception.__cause__)
        self.assertEqual(caught.exception.case, "partial_transition")

    def test_a_stopped_change_keeps_its_cause_through_pickling(self):
        number = self.add("R-11", "ready")
        self.server.faults[("PUT", f"/issues/{number}/labels")] = "drop"
        with self.assertRaises(PartialTransition) as caught:
            self.flow().set_status("R-11", "idea")
        copy = pickle.loads(pickle.dumps(caught.exception))
        cause = caught.exception.__cause__
        self.assertIsNotNone(cause)
        assert cause is not None and copy.__cause__ is not None
        self.assertEqual((type(copy.__cause__).__name__, str(copy.__cause__), getattr(copy.__cause__, "status", None)),
                         (type(cause).__name__, str(cause), getattr(cause, "status", None)))

    def test_a_cause_that_cannot_be_pickled_does_not_stop_the_pickling(self):
        failure = self.flow().refuse("stopped")
        failure.__cause__ = type("Local", (Exception,), {})("not picklable")
        copy = pickle.loads(pickle.dumps(failure))
        self.assertEqual((str(copy), copy.__cause__), ("stopped", None))

    def test_a_long_chain_of_causes_pickles_in_linear_time_and_keeps_every_link(self):
        chain = self.flow().refuse("link 0")
        for depth in range(1, 30):
            link = self.flow().refuse(f"link {depth}")
            link.__cause__ = chain
            chain = link
        copy = pickle.loads(pickle.dumps(chain))
        texts = []
        while copy is not None:
            texts.append(str(copy))
            copy = copy.__cause__
        self.assertEqual(texts, [f"link {depth}" for depth in range(29, -1, -1)])

    def test_a_cycle_of_causes_does_not_hang_or_fail_the_pickling(self):
        first, second = self.flow().refuse("first"), self.flow().refuse("second")
        first.__cause__, second.__cause__ = second, first
        copy = pickle.loads(pickle.dumps(first))
        self.assertEqual(str(copy), "first")


class OwnParams(unittest.TestCase):
    def test_a_refusal_built_directly_does_not_share_its_params(self) -> None:
        first, second = Refused("one"), Refused("two")
        first.params["task"] = 1
        self.assertEqual(second.params, {})


class Reads(FlowCase):
    def test_the_journal_is_one_request_without_paging(self):
        number = self.add("J-1", "ready")
        self.server.comments[number] = [{"id": i, "body": f"c{i}", "html_url": "x", "assets": []} for i in range(1, 80)]
        self.assertEqual(len(self.flow().issues.comments(number)), 79)
        self.assertEqual([e[1] for e in self.server.log if e[1].endswith("/comments")], [f"/issues/{number}/comments"])

    def test_a_missing_issue_is_the_servers_404_not_a_refusal(self):
        with self.assertRaises(Exception) as caught:
            self.flow().task(999)
        self.assertEqual(getattr(caught.exception, "status", None), 404)
        self.assertNotIsInstance(caught.exception, Refused)

    def test_the_neighbours_of_a_card(self):
        epic = self.add("N-1", "epic")
        child = self.add("N-2", "ready", parent=epic)
        blocker = self.add("N-3", "ready")
        number = self.add("N-4", "ready", parent=epic, deps=[blocker])
        blocked = self.add("N-5", "ready", deps=[number])
        flow = self.flow()
        near = flow.neighbours(flow.task(number))
        self.assertEqual((near.parent.number, [t.number for t in near.children], [t.number for t in near.blockers],
                          [t.number for t in near.blocks]), (epic, [], [blocker], [blocked]))
        top = flow.neighbours(flow.task(epic))
        self.assertEqual((top.parent, sorted(t.number for t in top.children)), (None, sorted([child, number])))

    def test_the_closed_children_of_an_epic_are_counted_from_the_snapshot(self):
        epic = self.add("C-1", "epic")
        self.add("C-2", "merged", parent=epic, state="closed")
        self.add("C-3", "ready", parent=epic)
        flow = self.flow()
        self.assertEqual(flow.children_closed(flow.task(epic)), (1, 2))

    def test_the_modules_of_a_card_are_replaced(self):
        self.server.add_label("модуль/web")
        number = self.add("M-1", "ready")
        self.server.issues[number]["labels"].append(self.server.labels["модуль/agent"])
        flow = self.flow(modules={"agent": "а", "web": "в"})
        self.assertEqual(flow.set_modules("M-1", ["web"]).modules, ("web",))
        with self.assertRaises(Refused) as caught:
            flow.set_modules("M-1", ["nope"])
        self.assertEqual(case(caught)[0], "unknown_module")
        self.assertEqual(self.status_of(number), ["status/ready"])


class Queues(FlowCase):
    def queue(self, order, extra="", status="epic"):
        return self.add("Q-0", status, body=f"Очередь: {order}\n{extra}\n## Цель\nx\n")

    def test_the_first_takeable_card_of_the_queue_answers(self):
        done, first, second = self.add("U-1", "merged", state="closed"), self.add("U-2", "ready"), self.add("U-3", "ready")
        queue = self.queue("U-1, U-2, U-3")
        flow = self.flow()
        self.assertEqual(flow.next_in_queue(flow.task(queue), []).number, first)
        self.assertEqual(flow.next_in_queue(flow.task(queue), ["U-2"]).number, second)
        self.assertIsNone(flow.next_in_queue(flow.task(queue), ["U-2", "U-3"]))
        self.assertIsNotNone(done)

    def test_a_queue_names_what_breaks_it(self):
        self.add("V-1", "ready")
        self.add("V-2", "ready")
        self.add("V-2", "ready")
        flow = self.flow()
        with self.assertRaises(Refused) as caught:
            flow.next_in_queue(flow.task(self.queue("V-1, V-9")), [])
        self.assertEqual((case(caught)[0], case(caught)[1]["unknown"]), ("queue_unknown", ["V-9"]))
        with self.assertRaises(Refused) as caught:
            flow.next_in_queue(flow.task(self.queue("V-2")), [])
        self.assertEqual(case(caught)[0], "queue_repeated")
        plain = self.add("V-3", "ready")
        with self.assertRaises(Refused) as caught:
            flow.next_in_queue(flow.task(plain), [])
        self.assertEqual(case(caught)[0], "queue_missing")
        with self.assertRaises(Refused) as caught:
            flow.next_in_queue(flow.task(self.queue("V-1")), ["bad id"])
        self.assertEqual(case(caught)[0], "bad_id")

    def test_the_check_card_of_a_batch_waits_for_the_others(self):
        self.add("W-1", "ready")
        self.add("W-2", "ready")
        queue = self.queue("W-1, W-2", "Партия: batch/x")
        flow = self.flow()
        self.assertEqual(flow.next_in_queue(flow.task(queue), ["W-1"]), None)

    def test_every_open_queue_answers_and_a_broken_one_is_named(self):
        self.add("X-1", "ready")
        self.add("Q-A", "epic", body="Очередь: X-1\n\n## Цель\nx\n")
        self.add("Q-B", "epic", body="Очередь: X-9\n\n## Цель\nx\n")
        found, queues, broken = self.flow().next_in_any_queue([])
        self.assertEqual((found.task_id, [q.task_id for q in queues], len(broken)), ("X-1", ["Q-A", "Q-B"], 1))
        self.assertEqual(broken[0].case, "queue_unknown")

    def test_several_queues_with_different_cards_are_refused(self):
        self.add("Y-1", "ready")
        self.add("Y-2", "ready")
        self.add("Q-A", "epic", body="Очередь: Y-1\n\n## Цель\nx\n")
        self.add("Q-B", "epic", body="Очередь: Y-2\n\n## Цель\nx\n")
        with self.assertRaises(Refused) as caught:
            self.flow().next_in_any_queue([])
        self.assertEqual(case(caught)[0], "several_queues")

    def test_a_server_failure_in_one_queue_fails_the_call(self):
        self.add("Z-1", "ready")
        self.add("Q-A", "epic", body="Очередь: Z-1\n\n## Цель\nx\n")
        flow = self.flow()
        self.server.refusals[("GET", "/issues/1/dependencies")] = (500, "scripted")
        with self.assertRaises(Exception) as caught:
            flow.next_in_any_queue([])
        self.assertEqual(getattr(caught.exception, "status", None), 500)
        self.assertNotIsInstance(caught.exception, Refused)


class Labels(FlowCase):
    def test_a_status_label_held_by_cards_is_reported_in_russian_with_the_holders(self):
        self.server.add_label("status/old-held")
        held = self.add("L-1", "ready")
        self.issue(held)["labels"].append(self.server.labels["status/old-held"])
        report = dict(self.flow().reconcile_labels())
        self.assertEqual(report["status/old-held"], f"лишний, у задач: #{held}")


if __name__ == "__main__":
    unittest.main()
