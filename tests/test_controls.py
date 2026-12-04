#!/usr/bin/env python3
"""The owner's controls (one machine file the desktop tab edits): the queue of epics and cards, the jobs the agents
do by themselves, and which actions ask him first."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import controls  # noqa: E402


class Store(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "controls.json"

    def test_concurrent_queue_changes_from_processes_lose_nothing(self):
        import subprocess
        code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
                "from singlepane.core import controls\n"
                "for n in range(int(sys.argv[3]), int(sys.argv[3]) + 15):\n"
                "    controls.update(sys.argv[2], queue=lambda q, n=n: q + [{'kind': 'card', 'project': 'p', 'number': n}])\n")
        root = str(Path(__file__).resolve().parent.parent)
        procs = [subprocess.Popen([sys.executable, "-c", code, root, str(self.path), str(start)]) for start in (0, 100, 200, 300)]
        self.assertEqual([p.wait() for p in procs], [0] * 4)
        self.assertEqual(len(controls.load(self.path)["queue"]), 60)

    def test_queue_function_sees_the_queue_it_changes(self):
        controls.update(self.path, queue=[{"kind": "card", "project": "p", "number": 1}])
        out = controls.update(self.path, queue=lambda q: q + [{"kind": "card", "project": "p", "number": 2}])
        self.assertEqual([e["number"] for e in out["queue"]], [1, 2])

    def test_project_overrides_inherit_and_survive_default_and_queue_changes(self):
        controls.update(self.path, project="a", jobs={"pr_fixes": False}, approvals={"merge": "ask"}, policy={"on_comment": "fix"})
        controls.update(self.path, approvals={"merge": "auto"}, queue=[])
        a, b = controls.load(self.path, "a"), controls.load(self.path, "b")
        self.assertFalse(a["jobs"]["pr_fixes"])
        self.assertTrue(b["jobs"]["pr_fixes"])
        self.assertEqual(a["approvals"]["merge"], "ask")
        self.assertEqual(b["approvals"]["merge"], "auto")
        self.assertEqual(a["policy"]["on_comment"], "fix")
        self.assertEqual(b["policy"]["on_comment"], "ask")
        self.assertEqual(json.loads(self.path.read_text())["per_project"]["a"]["approvals"]["merge"], "ask")

    def test_reset_restores_inheritance_and_removes_empty_overrides(self):
        controls.update(self.path, project="a", jobs={"pr_fixes": False}, approvals={"merge": "auto"}, policy={"on_comment": "fix"})
        controls.update(self.path, project="a", reset=["jobs.pr_fixes", "approvals.merge", "policy.on_comment"])
        self.assertEqual(controls.load(self.path, "a"), controls.load(self.path))
        self.assertNotIn("a", json.loads(self.path.read_text())["per_project"])

    def test_project_capacity_and_priority_inherit_and_reset(self):
        controls.update(self.path, project="a", max_active=1, policy={"priority": ["cards", "pr_fixes"]})
        self.assertEqual(controls.load(self.path, "a")["max_active"], 1)
        self.assertIsNone(controls.load(self.path, "b")["max_active"])
        self.assertEqual(controls.load(self.path, "a")["policy"]["priority"], ["cards", "pr_fixes"])
        controls.update(self.path, project="a", reset=["max_active", "policy.priority"])
        self.assertEqual(controls.load(self.path, "a"), controls.load(self.path))

    def test_bad_project_changes_write_nothing(self):
        for change in ({"project": "a", "policy": 42}, {"project": "a", "policy": {"priority": [1, "cards"]}},
                       {"project": "a", "max_active": 0}, {"project": "a", "max_active": True},
                       {"project": "a", "policy": {"priority": ["cards"]}},
                       {"reset": ["approvals.merge"]}, {"project": "a", "jobs": {"pr_fixes": "yes"}}):
            with self.subTest(change=change), self.assertRaises(controls.ControlsError):
                controls.update(self.path, **change)
        self.assertFalse(self.path.exists())

    def test_legacy_file_has_same_effective_controls(self):
        self.path.write_text(json.dumps({"jobs": {"pr_fixes": False}, "approvals": {"merge": "auto"}}))
        self.assertEqual(controls.load(self.path, "a"), controls.load(self.path))

    def test_project_rejects_invalid_group_types_and_null_comment(self):
        for change in ({"jobs": []}, {"approvals": "auto"}, {"policy": {"on_comment": None}}):
            with self.subTest(change=change), self.assertRaises(controls.ControlsError):
                controls.update(self.path, project="a", **change)
        self.assertFalse(self.path.exists())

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


if __name__ == "__main__":
    unittest.main()


def test_a_card_entry_a_reaction_queued_keeps_its_mark(tmp_path):
    path = tmp_path / 'controls.json'
    controls.update(path, queue=[{'kind': 'card', 'project': 'a', 'number': 5, 'origin': 'reaction', 'x': 1},
                                 {'kind': 'card', 'project': 'a', 'number': 6, 'origin': 'other'}])
    assert controls.load(path)['queue'] == [{'kind': 'card', 'project': 'a', 'number': 5, 'origin': 'reaction'},
                                            {'kind': 'card', 'project': 'a', 'number': 6}]
