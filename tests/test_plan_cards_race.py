#!/usr/bin/env python3
"""The planner's drop of closed cards (`cli.plan_cards`) while a reaction changes the owner's queue mid-plan: the
reaction's enqueue and dequeue (`queue_enqueuer`, `queue_dropper`) both survive the planner's write."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, ROOT)
from singlepane import cli  # noqa: E402
from singlepane.settings import config  # noqa: E402
from singlepane.core import queue_intents  # noqa: E402


def card(number):
    return {"kind": "card", "project": "p", "number": number}


class PlanCardsBesideReactions(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.controls_file = self.dir / "controls.json"
        self.mode_file = self.dir / "mode.json"
        self.project = config.Project(name="p", repo=str(self.dir / "p"), key="P", tracker="acme", delivery="local")
        self.store = queue_intents.of_machine(self.controls_file)
        queue_intents.save(self.store, [card(1), card(2)], now=0.0)

    def plan_with(self, during_plan):
        """plan_cards where card 1 is closed; `during_plan` runs inside the planning call, between the planner's
        reads and its write."""
        def plan(port, entries, ways, **kwargs):
            during_plan()
            return SimpleNamespace(denied=False, ready=[2], prepared={}, titles={}, finished=[1], waiting={}, cycles={})
        with patch.object(cli, "state_dir_of", lambda repo: self.dir / "state"), \
                patch.object(cli.planning, "build_port", lambda project: SimpleNamespace()), \
                patch.object(cli.planning, "plan", plan), \
                patch.object(cli.delivery, "uses_prs", lambda project: False), \
                patch.object(cli.delivery, "for_project", lambda *a: SimpleNamespace(busy=lambda: set())):
            return cli.plan_cards(None, self.project, queue_intents.load(self.store), self.mode_file, [], False)

    def queue(self):
        return [e["number"] for e in queue_intents.load(self.store)]

    def test_a_card_enqueued_mid_plan_stays(self):
        enqueue = cli.queue_enqueuer(self.controls_file)
        self.plan_with(lambda: enqueue(self.project, "card", 3))
        self.assertEqual(self.queue(), [2, 3])

    def test_a_card_dequeued_mid_plan_does_not_come_back(self):
        drop = cli.queue_dropper(self.controls_file)
        self.plan_with(lambda: drop(card(2)))
        self.assertEqual(self.queue(), [])

    def test_the_closed_card_leaves_when_nothing_else_moves(self):
        self.plan_with(lambda: None)
        self.assertEqual(self.queue(), [2])


if __name__ == "__main__":
    unittest.main()
