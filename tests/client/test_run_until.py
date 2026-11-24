#!/usr/bin/env python3
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent.parent / "agent_harness" / "client" / "run_until.py"


def run(*args, timeout=30):
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, timeout=timeout)


def py(code):
    return [sys.executable, "-c", code]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with open("/proc/%d/stat" % pid, "rb") as handle:
        stat = handle.read()
    return stat[stat.rindex(b")") + 2:].split()[0] != b"Z"


def wait_dead(pid, within=5):
    end = time.monotonic() + within
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


SPAWN = """
import os, subprocess, sys, time
group = subprocess.Popen(["sleep", "300"])
session = subprocess.Popen(["sleep", "300"], start_new_session=True)
with open(sys.argv[1], "w") as handle:
    handle.write("%d %d" % (group.pid, session.pid))
print("spawned", flush=True)
print(sys.argv[2], flush=True)
time.sleep(300)
"""


class Outcomes(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.pids = os.path.join(self.dir.name, "pids")

    def spawned(self):
        with open(self.pids) as handle:
            pids = [int(part) for part in handle.read().split()]
        self.addCleanup(lambda: [os.kill(pid, signal.SIGKILL) for pid in pids if alive(pid)])
        return pids

    def assert_all_dead(self):
        for pid in self.spawned():
            self.assertTrue(wait_dead(pid), "descendant %d outlived the stop" % pid)

    def test_command_exit_passes_its_code(self):
        done = run("--", *py("print('x'); raise SystemExit(7)"))
        self.assertEqual(done.returncode, 7)
        self.assertEqual(done.stdout.splitlines()[-1], "run-until: exited: command exit code 7")

    def test_fail_line_stops_command_and_its_descendants(self):
        started = time.monotonic()
        done = run("--fail", r"^FAIL ", "--", *py(SPAWN), self.pids, "FAIL suite-x")
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(done.returncode, 122)
        self.assertIn("FAIL suite-x", done.stdout)
        self.assertEqual(done.stdout.splitlines()[-1],
                         "run-until: fail: line \"FAIL suite-x\" matched --fail ^FAIL ")
        self.assert_all_dead()

    def test_ok_line_stops_command_with_zero(self):
        done = run("--ok", "READY", "--", *py(SPAWN), self.pids, "READY now")
        self.assertEqual(done.returncode, 0)
        self.assertTrue(done.stdout.splitlines()[-1].startswith("run-until: ok: line \"READY now\""))
        self.assert_all_dead()

    def test_silence_names_last_line(self):
        done = run("--silence", "0.5", "--", *py(SPAWN), self.pids, "last words")
        self.assertEqual(done.returncode, 123)
        self.assertEqual(done.stdout.splitlines()[-1],
                         "run-until: silence: hung after line \"last words\", no output for more than 0.5 s")
        self.assert_all_dead()

    def test_deadline_stops_chatty_command(self):
        code = "import time\nwhile True:\n    print('tick', flush=True); time.sleep(0.1)\n"
        started = time.monotonic()
        done = run("--deadline", "1", "--silence", "5", "--", *py(code))
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(done.returncode, 124)
        self.assertEqual(done.stdout.splitlines()[-1], "run-until: deadline: exceeded 1 s")

    def test_own_sigterm_stops_command_tree(self):
        wrapper = subprocess.Popen([sys.executable, str(TOOL), "--", *py(SPAWN), self.pids, "up"],
                                   stdout=subprocess.PIPE, text=True)
        self.addCleanup(wrapper.kill)
        assert wrapper.stdout is not None
        self.assertEqual(wrapper.stdout.readline().strip(), "spawned")
        wrapper.send_signal(signal.SIGTERM)
        out, _ = wrapper.communicate(timeout=20)
        self.assertEqual(wrapper.returncode, 128 + signal.SIGTERM)
        self.assertEqual(out.splitlines()[-1], "run-until: interrupted: signal %d" % signal.SIGTERM)
        self.assert_all_dead()

    def test_deadline_kills_a_command_that_ignores_sigterm(self):
        code = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(300)\n"
        started = time.monotonic()
        done = run("--deadline", "1", "--", *py(code))
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(done.returncode, 124)

    def test_missing_command_is_127(self):
        done = run("--", os.path.join(self.dir.name, "nope"))
        self.assertEqual(done.returncode, 127)
        self.assertTrue(done.stdout.splitlines()[-1].startswith("run-until: did not start: "))

    def test_bad_call_is_2(self):
        self.assertEqual(run("--fail", "(", "--", "true").returncode, 2)
        self.assertEqual(run("--silence", "0", "--", "true").returncode, 2)
        self.assertEqual(run("--").returncode, 2)
        self.assertEqual(run("--dead", "1", "--", "true").returncode, 2)


if __name__ == "__main__":
    unittest.main()
