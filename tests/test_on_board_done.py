#!/usr/bin/env python3
"""`harness hook board-done`, the hook a finished board task fires: start the tick in the background and return at
once. The tick command is replaced by HARNESS_SWEEP in these tests."""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@contextlib.contextmanager
def scratch_home():
    """A temp folder to use as HOME. The hook's children (the sweep, `hook review-round`) run with it; every test waits
    for the marker of its own sweep before it leaves the block, and the review-round child reads the board through the
    fake `hermes` of tests/fakes and writes nothing."""
    with tempfile.TemporaryDirectory() as raw:
        yield raw


class OnBoardDone(unittest.TestCase):
    def run_hook(self, tmp, sweep, extra_env=None, home=None):
        env = {**os.environ, "HOME": str(home or tmp), "PYTHONPATH": str(ROOT), "HARNESS_SWEEP": sweep,
               "HARNESS_SWEEP_LOG": str(tmp / "sweep.log"), "HARNESS_SWEEP_LOCK": str(tmp / "sweep.lock"),
               **(extra_env or {})}
        payload = json.dumps({"hook_event_name": "kanban_task_completed", "extra": {"task_id": "t_1"}})
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-m", "singlepane", "hook", "board-done"], input=payload,
                              capture_output=True, text=True, env=env, timeout=20)
        return done, time.monotonic() - started

    def wait_for(self, path, count=None, text="end"):
        for _ in range(80):
            if path.exists() and (path.read_text().count(text) >= count if count else True):
                return True
            time.sleep(0.1)
        return False

    def test_it_starts_the_sweep_and_answers_the_hook_without_waiting_for_it(self):
        with scratch_home() as raw:
            tmp = Path(raw)
            marker = tmp / "ran"
            done, took = self.run_hook(tmp, f"sleep 2; touch {marker}")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout), {})
            self.assertLess(took, 1.5)                    # the sweep (verify can take minutes) is not awaited
            self.assertTrue(self.wait_for(marker.parent / "ran"))

    def wait_for_line(self, path, count=1):
        """True once `path` holds `count` finished lines (a file that exists may still be empty)."""
        for _ in range(80):
            if path.exists() and path.read_text().count("\n") >= count:
                return True
            time.sleep(0.1)
        return False

    def test_the_review_round_child_records_the_recorded_board_answer(self):
        # the detached child asks the board for t_1 (the recorded answer of tests/fixtures/hermes/show.json: one
        # review_requested event) and puts one review_round row into the outbox under its HOME
        with scratch_home() as raw:
            tmp = Path(raw)
            board = tmp / "board"
            board.mkdir()
            shown = json.loads((ROOT / "tests" / "fixtures" / "hermes" / "show.json").read_text())
            shown["task"]["id"] = "t_1"
            (board / "t_1.json").write_text(json.dumps(shown))
            log, marker = tmp / "hermes.log", tmp / "ran"
            done, _ = self.run_hook(tmp, f"touch {marker}", extra_env={
                "FAKE_HERMES_BOARD": str(board), "FAKE_HERMES_LOG": str(log)})
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue(self.wait_for(marker))
            outbox = tmp / ".local" / "state" / "harness" / "outbox.jsonl"
            self.assertTrue(self.wait_for_line(outbox), "the review_round row was not written")
            row = json.loads(outbox.read_text().splitlines()[0])
            self.assertEqual((row["kind"], row["url"]), ("review_round", "board:t_1"))
            self.assertEqual((row["payload"]["task"], row["payload"]["title"], row["payload"]["rounds"]),
                             ("t_1", "Sample card", 1))
            self.assertEqual(json.loads(log.read_text().splitlines()[0]), ["kanban", "show", "t_1", "--json"])

    def test_a_task_the_board_does_not_know_records_nothing(self):
        with scratch_home() as raw:
            tmp = Path(raw)
            log, marker = tmp / "hermes.log", tmp / "ran"
            done, _ = self.run_hook(tmp, f"touch {marker}", extra_env={"FAKE_HERMES_LOG": str(log)})
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue(self.wait_for(marker))
            self.assertTrue(self.wait_for_line(log), "the child never asked the board")   # no outbox row to wait for
            self.assertEqual(json.loads(log.read_text().splitlines()[0]), ["kanban", "show", "t_1", "--json"])
            self.assertFalse((tmp / ".local").exists())

    def test_the_default_job_is_the_tick(self):
        with scratch_home() as raw:
            tmp = Path(raw)
            argv = tmp / "argv"
            from singlepane import cli
            from unittest import mock
            with mock.patch.object(cli, "_sweep_lock_path", return_value=tmp / "l"), \
                    mock.patch.object(cli.subprocess, "Popen") as popen, \
                    mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("HARNESS_SWEEP", None)
                cli.run_board_done()
            self.assertEqual(popen.call_args.args[0][:5], [sys.executable, "-m", "singlepane", "tick", "--lock-fd"])

    def test_the_tick_runs_as_the_machine_not_as_the_worker_that_fired_the_hook(self):
        # a worker's hook carries its profile and the board fence; the tick must act like the timer's
        with scratch_home() as raw:
            tmp = Path(raw)
            seen = tmp / "env"
            self.run_hook(tmp, f"env > {seen}", extra_env={
                "HERMES_HOME": "/w/profiles/codex", "HERMES_KANBAN_TASK": "t_9",
                "HERMES_DELEGATED_CHILD_CONTEXT": "1", "HERMES_KANBAN_DB": "/w/kanban.db"})
            self.assertTrue(self.wait_for(seen))
            time.sleep(0.3)
            names = {line.split("=", 1)[0] for line in seen.read_text().splitlines()}
            self.assertEqual({n for n in names if n.startswith("HERMES_")}, set())

    def test_the_output_goes_to_the_log_after_a_dated_header(self):
        with scratch_home() as raw:
            tmp = Path(raw)
            self.run_hook(tmp, "echo swept")
            self.assertTrue(self.wait_for(tmp / "sweep.log", 1, "swept"))
            lines = (tmp / "sweep.log").read_text().splitlines()
            self.assertTrue(lines[0].startswith("--- 20"), lines)
            self.assertEqual(lines[1], "swept")

    def test_the_default_log_is_in_the_hermes_logs_folder(self):
        with scratch_home() as raw:
            tmp = Path(raw)
            env = {k: v for k, v in os.environ.items() if k != "HARNESS_SWEEP_LOG"}
            done = subprocess.run([sys.executable, "-m", "singlepane", "hook", "board-done"], input="{}",
                                  capture_output=True, text=True, timeout=20,
                                  env={**env, "HOME": raw, "PYTHONPATH": str(ROOT), "HARNESS_SWEEP": "echo hi",
                                       "HARNESS_SWEEP_LOCK": str(tmp / "l")})
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue(self.wait_for(tmp / ".hermes" / "logs" / "harness-sweep.log", 1, "hi"))

    def test_the_projects_node_comes_ahead_on_the_path(self):
        with scratch_home() as raw:
            tmp = Path(raw)
            for version in ("v18.0.0", "v20.1.0", "v9.9.9"):
                (tmp / ".nvm" / "versions" / "node" / version / "bin").mkdir(parents=True)
            seen = tmp / "path"
            self.run_hook(tmp, f"echo $PATH > {seen}")
            self.assertTrue(self.wait_for(seen))
            self.assertTrue(seen.read_text().startswith(str(tmp / ".nvm/versions/node/v20.1.0/bin") + ":"),
                            seen.read_text())

    def test_a_second_hook_while_one_sweep_runs_starts_nothing_and_a_later_one_does(self):
        with scratch_home() as raw:
            tmp = Path(raw)
            log = tmp / "order"
            sweep = f"echo start >> {log}; sleep 1; echo end >> {log}"
            self.run_hook(tmp, sweep)
            self.assertTrue(self.wait_for(log, 1, "start"))
            done, _ = self.run_hook(tmp, sweep)
            self.assertEqual(json.loads(done.stdout), {})
            self.assertTrue(self.wait_for(log, 1, "end"))
            time.sleep(0.3)
            self.assertEqual(log.read_text().split(), ["start", "end"])
            self.run_hook(tmp, sweep)
            self.assertTrue(self.wait_for(log, 2, "end"))
            self.assertEqual(log.read_text().split(), ["start", "end", "start", "end"])

    def test_it_reads_the_hook_payload_to_the_end(self):
        with scratch_home() as raw:
            tmp = Path(raw)
            marker = tmp / "ran"
            env = {**os.environ, "HOME": raw, "PYTHONPATH": str(ROOT), "HARNESS_SWEEP": f"touch {marker}",
                   "HARNESS_SWEEP_LOG": str(tmp / "l"), "HARNESS_SWEEP_LOCK": str(tmp / "k")}
            done = subprocess.run([sys.executable, "-m", "singlepane", "hook", "board-done"], input="x" * 2_000_000,
                                  capture_output=True, text=True, env=env, timeout=20)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "{}"), done.stderr[-300:])
            self.assertTrue(self.wait_for(marker))        # the detached sweep ends before HOME is removed


if __name__ == "__main__":
    unittest.main()
