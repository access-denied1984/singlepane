"""Parallel run of `tools/test-affected` suites: order, red suites, stopping."""
import json
import re
import signal
import sys
import time
import unittest
from affected_support import (
    IGNORES_SIGTERM,
    MARK_SCRIPT,
    SeatQueueCase,
    load_planner,
    process_alive,
    setUpModule,
)


PID_MARK_SCRIPT = (
    "import os, sys, time\n"
    "marks, name, pids = sys.argv[1:4]\n"
    "with open(os.path.join(pids, name), 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "with open(marks, 'a') as f:\n"
    "    f.write('start ' + name + ' ' + repr(time.time()) + '\\n')\n"
    "time.sleep(60)\n"
)


class ParallelSuites(SeatQueueCase):
    """The suites of one run go at once up to parallel; a common resource of shares — one after another."""

    def suite(self, name, shares=None, **extra):
        suite = self.marker_suite(name)
        if shares is not None:
            suite["shares"] = shares
        suite.update(extra)
        return {"suite": suite}

    def config(self, specs, **top):
        top.setdefault("shared", {"db": "common DB", "build": "common build directory"})
        top.setdefault("capacity", 4)
        return self.seat_config("cfg.json", specs, **top)

    def overlap(self, first, second):
        times = self.times()
        return times[second][0] < times[first][1]

    def test_independent_suites_run_at_the_same_time(self):
        cfg = self.config({"a1": self.suite("a1"), "a2": self.suite("a2")}, parallel=2)
        proc = self.launch(self.committed_repo(), cfg, "--all")
        self.wait_for_start("a1")
        self.wait_for_start("a2")
        self.release("a1", "a2")
        out = self.done(proc)
        self.assertTrue(self.has_line(out, r"^OK\s+a1\b"), out)
        self.assertTrue(self.has_line(out, r"^OK\s+a2\b"), out)
        self.assertTrue(self.has_line(out, r"^RESULT OK "), out)

    def test_parallel_one_runs_suites_one_after_another(self):
        cfg = self.config({"a1": self.suite("a1"), "a2": self.suite("a2")}, parallel=1)
        proc = self.launch(self.committed_repo(), cfg, "--all")
        self.wait_for_start("a1")
        time.sleep(self.QUIET)
        self.assertFalse(self.has_mark("start", "a2"), "with parallel 1 the second suite started next to the first")
        self.release("a1", "a2")
        self.done(proc)
        self.assertFalse(self.overlap("a1", "a2"))

    def test_suites_sharing_a_resource_wait_for_each_other_while_others_go_on(self):
        cfg = self.config({"a1": self.suite("a1", ["db"]), "a2": self.suite("a2", ["build", "db"]),
                           "a3": self.suite("a3", ["build"])}, parallel=3)
        proc = self.launch(self.committed_repo(), cfg, "--all")
        self.wait_for_start("a1")
        self.wait_for_start("a3")
        time.sleep(self.QUIET)
        self.assertFalse(self.has_mark("start", "a2"), "a suite with a common resource started next to its holder")
        self.release("a1", "a3")
        self.wait_for_start("a2")
        self.release("a2")
        self.done(proc)
        times = self.times()
        self.assertGreaterEqual(times["a2"][0], max(times["a1"][1], times["a3"][1]))

    def test_no_more_than_parallel_suites_at_once(self):
        cfg = self.config({name: self.suite(name) for name in ("a1", "a2", "a3")}, parallel=2)
        proc = self.launch(self.committed_repo(), cfg, "--all")
        self.wait_for_start("a1")
        self.wait_for_start("a2")
        time.sleep(self.QUIET)
        self.assertFalse(self.has_mark("start", "a3"))
        self.release("a2")
        self.wait_for_start("a3")
        self.release("a1", "a3")
        self.done(proc)

    def test_failure_of_one_suite_reddens_the_verdict_and_the_others_finish(self):
        bad = {"suite": {"cmd": [sys.executable, "-c", "import sys; sys.exit(3)"]}}
        cfg = self.config({"a1": self.suite("a1"), "bad": bad}, parallel=2)
        repo = self.committed_repo()
        proc = self.launch(repo, cfg, "--all")
        self.wait_for_start("a1")
        time.sleep(self.QUIET)
        self.release("a1")
        out = self.finish(proc)
        self.assertEqual(proc.returncode, 1, out)
        self.assertTrue(self.has_line(out, r"^FAIL\s+bad\s+exit 3"), out)
        self.assertTrue(self.has_line(out, r"^OK\s+a1\b"), out)
        status = self.run_tool(repo, cfg, "--status").stdout
        self.assertTrue(self.has_line(status, r"^FAIL\s+bad\b"), status)
        self.assertTrue(self.has_line(status, r"^OK\s+a1\b"), status)
        self.assertTrue(self.has_line(status, r"^RESULT FAIL "), status)

    def test_results_of_parallel_suites_are_taken_by_the_next_run(self):
        self.release("a1", "a2")
        cfg = self.config({"a1": self.suite("a1"), "a2": self.suite("a2")}, parallel=2)
        repo = self.committed_repo()
        self.done(self.launch(repo, cfg, "--all"))
        out = self.done(self.launch(repo, cfg, "--all"))
        self.assertTrue(self.has_line(out, r"^OK\s+a1\b.*; taken from run "), out)
        self.assertTrue(self.has_line(out, r"^OK\s+a2\b.*; taken from run "), out)

    def test_prepare_step_needed_by_two_parallel_suites_runs_once(self):
        count = self.tmp / "prepared"
        step = {"cmd": [sys.executable, "-c",
                        "import sys, time; time.sleep(0.5); open(sys.argv[1], 'a').write('x')", str(count)]}
        self.release("a1", "a2")
        cfg = self.config({"a1": self.suite("a1", prepare=["dep"]), "a2": self.suite("a2", prepare=["dep"])},
                          parallel=2, prepare={"dep": step})
        out = self.done(self.launch(self.committed_repo(), cfg, "--all"))
        self.assertEqual(count.read_text(), "x")
        self.assertEqual(len([line for line in out.splitlines() if line.startswith("preparation dep:")]), 1, out)
        self.assertTrue(self.has_line(out, r"^OK\s+a1\b"), out)
        self.assertTrue(self.has_line(out, r"^OK\s+a2\b"), out)

    def test_sigterm_stops_every_running_suite_and_the_waiting_prepare(self):
        pids = self.tmp / "pids"
        pids.mkdir()

        def held(name, **extra):
            return {"suite": dict({"cmd": [sys.executable, "-c", PID_MARK_SCRIPT, str(self.marks), name, str(pids)]},
                                  **extra)}
        step = {"cmd": [sys.executable, "-c", MARK_SCRIPT, str(self.marks), "dep", str(self.gates)]}
        cfg = self.config({"a1": held("a1"), "a2": held("a2"), "p1": held("p1", prepare=["dep"]),
                           "p2": held("p2", prepare=["dep"])}, parallel=4, prepare={"dep": step})
        repo = self.committed_repo()
        proc = self.launch(repo, cfg, "--all")
        self.wait_for_start("a1")
        self.wait_for_start("a2")
        self.wait_for_start("dep")
        started = [int((pids / name).read_text()) for name in ("a1", "a2")]
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM, proc.err_path.read_text())
        for pid in started:
            self.wait_until(lambda: not process_alive(pid), f"suite {pid} alive after SIGTERM", timeout=5)
        self.release("dep")
        time.sleep(self.QUIET)
        self.assertFalse(self.has_mark("start", "p1"))
        self.assertFalse(self.has_mark("start", "p2"))
        self.assertEqual([p for p in (self.tmp / "repo-0").parent.glob("repo-*/.worktrees/.test-affected/*-*")
                          if p.is_dir()], [])


class RedSuitesRunToTheEnd(SeatQueueCase):
    """--range runs to the end even with a red suite; a suite red on this code goes first; a fall before the tests is not
    recorded as a result."""

    def failing(self, name, output=""):
        script = ("import sys\nopen(%r, 'a').write('start %s 0\\n')\nsys.stdout.write(%r)\nraise SystemExit(1)"
                  % (str(self.marks), name, output))
        return {"suite": {"cmd": [sys.executable, "-c", script]}}

    def runs_of(self, name):
        return sum(1 for kind, mark, _ in self.read_marks() if kind == "start" and mark == name)

    def test_red_suite_does_not_stop_the_others(self):
        cfg = self.config_of({"bad": self.failing("bad", "FAIL: test_x (m.Case)\n"),
                              "a2": {"suite": self.marker_suite("a2"), "free": True}}, parallel=1)
        proc = self.launch(self.committed_repo(), cfg)
        out = self.finish(proc, timeout=30)
        self.assertEqual(proc.returncode, 1, out)
        self.assertTrue(self.has_line(out, r"^FAIL\s+bad\b"), out)
        self.assertTrue(self.has_line(out, r"^OK\s+a2\b"), out)
        self.assertTrue(self.has_line(out, r"^RESULT FAIL "), out)
        self.assertNotIn("stopped at the first red suite", out)

    def test_known_red_suite_goes_first_and_greens_are_taken_ready(self):
        repo = self.committed_repo()
        first = self.config_of({"a1": {"suite": self.marker_suite("a1"), "free": True},
                                "bad": self.failing("bad", "FAIL: test_x (m.Case)\n")}, parallel=1)
        self.finish(self.launch(repo, first), timeout=30)
        proc = self.launch(repo, first)
        out = self.finish(proc, timeout=30)
        self.assertEqual(proc.returncode, 1, out)
        lines = [line.split()[1] for line in out.splitlines() if re.match(r"^(OK|FAIL)\s", line)]
        self.assertEqual(lines, ["bad", "a1"], out)
        self.assertEqual(self.runs_of("a1"), 1, "a green suite was rerun, not taken ready")

    def test_named_failure_is_recorded(self):
        repo = self.committed_repo()
        cfg = self.config_of({"bad": self.failing("bad", "FAIL: test_x (m.Case)\n")})
        self.finish(self.launch(repo, cfg), timeout=30)
        out = self.finish(self.launch(repo, cfg), timeout=30)
        self.assertIn("taken from run", out)
        self.assertEqual(self.runs_of("bad"), 1)

    def config_of(self, specs, **top):
        top.setdefault("capacity", 4)
        return self.seat_config("cfg.json", specs, **top)


SLEEP_MARK_SCRIPT = (
    "import sys, time\n"
    "marks, name, seconds = sys.argv[1:4]\n"
    "with open(marks, 'a') as f:\n"
    "    f.write('start ' + name + ' ' + repr(time.time()) + '\\n')\n"
    "time.sleep(float(seconds))\n"
)


class MeasuredOrder(SeatQueueCase):
    """Suites go from fast to slow by the measurements of past results; unmeasured ones after, in the order of order."""

    def sleeper(self, name, seconds):
        return {"suite": {"cmd": [sys.executable, "-c", SLEEP_MARK_SCRIPT, str(self.marks), name, str(seconds)]}}

    def starts(self):
        return [name for kind, name, _ in self.read_marks() if kind == "start"]

    def test_measured_suites_go_fastest_first_and_unmeasured_last(self):
        repo = self.committed_repo()
        measured = self.seat_config("cfg.json", {"slow": self.sleeper("slow", 1.5), "fast": self.sleeper("fast", 0)})
        first = self.run_tool(repo, measured, "--all", timeout=60)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(self.starts(), ["slow", "fast"])
        self.reset_marks()
        cfg = self.seat_config("cfg2.json", {"new": self.sleeper("new", 0), "slow": self.sleeper("slow", 1.5),
                                             "fast": self.sleeper("fast", 0)})
        again = self.run_tool(repo, cfg, "--all", "--rerun", timeout=60)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(self.starts(), ["fast", "slow", "new"])

class ExpectedWallTime(unittest.TestCase):
    """The expected time of a run is how the queue lays out the suites, a suite's measurement is the median of its last runs."""

    def setUp(self):
        self.planner = load_planner()

    def wall(self, seconds, seats, capacity=10, width=8, shares=None, gates=()):
        suites = {name: ({"shares": shares[name]} if shares and name in shares else {}) for name in seconds}
        config = {"suites": suites, "shared": {"db": {}}, "gates": list(gates)}
        return self.planner.wall_seconds(config, list(seconds), seconds, {n: (k, None) for n, k in seats.items()},
                                         capacity, width)

    def test_parallel_when_places_allow(self):
        self.assertEqual(self.wall({"a": 100, "b": 40}, {"a": 4, "b": 4}), 100)

    def test_suite_waiting_for_shared_resource_is_overtaken(self):
        self.assertEqual(self.wall({"a": 100, "b": 40, "c": 30}, {"a": 1, "b": 1, "c": 1},
                                   shares={"a": ["db"], "b": ["db"]}), 140)

    def test_measure_is_median_of_latest_runs(self):
        planner = self.planner
        runs = [(at, {"suite": "s", "ok": True, "seconds": sec, "at": at})
                for at, sec in enumerate([1000, 1000, 1000, 10, 20, 30, 40, 50], start=int(time.time()) - 100)]
        setattr(planner, "stored_results", lambda root: [("r%d" % i, record) for i, (_, record) in enumerate(runs)])
        self.assertEqual(planner.measured("/nowhere"), {"s": 30})


class ParallelStops(SeatQueueCase):
    """Stopping and waiting for another's result with suites in threads."""

    suite = ParallelSuites.suite
    config = ParallelSuites.config

    def test_second_sigterm_during_the_stop_still_kills_a_suite_that_ignores_sigterm(self):
        info = self.tmp / "stubborn.json"
        stubborn = {"suite": {"cmd": [sys.executable, "-c", IGNORES_SIGTERM, str(info)]}}
        cfg = self.config({"a1": self.suite("a1"), "stub": stubborn}, parallel=2)
        proc = self.launch(self.committed_repo(), cfg, "--all")
        self.wait_for_start("a1")
        self.wait_until(info.exists, "the stubborn suite did not start")
        time.sleep(0.2)
        pid = json.loads(info.read_text())["pid"]
        self.addCleanup(self.kill_pid, pid)
        proc.send_signal(signal.SIGTERM)
        time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM, proc.err_path.read_text())
        self.wait_until(lambda: not process_alive(pid), "the stubborn suite survived the stop", timeout=5)

if __name__ == "__main__":
    unittest.main()
