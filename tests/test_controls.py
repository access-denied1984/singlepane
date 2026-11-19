#!/usr/bin/env python3
"""The owner's controls (one machine file the desktop tab edits): the queue of epics and cards, the jobs the agents
do by themselves, and which actions ask him first."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import controls, next_cards  # noqa: E402


class Store(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "controls.json"

    def test_a_missing_file_gives_the_defaults(self):
        c = controls.load(self.path)
        self.assertEqual(c["queue"], [])
        self.assertFalse(c["jobs"]["review_colleagues"])
        self.assertTrue(c["jobs"]["pr_fixes"])
        self.assertEqual(c["approvals"]["merge"], "ask")
        self.assertEqual(c["approvals"]["publish_fixes"], "auto")

    def test_a_change_is_kept_and_the_rest_stays(self):
        controls.update(self.path, jobs={"review_colleagues": True}, approvals={"open_pr": "ask"})
        c = controls.load(self.path)
        self.assertTrue(c["jobs"]["review_colleagues"])
        self.assertTrue(c["jobs"]["pr_fixes"])
        self.assertEqual(c["approvals"]["open_pr"], "ask")
        self.assertEqual(c["approvals"]["merge"], "ask")

    def test_unknown_names_and_values_are_refused_and_nothing_is_written(self):
        for bad in ({"jobs": {"rm": True}}, {"jobs": {"pr_fixes": "yes"}}, {"approvals": {"merge": "never"}},
                    {"queue": [{"kind": "epic"}]}, {"queue": [{"kind": "card", "project": "p", "number": "12"}]},
                    {"queue": [{"kind": "label", "project": "p", "name": "x"}]}):
            with self.subTest(bad=bad), self.assertRaises(controls.ControlsError):
                controls.update(self.path, **bad)
        self.assertFalse(self.path.exists())

    def test_the_queue_is_replaced_as_a_whole_in_the_given_order(self):
        queue = [{"kind": "card", "project": "acme-cc", "number": 1601},
                 {"kind": "epic", "project": "acme-cc", "name": "Device settings and reset timer"}]
        controls.update(self.path, queue=queue)
        self.assertEqual(controls.load(self.path)["queue"], queue)
        controls.update(self.path, queue=list(reversed(queue)))
        self.assertEqual(controls.load(self.path)["queue"], list(reversed(queue)))

    def test_cards_never_to_take_are_kept_per_project_without_repeats(self):
        controls.update(self.path, skip=[{"project": "p", "number": 1574}, {"project": "p", "number": 1574},
                                         {"project": "p", "number": 1531}])
        self.assertEqual(controls.load(self.path)["skip"], [{"project": "p", "number": 1531}, {"project": "p", "number": 1574}])
        self.assertEqual(controls.skipped_cards(controls.load(self.path), "p"), {1531, 1574})
        self.assertEqual(controls.skipped_cards(controls.load(self.path), "other"), set())
        with self.assertRaises(controls.ControlsError):
            controls.update(self.path, skip=[{"project": "p", "number": "x"}])

    def test_a_duplicate_queue_entry_is_refused(self):
        card = {"kind": "card", "project": "p", "number": 5}
        with self.assertRaises(controls.ControlsError):
            controls.update(self.path, queue=[card, dict(card)])

    def test_the_file_is_json_a_person_can_read(self):
        controls.update(self.path, jobs={"stack_sync": False})
        self.assertFalse(json.loads(self.path.read_text())["jobs"]["stack_sync"])


class Tracker:
    def __init__(self, epics):
        self.epics = epics

    def epic_cards(self, name):
        return self.epics[name]


class Plan(unittest.TestCase):
    def test_epics_and_cards_mix_in_the_queue_order_without_repeats(self):
        tracker = Tracker({"A": [{"number": 2, "deps": [1]}, {"number": 1, "deps": []}],
                           "B": [{"number": 7, "deps": []}, {"number": 2, "deps": []}]})
        queue = [{"kind": "card", "project": "p", "number": 9}, {"kind": "epic", "project": "p", "name": "A"},
                 {"kind": "epic", "project": "p", "name": "B"}, {"kind": "card", "project": "p", "number": 1}]
        self.assertEqual(next_cards.plan(tracker, queue), ([9, 1, 2, 7], {}))

    def test_a_cycle_in_an_epic_is_reported_by_its_name(self):
        tracker = Tracker({"A": [{"number": 1, "deps": [2]}, {"number": 2, "deps": [1]}, {"number": 3, "deps": []}]})
        self.assertEqual(next_cards.plan(tracker, [{"kind": "epic", "project": "p", "name": "A"}]), ([3], {"A": [1, 2]}))


if __name__ == "__main__":
    unittest.main()
