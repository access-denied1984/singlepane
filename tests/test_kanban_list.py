"""`harness kanban list` prints one line per run, also for a run that failed before it got a board task."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_harness import cli
from agent_harness.settings import config
from agent_harness.core import kanban_run

PROJECT = config.Project(name="p", repo="/p", key="P", delivery="local")


def run_list(state):
    path = Path(tempfile.mkdtemp()) / "run.json"
    path.write_text(json.dumps(state))
    machine = config.Machine({}, {}, None, {"p": PROJECT})
    out = io.StringIO()
    with mock.patch.object(cli, "state_dir_of", return_value=path.parent), \
            mock.patch.object(kanban_run, "run_files", return_value=[path]), \
            redirect_stdout(out):
        code = cli.run_kanban_command(SimpleNamespace(command="kanban", action="list", json=False, all=False, config=str(path.parent / "machine.toml")), machine)
    return code, out.getvalue()


class KanbanList(unittest.TestCase):
    def test_a_run_with_a_board_task_shows_the_task(self):
        code, out = run_list({"id": "p-1", "phase": "RUNNING", "title": "T", "tasks": ["t_a", "t_b"]})
        self.assertEqual((code, out.split()[:3]), (0, ["p-1", "RUNNING", "t_b"]))

    def test_a_run_with_a_pr_shows_the_pr(self):
        _, out = run_list({"id": "p-1", "phase": "PR_OPEN", "title": "T", "tasks": ["t_a"], "pr": "http://x/pulls/3"})
        self.assertEqual(out.split()[2], "http://x/pulls/3")

    def test_a_run_that_failed_before_the_board_task_is_listed(self):
        code, out = run_list({"id": "p-2", "phase": "PREPARE_FAILED", "title": "T", "tasks": []})
        self.assertEqual((code, out.split()[:2]), (0, ["p-2", "PREPARE_FAILED"]))
        self.assertIn("T", out)


if __name__ == "__main__":
    unittest.main()
