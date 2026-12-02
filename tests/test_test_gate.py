#!/usr/bin/env python3
"""The test gate: a worker runs only the tests of its files, a reviewer runs none; the harness runs the project
check once before the merge."""
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import test_gate  # noqa: E402

VERIFY = "/srv/app/.venv/bin/python -m pytest -q tests"
NX = "corepack pnpm nx affected -t lint typecheck test"


def shown(role, key="harness:HAR-19"):
    events = [{"kind": "claimed", "payload": {"run_id": 1}}]
    if role == "reviewer":
        events.append({"kind": "claimed", "payload": {"run_id": 2, "source_status": "review"}})
    return {"task": {"id": "t_1", "idempotency_key": key}, "events": events}


def payload(command, task="t_1", tool="terminal"):
    return {"hook_event_name": "pre_tool_call", "tool_name": tool, "tool_input": {"command": command},
            "extra": {"kanban_task_id": task}}


def answer(command, role="worker", key="harness:HAR-19", task="t_1", tool="terminal", board=None):
    board = board or (lambda task_id: shown(role, key))
    return json.loads(test_gate.respond(payload(command, task, tool), board=board, verifies=(VERIFY, NX)))


class Worker(unittest.TestCase):
    def test_the_whole_suite_is_refused(self):
        for command in (VERIFY, "python -m pytest -q tests", "pytest tests/", "cd /w && .venv/bin/python -m pytest -q",
                        "pytest -q tests -k jsonschema", "python3 -m unittest discover"):
            with self.subTest(command=command):
                self.assertEqual(answer(command).get("action"), "block")
                self.assertIn("project check", answer(command)["message"])

    def test_the_tests_of_named_files_run(self):
        for command in ("pytest -q tests/test_port_errors.py", ".venv/bin/python -m pytest tests/test_a.py tests/test_b.py",
                        "python -m pytest -q tests/test_a.py::Cls::test_x -k foo --durations 5",
                        "cd tests && python3 -m unittest test_planning", "git diff --stat", "ls tests"):
            with self.subTest(command=command):
                self.assertEqual(answer(command), {})

    def test_the_project_check_of_another_runner_is_refused(self):
        self.assertEqual(answer(NX).get("action"), "block")


class Reviewer(unittest.TestCase):
    def test_no_test_run_at_all(self):
        for command in ("pytest -q tests/test_port_errors.py", "python3 -m unittest test_planning", VERIFY, NX,
                        "pnpm test", "npx jest src/a.spec.ts", "git log --oneline && pytest tests/test_a.py"):
            with self.subTest(command=command):
                got = answer(command, role="reviewer")
                self.assertEqual(got.get("action"), "block")
                self.assertIn("runs no tests", got["message"])

    def test_reading_is_free(self):
        for command in ("git diff master..HEAD", "grep -n pytest pyproject.toml", "cat tests/test_a.py"):
            with self.subTest(command=command):
                self.assertEqual(answer(command, role="reviewer"), {})


class OutOfScope(unittest.TestCase):
    def test_a_task_the_harness_did_not_create_is_not_gated(self):
        self.assertEqual(answer(VERIFY, key="something-else"), {})
        self.assertEqual(answer(VERIFY, key=None), {})

    def test_a_session_without_a_board_task_is_not_gated(self):
        self.assertEqual(answer(VERIFY, task=""), {})

    def test_another_tool_is_not_gated(self):
        self.assertEqual(answer(VERIFY, tool="read_file"), {})

    def test_a_command_that_runs_no_tests_does_not_read_the_board(self):
        read = []
        self.assertEqual(answer("git status", board=lambda task_id: read.append(task_id) or shown("worker")), {})
        self.assertEqual(read, [])

    def test_a_board_that_cannot_be_read_lets_the_call_through(self):
        self.assertEqual(answer(VERIFY, board=lambda task_id: None), {})


# the columns of the board database the hook reads, as the Hermes board creates them (tests/live/test_contracts.py
# checks them against the real board)
BOARD_SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL, idempotency_key TEXT);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER,
                          kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
"""


class BoardFile(unittest.TestCase):
    """The board as the hook reads it: a board database file, written here with the rows the Hermes board writes."""

    def setUp(self):
        self.db = Path(tempfile.mkdtemp()) / "kanban.db"
        self.addCleanup(shutil.rmtree, self.db.parent, True)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(BOARD_SCHEMA)

    def task(self, key, task_id="t_1"):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO tasks VALUES (?, 't', 'ready', ?)", (task_id, key))
        return task_id

    def claim(self, task_id, run_id, **payload):
        # a claim writes {"lock", "expires", "run_id"}; a claim of the review column adds "source_status": "review"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                         "VALUES (?, ?, 'claimed', ?, 0)",
                         (task_id, run_id, json.dumps({"lock": "host:1", "expires": 1, "run_id": run_id, **payload})))

    def read(self, task_id):
        return test_gate.board(task_id, db=self.db)

    def test_a_harness_task_claimed_for_work_is_a_worker(self):
        task_id = self.task("harness:HAR-1")
        self.claim(task_id, 1)
        self.assertEqual(test_gate.role_of(self.read(task_id)), "worker")

    def test_a_task_claimed_from_review_is_a_reviewer(self):
        task_id = self.task("harness:HAR-1:fix1")
        self.claim(task_id, 1)
        self.claim(task_id, 2, source_status="review")
        self.assertEqual(test_gate.role_of(self.read(task_id)), "reviewer")

    def test_a_task_without_the_harness_key_is_not_gated(self):
        task_id = self.task(None)
        self.claim(task_id, 1)
        self.assertIsNone(test_gate.role_of(self.read(task_id)))

    def test_an_unknown_task_reads_as_nothing(self):
        self.assertIsNone(self.read("t_missing"))

    def test_a_missing_or_unreadable_database_reads_as_nothing(self):
        self.assertIsNone(test_gate.board("t_1", db=self.db.parent / "none.db"))
        self.db.write_text("not a database")
        self.assertIsNone(self.read("t_1"))


if __name__ == "__main__":
    unittest.main()
