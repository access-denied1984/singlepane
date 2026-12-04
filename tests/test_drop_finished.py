#!/usr/bin/env python3
"""The planner's drop of closed cards from the owner's queue next to a reaction's enqueue."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, ROOT)
from singlepane import cli  # noqa: E402
from singlepane.core import queue_intents  # noqa: E402


def card(number, project="p"):
    return {"kind": "card", "project": project, "number": number}


class DropFinished(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "controls.json"
        self.store = queue_intents.of_machine(self.path)

    def test_only_the_closed_cards_of_the_project_leave(self):
        epic = {"kind": "epic", "project": "p", "name": "e"}
        queue_intents.save(self.store, [card(1), card(2), card(1, "q"), epic], now=0.0)
        cli.drop_finished(self.path, "p", {1})
        self.assertEqual(queue_intents.load(self.store), [card(2), card(1, "q"), epic])

    def test_drops_beside_enqueues_from_another_process_lose_no_enqueue(self):
        queue_intents.save(self.store, [card(n) for n in range(100, 140)], now=0.0)
        enqueue = ("import sys; sys.path.insert(0, sys.argv[1])\nfrom singlepane.core import queue_intents\n"
                   "store = queue_intents.of_machine(sys.argv[2])\n"
                   "for n in range(60):\n"
                   "    queue_intents.update(store, lambda q, n=n: q + [{'kind': 'card', 'project': 'p', 'number': n}], now=0.0)\n")
        drop = ("import sys; sys.path.insert(0, sys.argv[1])\nfrom singlepane import cli\n"
                "for n in range(100, 140):\n    cli.drop_finished(sys.argv[2], 'p', {n})\n")
        procs = [subprocess.Popen([sys.executable, "-c", code, ROOT, str(self.path)]) for code in (enqueue, drop)]
        self.assertEqual([p.wait() for p in procs], [0, 0])
        self.assertEqual(sorted(e["number"] for e in queue_intents.load(self.store)), list(range(60)))


if __name__ == "__main__":
    unittest.main()
