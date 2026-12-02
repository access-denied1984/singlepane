#!/usr/bin/env python3
"""`harness hook board-done`, the hook a finished board task fires: start the tick in the background and return at
once. The tick command is replaced by HARNESS_SWEEP in these tests."""
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


PR_SET_CHILD_SUBREAPER = 36
PR_GET_CHILD_SUBREAPER = 37


def _prctl(option, value):
    """Calls prctl(option, value); returns False where the call is unavailable (not Linux, no libc)."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(option, value, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _subreaper():
    """The process's current child-subreaper flag (0 or 1), or None where it cannot be read."""
    try:
        import ctypes
        flag = ctypes.c_int(0)
        libc = ctypes.CDLL(None, use_errno=True)
        return flag.value if libc.prctl(PR_GET_CHILD_SUBREAPER, ctypes.byref(flag), 0, 0, 0) == 0 else None
    except (OSError, AttributeError):
        return None


def _children():
    """Pids whose parent is this process. With the process a child subreaper this is every live descendant whose
    parent has exited, plus the direct children."""
    me, found = os.getpid(), []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                stat = (entry / "stat").read_text()
                if int(stat[stat.rindex(")") + 2:].split()[1]) == me:
                    found.append(int(entry.name))
            except (OSError, ValueError):             # gone meanwhile
                continue
    return found


def _reap(deadline):
    """Waits for every child to exit and reaps it, until none is left or the deadline passes."""
    while time.monotonic() < deadline:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if not pid:
            time.sleep(0.02)
    return False


@contextlib.contextmanager
def scratch_home(wait=15):
    """A temp folder to use as HOME. The board-done hook leaves detached children (the sweep, `hook review-round`) running
    with that HOME. For the length of the block this process is a child subreaper, so every descendant that outlives
    its parent is reparented to it and cannot hide from the cleanup: on exit it waits `wait` seconds for them to finish
    and reaps them, kills what remains, and only then removes the folder."""
    saved = _subreaper()
    if saved is None or not _prctl(PR_SET_CHILD_SUBREAPER, 1):
        raise unittest.SkipTest("prctl(PR_SET_CHILD_SUBREAPER) is unavailable on this platform")
    try:
        with tempfile.TemporaryDirectory() as raw:
            try:
                yield raw
            finally:
                if not _reap(time.monotonic() + wait):
                    while True:
                        stragglers = _children()
                        if not stragglers:
                            break
                        for pid in stragglers:
                            with contextlib.suppress(ProcessLookupError):
                                os.kill(pid, signal.SIGKILL)
                        _reap(time.monotonic() + 5)
    finally:
        _prctl(PR_SET_CHILD_SUBREAPER, saved)


def _detached(code, home, *args):
    """Starts `code` the way the hook starts its children: in its own session, not waited for."""
    return subprocess.Popen([sys.executable, "-c", code, *args], env={**os.environ, "HOME": home},
                            start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


LATE_WRITE = ("import os,sys,time,pathlib;time.sleep(1);d=pathlib.Path(os.environ['HOME'])/'.hermes'/'installs'/'x';"
              "d.mkdir(parents=True);(d/'f').write_text('1');"
              "pathlib.Path(sys.argv[1]).write_text((d/'f').read_text())")
# starts LATE_WRITE's work in a grandchild after a delay, then exits at once: the writer's parent is gone
FORK_AND_EXIT = ("import subprocess,sys,time;time.sleep(0.3);"
                 "subprocess.Popen([sys.executable,'-c',sys.argv[2],sys.argv[1]]);")


class ScratchHome(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.TemporaryDirectory()
        self.addCleanup(self.out.cleanup)
        self.marker = Path(self.out.name) / "done"          # outside the scratch HOME

    def test_a_process_that_is_already_a_subreaper_still_is_afterwards(self):
        self.assertTrue(_prctl(PR_SET_CHILD_SUBREAPER, 1))
        self.addCleanup(_prctl, PR_SET_CHILD_SUBREAPER, 0)
        with scratch_home():
            self.assertEqual(_subreaper(), 1)
        self.assertEqual(_subreaper(), 1)

    def test_nested_contexts_restore_their_own_saved_value(self):
        self.assertEqual(_subreaper(), 0)
        with scratch_home():
            with scratch_home():
                self.assertEqual(_subreaper(), 1)
            self.assertEqual(_subreaper(), 1)
        self.assertEqual(_subreaper(), 0)

    def test_a_detached_child_still_writing_is_finished_before_the_folder_is_removed(self):
        with scratch_home() as raw:
            _detached(LATE_WRITE, raw, str(self.marker))
            self.assertFalse(self.marker.exists())
        self.assertFalse(Path(raw).exists())
        self.assertEqual(self.marker.read_text(), "1")          # the child ran to its end, was not killed

    def test_a_grandchild_forked_while_the_cleanup_waits_is_finished_too(self):
        with scratch_home() as raw:
            _detached(FORK_AND_EXIT, raw, str(self.marker), LATE_WRITE)
        self.assertFalse(Path(raw).exists())
        self.assertEqual(self.marker.read_text(), "1")

    def test_a_child_that_outlasts_the_wait_is_killed(self):
        with scratch_home(wait=0.2) as raw:
            child = _detached("import time;time.sleep(60)", raw)
        self.assertFalse(Path(raw).exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(child.pid, 0)

    def test_a_grandchild_that_outlasts_the_wait_is_killed_after_its_parent(self):
        pidfile = Path(self.out.name) / "pid"
        code = ("import subprocess,sys,time;p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
                "open(sys.argv[1],'w').write(str(p.pid));time.sleep(60)")
        with scratch_home(wait=0.5) as raw:
            _detached(code, raw, str(pidfile))
            for _ in range(100):
                if pidfile.exists() and pidfile.read_text():
                    break
                time.sleep(0.05)
        self.assertFalse(Path(raw).exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)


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
            env = {**os.environ, "HOME": raw, "PYTHONPATH": str(ROOT), "HARNESS_SWEEP": "true",
                   "HARNESS_SWEEP_LOG": str(tmp / "l"), "HARNESS_SWEEP_LOCK": str(tmp / "k")}
            done = subprocess.run([sys.executable, "-m", "singlepane", "hook", "board-done"], input="x" * 2_000_000,
                                  capture_output=True, text=True, env=env, timeout=20)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "{}"), done.stderr[-300:])


if __name__ == "__main__":
    unittest.main()
