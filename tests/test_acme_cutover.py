#!/usr/bin/env python3
"""The cutover of a acme-shaped project to the harness's local delivery, end to end through `cli.run_tick`: the owner's
queue (an epic, a single card, a batch's cards) goes from the plan to a start and to the merge into the local target
branch; a repeated tick, a restart (a new pass that reads only the files and Git) and `stop` / `stop-all` never claim
a card twice, never merge twice and never start anything the owner stopped. Other projects keep their path.

Real Git repositories in a temporary directory; the Hermes board, the tracker's handoff port and its planning port are
fakes (the real ones are exercised by `tests/live/rehearse_cutover.py` on a sandbox Forgejo)."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import cli  # noqa: E402
from agent_harness.settings import config  # noqa: E402
from agent_harness.core import controls, kanban_run, modes, planning  # noqa: E402
from agent_harness.settings.config import Project  # noqa: E402
from test_kanban_run import ID, git  # noqa: E402
from test_local_delivery import CARD, LocalCase  # noqa: E402


class QueuePort:
    """The planning port over the handoff fake: epics are lists of numbers, a card's blockers are `blocks`."""

    def __init__(self, handoff, epics, blockers):
        self.handoff, self.epics, self.blockers = handoff, epics, blockers

    def access(self):
        return planning.Access(True)

    def epic(self, name):
        return [planning.Member(n, tuple(self.blockers.get(n, ()))) for n in self.epics[name]]

    def card(self, number):
        card = self.handoff.cards[number]
        blockers = tuple(planning.Blocker(b, not self.handoff.cards[b]["open"]) for b in self.blockers.get(number, ()))
        takeable = card["open"] and card["holder"] is None and not card["settled"]
        return planning.Card(number, takeable, None if takeable else ("closed" if not card["open"] else "owned"),
                             blockers, frozenset(), card["title"])


class Cutover(LocalCase):
    def setUp(self):
        super().setUp()
        for number, name in ((8, "Second"), (9, "Third")):
            self.port.cards[number] = dict(self.port.cards[7], title=name)
        self.mode_file, self.controls_file = self.dir / "mode.json", self.dir / "controls.json"
        self.queue([{"kind": "card", "project": "p", "number": 7}])
        self.machine = config.Machine({}, {}, None, {"p": self.project})
        self.out, self.gh = [], []

    def queue(self, entries):
        controls.update(self.controls_file, queue=entries)

    def tick(self, dry_run=False, epics=None, blockers=None, machine=None):
        """One `harness tick` as a new process would run it: nothing is kept in memory between two calls."""
        port = QueuePort(self.port, epics or {}, blockers or {})
        real = subprocess.run

        def no_gh(argv, *a, **k):
            if argv[0] == "gh" or "push" in argv or "fetch" in argv:
                self.gh.append(argv)
                raise AssertionError(f"a remote or `gh` call of a local delivery: {argv}")
            return real(argv, *a, **k)
        lines = []
        with mock.patch.object(cli, "controls_path_of_mode", return_value=self.controls_file), \
                mock.patch.object(cli, "state_dir_of", return_value=self.state_dir), \
                mock.patch.object(cli, "tracker_for", return_value=self.tracker), \
                mock.patch.object(cli, "pick_pair", return_value=("w", "r")), \
                mock.patch.object(cli.planning, "build_port", return_value=port), \
                mock.patch.object(cli, "doctor_pass", return_value={"problems": [], "stop": False}), \
                mock.patch.object(cli.workers, "reconcile"), \
                mock.patch.object(cli, "start_pr_fixes", return_value=0), \
                mock.patch.object(cli.subprocess, "run", no_gh), \
                mock.patch.object(cli.kanban_run, "board_tasks", lambda ids: []), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: lines.append(a[0] if a else "")):
            cli.run_tick(machine or self.machine, self.sent.append, dry_run, self.mode_file, as_json=dry_run)
        self.out += lines
        return lines

    def runs(self):
        return [json.loads(p.read_text()) for p in kanban_run.run_files(self.state_dir)]

    def work(self, run_id, number):
        """The worker's turn, played: a commit with the card's trailer and the board task done."""
        s = kanban_run.load(self.state_dir, run_id)
        self.commit(s, text=f"x = {number}\nline = 1\n", message=f"perf(x): card {number}\n\nTask: "
                    f"ACME-TRACKER-HARNESS.7 #{number}")
        self.board_set(s["tasks"][-1], "done")

    def test_the_first_tick_of_a_project_with_no_state_directory_yet_starts_its_card(self):
        self.assertFalse(self.state_dir.exists())
        self.tick()
        self.assertEqual(self.port.claims, [(7, "harness:acme-7")])
        self.assertTrue((self.state_dir / "tick-cycles.json").is_file())

    def test_the_owner_hears_the_card_by_the_projects_own_key(self):
        self.tick()
        started = [text for text in self.sent if "запущена" in text]
        self.assertEqual(len(started), 1)
        self.assertIn("ACME-7", started[0])
        self.assertNotIn("ACME", started[0])

    def test_a_pending_run_is_neither_claimed_nor_merged_twice_by_a_repeated_tick_and_a_restart(self):
        self.tick()
        self.assertEqual(self.port.claims, [(7, "harness:acme-7")])
        self.work("acme-7", 7)
        self.port.finish_fails = 1                       # the status write fails after the merge
        self.tick()
        self.assertEqual(self.runs()[0]["phase"], "STATUS_PENDING")
        merged = self.merges()
        self.assertEqual(len(merged), 1)
        self.assertEqual(self.port.finished, [])
        for _ in range(2):                               # a repeated tick and a restart: the same files, a new pass
            self.tick()
            self.assertEqual(self.port.claims, [(7, "harness:acme-7")])
            self.assertEqual(self.merges(), merged)
        self.assertEqual(self.runs()[0]["phase"], "MERGED")
        self.assertEqual(self.port.finished, [(7, "harness:acme-7")])
        self.assertEqual(len(self.runs()), 1)            # no second run for the same card
        self.tick()
        self.assertEqual((len(self.merges()), len(self.runs()), self.port.finished), (1, 1, [(7, "harness:acme-7")]))
        self.assert_remote_untouched()
        self.assertEqual(self.gh, [])

    def test_the_tick_walks_an_epic_a_single_card_and_a_batch_in_the_owners_order(self):
        self.port.cards[10] = dict(self.port.cards[7], title="Batch queue card")
        self.queue([{"kind": "card", "project": "p", "number": 9},
                    {"kind": "epic", "project": "p", "name": "E"},
                    {"kind": "card", "project": "p", "number": 7}])
        epics, blockers = {"E": [8, 7]}, {8: (7,)}         # 8 is blocked by 7: dependency order inside the epic
        shown = json.loads(self.tick(dry_run=True, epics=epics, blockers=blockers)[-1])
        self.assertEqual([i["ref"] for i in shown["queue"]], ["ACME-9", "ACME-7"])
        self.assertEqual({i["ref"]: i["reason"]["kind"] for i in shown["waiting"]}, {"ACME-8": "blocked"})
        self.assertEqual(self.runs(), [])                # a dry pass starts and claims nothing
        self.assertEqual(self.port.claims, [])

    def test_stop_means_no_new_claim_and_a_started_card_still_finishes(self):
        self.tick()
        self.assertEqual(len(self.runs()), 1)
        with mock.patch.object(cli, "owner_kanban"):
            cli.run_switch("stop", self.machine, self.mode_file, self.controls_file)
        self.queue([{"kind": "card", "project": "p", "number": 7}, {"kind": "card", "project": "p", "number": 8}])
        self.tick()
        self.assertEqual(self.port.claims, [(7, "harness:acme-7")])     # card 8 was not taken
        self.work("acme-7", 7)
        self.tick()                                                   # the started card is delivered under a stop
        self.assertEqual(self.runs()[0]["phase"], "MERGED")
        self.tick()
        self.assertEqual((self.port.claims, len(self.merges())), ([(7, "harness:acme-7")], 1))
        self.assertEqual(modes.load(self.mode_file)["kind"], "pause")

    def test_stop_all_blocks_the_board_tasks_and_start_resumes_exactly_those(self):
        self.tick()
        task = kanban_run.load(self.state_dir, "acme-7")["tasks"][-1]
        calls = []

        def owner(*args):
            calls.append(args)
            if args[0] == "list":
                return [{"id": task, "status": "ready"}]
            if args[0] == "show":
                return {"task": {"id": args[1], "status": "blocked"},
                        "events": [{"kind": "blocked", "payload": {"reason": cli.stopping.REASON}}]}
        with mock.patch.object(cli, "owner_kanban", owner):
            cli.run_switch("stop-all", self.machine, self.mode_file, self.controls_file)
            self.assertEqual(controls.load(self.controls_file)["stopped"], [task])
            self.tick()
            self.assertEqual(self.port.claims, [(7, "harness:acme-7")])
            cli.run_switch("start", self.machine, self.mode_file, self.controls_file)
        self.assertIn(("block", task, cli.stopping.REASON), calls)
        self.assertIn(("unblock", task), calls)
        self.assertEqual(controls.load(self.controls_file)["stopped"], [])
        self.assertEqual(self.port.released, [])         # a stop never releases a card, never resets its status
        self.assertEqual(modes.load(self.mode_file)["kind"], "nonstop")

    def test_switching_the_queue_off_changes_no_run_no_card_and_no_git(self):
        self.tick()
        self.work("acme-7", 7)
        self.tick()
        before = (self.merges(), self.runs(), dict(self.port.cards[7]), git(self.repo, "rev-parse", "master"))
        self.queue([])
        self.tick()
        self.assertEqual((self.merges(), self.runs(), dict(self.port.cards[7]), git(self.repo, "rev-parse", "master")),
                         before)

    def test_a_preview_project_is_shown_and_never_claimed_swept_or_merged(self):
        acme = Project(name="acme", repo=str(self.repo), key="acme", target="master", delivery="preview")
        self.queue([{"kind": "card", "project": "acme", "number": 7}])
        machine = config.Machine({}, {}, None, {"acme": acme})
        shown = json.loads(self.tick(dry_run=True, machine=machine)[-1])
        self.assertEqual([i["ref"] for i in shown["queue"]], ["ACME-7"])
        self.tick(machine=machine)
        self.assertEqual((self.port.claims, self.runs(), self.merges()), ([], [], []))

    def test_a_project_of_another_delivery_keeps_its_own_path(self):
        """The sweep gets the projects that act; a pull-request project is still swept with its own strategy."""
        other = Project(name="q", repo=str(self.dir / "q"), key="q", delivery="pr")
        machine = config.Machine({}, {}, None, {"p": self.project, "q": other})
        swept = []
        with mock.patch.object(cli.kanban_run, "sweep", side_effect=lambda ps, *a, **k: swept.append(
                [p.name for p in ps]) or {}), \
                mock.patch.object(cli.workers, "reconcile"), \
                mock.patch.object(cli, "pin_comments", return_value=[]), \
                mock.patch.object(cli, "sync_stacks", return_value={}), \
                mock.patch.object(cli.subprocess, "run", return_value=mock.Mock(stdout="[]")):
            self.queue([])
            self.tick(machine=machine)
        self.assertEqual(swept, [["p", "q"]])


if __name__ == "__main__":
    unittest.main()
