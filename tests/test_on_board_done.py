#!/usr/bin/env python3
"""The shell hook a finished board task fires: start the delivery sweep in the background and return at once."""
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "on-board-done.sh"


class OnBoardDone(unittest.TestCase):
    def run_hook(self, tmp, sweep):
        env = {**os.environ, "HARNESS_SWEEP": sweep, "HARNESS_SWEEP_LOG": str(tmp / "sweep.log"),
               "HARNESS_SWEEP_LOCK": str(tmp / "sweep.lock")}
        payload = json.dumps({"hook_event_name": "kanban_task_completed", "extra": {"task_id": "t_1"}})
        started = time.monotonic()
        done = subprocess.run(["bash", str(SCRIPT)], input=payload, capture_output=True, text=True, env=env,
                              timeout=20)
        return done, time.monotonic() - started

    def test_it_starts_the_sweep_and_answers_the_hook_without_waiting_for_it(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            marker = tmp / "ran"
            done, took = self.run_hook(tmp, f"sleep 2; touch {marker}")
            self.assertEqual(done.returncode, 0)
            self.assertEqual(json.loads(done.stdout), {})
            self.assertLess(took, 1.5)                    # the sweep (verify can take minutes) is not awaited
            for _ in range(50):
                if marker.exists():
                    break
                time.sleep(0.1)
            self.assertTrue(marker.exists())

    def test_the_tick_runs_as_the_machine_not_as_the_worker_that_fired_the_hook(self):
        # a worker's hook carries its profile and the board fence; the tick must act like the timer's
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            seen = tmp / "env"
            os.environ.update(HERMES_HOME="/w/profiles/codex", HERMES_KANBAN_TASK="t_9",
                              HERMES_DELEGATED_CHILD_CONTEXT="1", HERMES_KANBAN_DB="/w/kanban.db")
            try:
                self.run_hook(tmp, f"env > {seen}")
            finally:
                for name in ("HERMES_HOME", "HERMES_KANBAN_TASK", "HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_DB"):
                    os.environ.pop(name, None)
            for _ in range(50):
                if seen.exists() and seen.read_text():
                    break
                time.sleep(0.1)
            names = {line.split("=", 1)[0] for line in seen.read_text().splitlines()}
            self.assertEqual({n for n in names if n.startswith("HERMES_")}, set())

    def test_two_sweeps_never_run_at_once(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            log = tmp / "order"
            sweep = f"echo start >> {log}; sleep 1; echo end >> {log}"
            self.run_hook(tmp, sweep)
            self.run_hook(tmp, sweep)
            for _ in range(60):
                if log.exists() and log.read_text().count("end") == 2:
                    break
                time.sleep(0.1)
            self.assertEqual(log.read_text().split(), ["start", "end", "start", "end"])


if __name__ == "__main__":
    unittest.main()
