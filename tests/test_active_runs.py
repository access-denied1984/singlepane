#!/usr/bin/env python3
"""A slot is a card a worker holds now: a run in an active phase counts unless its board task is blocked (waiting
for an answer or stopped by the owner), so a stopped card does not keep the next one from starting."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import cli  # noqa: E402
from agent_harness.core import kanban_run  # noqa: E402


class ActiveRuns(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.machine = SimpleNamespace(projects={"p": SimpleNamespace(repo=self.dir)})

    def runs(self, *rows):
        files = []
        for i, (phase, task) in enumerate(rows):
            path = self.dir / f"r{i}.json"
            path.write_text(json.dumps({"phase": phase, "tasks": [task] if task else []}))
            files.append(path)
        return files

    def count(self, files, statuses):
        with mock.patch.object(cli, "state_dir_of", lambda repo: repo), \
                mock.patch.object(kanban_run, "run_files", lambda d: files), \
                mock.patch.object(kanban_run, "board_tasks",
                                  lambda ids: [{"task": {"id": i, "status": statuses[i]}} for i in ids if i in statuses]):
            return cli.active_runs(self.machine)

    def test_project_count_only_reads_its_own_runs(self):
        other = self.dir / 'other'
        other.mkdir()
        self.machine.projects['q'] = SimpleNamespace(repo=other)
        paths = self.runs(('RUNNING', 't_a'), ('RUNNING', 't_b'))
        with mock.patch.object(cli, 'state_dir_of', lambda repo: repo), \
                mock.patch.object(kanban_run, 'run_files', lambda d: paths if d == self.dir else []), \
                mock.patch.object(kanban_run, 'board_tasks', lambda ids: [
                    {'task': {'id': i, 'status': 'blocked' if i == 't_b' else 'running'}} for i in ids]):
            self.assertEqual(cli.active_runs(self.machine, 'p'), 1)
            self.assertEqual(cli.active_runs(self.machine, 'q'), 0)
            self.assertEqual(cli.active_runs(self.machine), 1)

    def test_a_blocked_board_task_frees_its_slot(self):
        files = self.runs(("RUNNING", "t_a"), ("RUNNING", "t_b"), ("PR_OPEN", "t_c"))
        self.assertEqual(self.count(files, {"t_a": "running", "t_b": "blocked", "t_c": "done"}), 1)

    def test_a_board_task_waiting_in_triage_frees_its_slot(self):
        # triage: waiting for the architect's split or a decision, no worker holds it
        files = self.runs(("RUNNING", "t_a"), ("RUNNING", "t_b"))
        self.assertEqual(self.count(files, {"t_a": "running", "t_b": "triage"}), 1)

    def test_an_archived_or_done_board_task_frees_its_slot(self):
        files = self.runs(("RUNNING", "t_a"), ("RUNNING", "t_b"), ("VERIFY_FIX", "t_c"))
        self.assertEqual(self.count(files, {"t_a": "running", "t_b": "archived", "t_c": "done"}), 1)

    def test_a_running_board_task_holds_its_slot(self):
        files = self.runs(("RUNNING", "t_a"), ("ITEMS_OPEN", "t_b"))
        self.assertEqual(self.count(files, {"t_a": "running", "t_b": "ready"}), 2)

    def test_a_run_still_preparing_counts(self):
        files = self.runs(("PREPARE", None), ("VERIFY_FIX", "t_a"))
        self.assertEqual(self.count(files, {"t_a": "ready"}), 2)


if __name__ == "__main__":
    unittest.main()
