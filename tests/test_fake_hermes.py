#!/usr/bin/env python3
"""The fake `hermes` of the tests (tests/fakes/hermes): first on PATH in every test, so no test starts the real command.
It answers `kanban show <id> --json` and `kanban list --json` from recorded JSON files and refuses everything else."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

FAKE = Path(__file__).resolve().parent / "fakes" / "hermes"
RECORDED = Path(__file__).resolve().parent / "fixtures" / "hermes"


class FakeHermes(unittest.TestCase):
    def setUp(self):
        self.board = tempfile.TemporaryDirectory()
        self.addCleanup(self.board.cleanup)
        self.log = Path(self.board.name) / "calls.log"
        self.env = {**os.environ, "FAKE_HERMES_BOARD": self.board.name, "FAKE_HERMES_LOG": str(self.log)}

    def run_fake(self, *args):
        return subprocess.run([str(FAKE), *args], capture_output=True, text=True, env=self.env, timeout=20)

    def test_every_test_finds_the_fake_first_on_the_path(self):
        self.assertEqual(Path(shutil.which("hermes")).resolve(), FAKE.resolve())

    def test_show_prints_the_recorded_task(self):
        shown = {"task": {"id": "t_1", "status": "ready"}, "events": [], "runs": []}
        (Path(self.board.name) / "t_1.json").write_text(json.dumps(shown))
        done = self.run_fake("kanban", "show", "t_1", "--json")
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, shown))

    def test_show_of_an_unknown_task_fails_as_the_real_command_does(self):
        # the real `hermes kanban show t_missing --json`: stderr "no such task: t_missing", exit 1
        done = self.run_fake("kanban", "show", "t_missing", "--json")
        self.assertEqual((done.returncode, done.stdout, done.stderr.strip()), (1, "", "no such task: t_missing"))

    def test_list_prints_the_recorded_tasks_or_an_empty_board(self):
        self.assertEqual(json.loads(self.run_fake("kanban", "list", "--json").stdout), [])
        (Path(self.board.name) / "list.json").write_text(json.dumps([{"id": "t_1"}]))
        self.assertEqual(json.loads(self.run_fake("kanban", "list", "--json").stdout), [{"id": "t_1"}])

    def test_the_recorded_samples_are_what_the_board_shows(self):
        for name in ("show.json", "list.json"):
            self.assertTrue(json.loads((RECORDED / name).read_text()), name)

    def test_anything_else_is_refused_and_logged(self):
        done = self.run_fake("kanban", "create", "x")
        self.assertEqual(done.returncode, 97)
        self.assertIn("fake hermes", done.stderr)
        self.assertEqual(json.loads(self.log.read_text().splitlines()[0]), ["kanban", "create", "x"])

    def test_a_call_is_logged_when_it_is_answered(self):
        self.run_fake("kanban", "show", "t_missing", "--json")
        self.assertEqual(json.loads(self.log.read_text().splitlines()[0]), ["kanban", "show", "t_missing", "--json"])


if __name__ == "__main__":
    unittest.main()
