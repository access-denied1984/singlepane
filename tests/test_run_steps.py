#!/usr/bin/env python3
"""The current step of each live run: `status --json` lists them next to the pools, `status` prints a line each, and
the last board task of a run that no agent works on carries the step as a title prefix."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from singlepane.core import kanban_run, run_steps  # noqa: E402

ENV = {**os.environ, "TZ": "UTC"}


def run_file(state_dir, run_id, *, phase="PR_OPEN", step=None, attempts=(), tasks=("t_1",), card=21, **fields):
    s = {"schema": 2, "id": run_id, "run_id": run_id, "kind": "card", "project": "acme", "card": card,
         "branch": f"feat/{run_id}", "parent_run": None, "pr_number": None, "phase": phase, "step": step,
         "attempts": list(attempts), "tasks": list(tasks), "title": "Make X fast", **fields}
    kanban_run.save(state_dir, s)
    return s


def step(name, since="2026-12-03T10:00:00Z", expect=None):
    return {"name": name, "since": since, "expect": expect}


def attempt(n, role, task="t_1", state="done"):
    return {"attempt": n, "role": role, "board_task": task, "board_run": None, "state": state, "pr_head": None,
            "outcome": None, "started_at": "2026-12-03T09:00:00Z", "ended_at": None}


class Rows(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="run-steps-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def rows(self):
        return run_steps.rows("acme", self.dir)

    def test_each_delivery_step_is_a_row_with_what_it_waits_for(self):
        for run_id, name, expect in (("acme-1", "verify", "the exit code of the project check"),
                                     ("acme-2", "pr_open", "the PR's review and merge"),
                                     ("acme-3", "merge_wait", "approval, green checks and the owner's Yes"),
                                     ("acme-4", "merging", "the forge to show the PR merged")):
            run_file(self.dir, run_id, step=step(name, expect=expect), attempts=[attempt(1, "worker")])
        self.assertEqual({r["run"]: (r["step"], r["expect"]) for r in self.rows()},
                         {"acme-1": ("verify", "the exit code of the project check"),
                          "acme-2": ("pr_open", "the PR's review and merge"),
                          "acme-3": ("merge_wait", "approval, green checks and the owner's Yes"),
                          "acme-4": ("merging", "the forge to show the PR merged")})

    def test_a_row_has_the_run_project_card_since_and_the_last_attempt(self):
        run_file(self.dir, "acme-3", step=step("merge_wait", "2026-12-03T11:30:00Z", "the owner's Yes"),
                 attempts=[attempt(1, "worker"), attempt(2, "reviewer", "t_2", "review")], tasks=["t_1", "t_2"])
        [row] = self.rows()
        self.assertEqual(row, {"run": "acme-3", "project": "acme", "card": 21, "step": "merge_wait",
                               "since": "2026-12-03T11:30:00Z", "expect": "the owner's Yes",
                               "attempt": {"attempt": 2, "role": "reviewer", "state": "review", "board_task": "t_2"}})

    def test_a_run_with_no_attempt_has_a_null_attempt(self):
        run_file(self.dir, "acme-1", step=step("verify"))
        self.assertIsNone(self.rows()[0]["attempt"])

    def test_the_step_is_read_from_the_file_after_a_restart(self):
        s = run_file(self.dir, "acme-1", phase="RUNNING", step=step("agent:worker", expect="the board task's review"))
        kanban_run.write(self.dir, s, step="merging", expect="the merge into master")
        code = ("import sys, json; from singlepane.core import run_steps; "
                "print(json.dumps(run_steps.rows('acme', sys.argv[1])))")
        done = subprocess.run([sys.executable, "-c", code, str(self.dir)], capture_output=True, text=True, cwd=ROOT)
        [row] = json.loads(done.stdout)
        self.assertEqual((row["step"], row["expect"]), ("merging", "the merge into master"))
        self.assertRegex(row["since"], r"^\d{4}-\d\d-\d\dT")

    def test_a_run_that_is_over_is_not_listed(self):
        for phase in ("MERGED", "DECLINED", "SYNCED", "NO_CHANGES", "PREPARE_FAILED"):
            run_file(self.dir, f"acme-{phase}", phase=phase, step=step("run_end"))
        run_file(self.dir, "acme-live", step=step("pr_open"))
        self.assertEqual([r["run"] for r in self.rows()], ["acme-live"])

    def test_a_run_of_the_first_schema_has_no_step_and_is_listed(self):
        kanban_run.save(self.dir, {"id": "acme-old", "number": 5, "phase": "PR_OPEN", "tasks": ["t_9"]})
        [row] = self.rows()
        self.assertEqual((row["run"], row["card"], row["step"], row["since"], row["expect"]),
                         ("acme-old", 5, None, None, None))

    def test_an_unreadable_file_is_skipped_not_fatal(self):
        run_file(self.dir, "acme-1", step=step("verify"))
        (kanban_run.runs_dir(self.dir) / "acme-bad.json").write_text("{not json")
        self.assertEqual([r["run"] for r in self.rows()], ["acme-1"])

    def test_no_runs_dir_is_no_rows(self):
        self.assertEqual(self.rows(), [])

    def test_a_line_names_the_run_the_step_and_what_it_waits_for(self):
        run_file(self.dir, "acme-3", step=step("merge_wait", "2026-12-03T11:30:00Z", "the owner's Yes"),
                 attempts=[attempt(2, "reviewer", "t_2", "review")])
        [line] = [run_steps.line(r) for r in self.rows()]
        for part in ("acme-3", "merge_wait", "12-03 11:30", "the owner's Yes", "#21"):
            self.assertIn(part, line)


class Title(unittest.TestCase):
    def test_a_step_with_no_agent_prefixes_the_title(self):
        self.assertEqual(run_steps.titled("SP-21 Make X fast", "merge_wait"), "[merge_wait] SP-21 Make X fast")

    def test_the_prefix_is_replaced_by_the_next_step(self):
        self.assertEqual(run_steps.titled("[verify] SP-21 Make X fast", "pr_open"), "[pr_open] SP-21 Make X fast")

    def test_an_agent_step_removes_the_prefix(self):
        self.assertEqual(run_steps.titled("[merge_wait] SP-21 Make X fast", "agent:worker"), "SP-21 Make X fast")

    def test_no_step_and_the_end_of_the_run_leave_no_prefix(self):
        self.assertEqual(run_steps.titled("[merging] SP-21 x", None), "SP-21 x")
        self.assertEqual(run_steps.titled("[merging] SP-21 x", "run_end"), "SP-21 x")

    def test_a_title_with_brackets_of_its_own_keeps_them(self):
        self.assertEqual(run_steps.titled("[RFC] SP-21 x", "verify"), "[verify] [RFC] SP-21 x")
        self.assertEqual(run_steps.titled("[RFC] SP-21 x", "agent:worker"), "[RFC] SP-21 x")


FAKE_HERMES = r'''
import json, os, sys
board = os.environ["FAKE_BOARD"]
tasks = json.load(open(board))
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if args[:2] == ["kanban", "show"]:
    print(json.dumps({"task": tasks[args[2]], "runs": [], "events": []}))
elif args[:2] == ["kanban", "edit"]:
    assert args[3] == "--title", args
    tasks[args[2]]["title"] = args[4]
    json.dump(tasks, open(board, "w"))
'''


class Sync(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="run-steps-sync-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        hermes = self.dir / "hermes"
        hermes.write_text(f"#!{sys.executable}\n{FAKE_HERMES}")
        hermes.chmod(hermes.stat().st_mode | stat.S_IEXEC)
        self.board, self.log = self.dir / "board.json", self.dir / "log"
        self.board.write_text(json.dumps({"t_1": {"id": "t_1", "status": "done", "title": "SP-21 Make X fast"}}))
        self.state = self.dir / "state"
        old = {k: os.environ.get(k) for k in ("HARNESS_HERMES", "FAKE_BOARD", "FAKE_LOG")}
        os.environ.update(HARNESS_HERMES=str(hermes), FAKE_BOARD=str(self.board), FAKE_LOG=str(self.log))
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])

    def title(self):
        return json.loads(self.board.read_text())["t_1"]["title"]

    def edits(self):
        return [json.loads(line) for line in self.log.read_text().splitlines() if '"edit"' in line] \
            if self.log.exists() else []

    def test_the_last_board_task_gets_the_step_and_loses_it_when_an_agent_starts(self):
        s = run_file(self.state, "acme-1", step=step("merge_wait"))
        run_steps.sync_title(self.state, s)
        self.assertEqual(self.title(), "[merge_wait] SP-21 Make X fast")
        kanban_run.write(self.state, s, step="agent:reviewer", expect="the board task's review")
        run_steps.sync_title(self.state, s)
        self.assertEqual(self.title(), "SP-21 Make X fast")

    def test_a_step_already_shown_costs_no_board_call(self):
        s = run_file(self.state, "acme-1", step=step("merge_wait"))
        run_steps.sync_title(self.state, s)
        calls = self.log.read_text()
        run_steps.sync_title(self.state, kanban_run.load(self.state, "acme-1"))
        self.assertEqual(self.log.read_text(), calls)

    def test_a_title_that_already_is_right_is_not_edited(self):
        self.board.write_text(json.dumps({"t_1": {"id": "t_1", "status": "done",
                                                  "title": "[verify] SP-21 Make X fast"}}))
        s = run_file(self.state, "acme-1", step=step("verify"))
        run_steps.sync_title(self.state, s)
        self.assertEqual(self.edits(), [])

    def test_the_next_step_replaces_the_prefix(self):
        s = run_file(self.state, "acme-1", step=step("verify"))
        run_steps.sync_title(self.state, s)
        kanban_run.write(self.state, s, step="pr_open", expect="the PR's review and merge")
        run_steps.sync_title(self.state, s)
        self.assertEqual(self.title(), "[pr_open] SP-21 Make X fast")

    def test_a_run_that_is_over_loses_the_prefix(self):
        s = run_file(self.state, "acme-1", step=step("merging"))
        run_steps.sync_title(self.state, s)
        kanban_run.write(self.state, s, phase="MERGED", step="run_end")
        run_steps.sync_title(self.state, s)
        self.assertEqual(self.title(), "SP-21 Make X fast")

    def test_a_task_an_agent_holds_is_never_prefixed(self):
        self.board.write_text(json.dumps({"t_1": {"id": "t_1", "status": "running", "title": "SP-21 Make X fast"}}))
        s = run_file(self.state, "acme-1", step=step("verify"))
        run_steps.sync_title(self.state, s)
        self.assertEqual(self.title(), "SP-21 Make X fast")

    def test_an_unreachable_board_changes_nothing_and_is_tried_again(self):
        os.environ["HARNESS_HERMES"] = "/nonexistent/hermes"
        s = run_file(self.state, "acme-1", step=step("verify"))
        run_steps.sync_title(self.state, s)
        self.assertNotIn("titled", kanban_run.load(self.state, "acme-1"))

    def test_a_run_with_no_board_task_is_left_alone(self):
        s = run_file(self.state, "acme-1", step=step("verify"), tasks=[])
        run_steps.sync_title(self.state, s)
        self.assertFalse(self.log.exists())


class Status(unittest.TestCase):
    """`singlepane status --json` / `status` in a fresh process over a project with runs on disk."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="run-steps-status-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        repo = self.dir / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=ENV)
        self.state = kanban_run.state_dir_of(repo)
        claude = self.dir / "claude"
        claude.write_text(f"#!{sys.executable}\nimport json\nprint(json.dumps({{'num_turns': 0, 'result': "
                          "'Current session: 5% used\\nCurrent week (all models): 50% used\\n'}))\n")
        claude.chmod(claude.stat().st_mode | stat.S_IEXEC)
        self.config = self.dir / "machine.toml"
        self.config.write_text(f'''
[pools.claude-work]
client = "claude"
binary = "{claude}"
env = {{ CLAUDE_CONFIG_DIR = "{self.dir / 'work'}" }}

[projects.acme]
repo = "{repo}"
key = "AC"
''')

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "singlepane", "--config", str(self.config), *args],
                              capture_output=True, text=True, timeout=60, cwd=ROOT)

    def test_json_has_the_pools_and_the_runs(self):
        run_file(self.state, "acme-3", step=step("merge_wait", expect="the owner's Yes"),
                 attempts=[attempt(1, "worker")])
        done = self.cli("status", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)
        self.assertEqual([p["pool"] for p in out["pools"]], ["claude-work"])
        self.assertIn("open", out["pools"][0])
        [row] = out["runs"]
        self.assertEqual((row["run"], row["project"], row["card"], row["step"], row["expect"]),
                         ("acme-3", "acme", 21, "merge_wait", "the owner's Yes"))
        self.assertEqual(row["attempt"]["role"], "worker")

    def test_json_without_runs_has_an_empty_list(self):
        self.assertEqual(json.loads(self.cli("status", "--json").stdout)["runs"], [])

    def test_the_table_has_a_line_per_live_run(self):
        run_file(self.state, "acme-3", step=step("merge_wait", expect="the owner's Yes"))
        run_file(self.state, "acme-4", step=step("verify", expect="the exit code"), card=22)
        run_file(self.state, "acme-5", phase="MERGED", step=step("run_end"), card=23)
        done = self.cli("status")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = [line for line in done.stdout.splitlines() if line.startswith("acme/")]
        self.assertEqual(len(lines), 2, done.stdout)
        self.assertIn("merge_wait", lines[0])
        self.assertIn("verify", lines[1])


if __name__ == "__main__":
    unittest.main()
