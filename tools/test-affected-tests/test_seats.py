"""Queue seats of `tools/test-affected`: capacity, weights, exchange, compatibility."""
import contextlib
import os
import signal
import subprocess
import sys
import time
import unittest
from affected_support import (
    SeatQueueCase,
    TOOL,
    process_alive,
    setUpModule,
)




class SeatConfigValidation(SeatQueueCase):
    """Contract item 1: the former fields queue_capacity, parallel, weight and a wrong queue section — refusal with code 2."""

    def refuses(self, cfg, env=None):
        repo = self.committed_repo()
        result = subprocess.run(
            [sys.executable, str(TOOL), "--config", str(cfg), "--all"],
            cwd=str(repo), capture_output=True, text=True, timeout=30, env=self.clean_env(**(env or {})),
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.read_marks(), [], "a suite started with a wrong queue setting")

    def test_bad_queue_section_is_a_refusal(self):
        for queue in ({"reserve_mib": -1}, {"margin": "0.2"}, {"unmeasured_mib": True}, {"free_below_mib": None},
                      {"capacity": 3}, []):
            with self.subTest(queue=queue):
                self.refuses(self.seat_config("cfg.json", {"a1": {"free": True}}, queue=queue))

    def test_valid_values_run(self):
        repo = self.committed_repo()
        cfg = self.seat_config("cfg.json", {"a1": {"free": True, "weight": 0}, "a2": {"free": True, "weight": 3}},
                               capacity=2, queue={"reserve_mib": 0, "margin": 0.5, "unmeasured_mib": 512,
                                                  "free_below_mib": 64})
        result = self.run_tool(repo, cfg, "--all", timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.has_line(result.stdout, r"^OK\s+a1\b"), result.stdout)
        self.assertTrue(self.has_line(result.stdout, r"^OK\s+a2\b"), result.stdout)


class SeatCapacityAndWeights(SeatQueueCase):
    """Contract items 1-2: the capacity is the machine's GiB of memory minus the reserve, a suite's seats are its peak; the
    sum of seats is within the capacity."""

    def machine_mib(self):
        for line in open("/proc/meminfo", encoding="ascii"):
            if line.startswith("MemTotal:"):
                found = int(line.split()[1]) // 1024
        with contextlib.suppress(OSError, ValueError):
            found = min(found, int(open("/sys/fs/cgroup/memory.max", encoding="ascii").read()) // 2 ** 20)
        return found

    def runs_with_reserve(self, seats_left, together):
        queue = {"reserve_mib": self.machine_mib() - seats_left * 1024 - 512}
        repo, other = self.trees(2)
        cfg_a = self.seat_config("cfg-a.json", {"a1": {}}, queue=queue)
        cfg_b = self.seat_config("cfg-b.json", {"b1": {}}, queue=queue)
        env = self.clean_env(TEST_AFFECTED_CAPACITY="")
        first = self.launch(repo, cfg_a, "--all", env=env)
        self.wait_for_start("a1")
        second = self.launch(other, cfg_b, "--all", env=env)
        self.settle(second, "b1", together)
        self.release("a1", "b1")
        self.done(first)
        out_b = self.done(second)
        return out_b, self.times()

    def test_capacity_is_the_machine_memory_minus_the_reserve_in_whole_gib(self):
        _, times = self.runs_with_reserve(2, together=True)
        self.assertLess(times["b1"][0], times["a1"][1], "capacity of 2 GiB did not admit two suites of a GiB")

    def test_unmeasured_suite_takes_unmeasured_mib(self):
        queue = {"unmeasured_mib": 1500}
        repo, other = self.trees(2)
        cfg_a = self.seat_config("cfg-a.json", {"a1": {}}, 2, queue=queue)
        cfg_b = self.seat_config("cfg-b.json", {"b1": {"weight": 1}}, 2, queue=queue)
        first = self.launch(repo, cfg_a, "--all")
        self.wait_for_start("a1")
        second = self.launch(other, cfg_b, "--all")
        self.settle(second, "b1", together=False)
        self.release("a1", "b1")
        self.done(first)
        self.done(second)

    def test_latest_green_whole_run_gives_the_peak(self):
        repo = self.committed_repo()
        self.seed_peaks(repo, {"a1": 3000}, at=time.time() + 3600)
        self.seed_peaks(repo, {"a1": 900}, at=time.time() + 7200)
        cfg = self.seat_config("cfg.json", {"a1": {"free": True}}, 9)
        plan = self.run_tool(repo, cfg, "--all", "--dry-run")
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        self.assertTrue(self.has_line(plan.stdout, r"^queue: 9 seats of a GiB, suites of the run at once up to 1; "
                                                   r"suite seats: a1 1 \(peak 900 MiB\)$"), plan.stdout)

    def run_with_variable(self, variable, together):
        env = self.clean_env(TEST_AFFECTED_CAPACITY=variable)
        _, _, out_b, times = self.two_runs(None, None, None, together, env=env)
        return out_b, times

    def test_variable_one_makes_runs_wait(self):
        out_b, times = self.run_with_variable("1", together=False)
        self.assertGreaterEqual(times["b1"][0], times["a1"][1])
        self.assertTrue(self.waiting_lines(out_b), out_b)

    def test_weights_two_and_one_fit_capacity_three(self):
        _, _, out_b, times = self.two_runs(3, 2, 1, together=True)
        self.assertLess(times["b1"][0], times["a1"][1], "2+1 is within the capacity of 3, but the suite waited")
        self.assertEqual(self.waiting_lines(out_b), [])

    def test_weights_two_and_two_do_not_fit_capacity_three(self):
        repo, _, out_b, times = self.two_runs(3, 2, 2, together=False)
        self.assertGreaterEqual(times["b1"][0], times["a1"][1])
        self.assertTrue(any(str(repo) in line for line in self.waiting_lines(out_b)), out_b)

    def test_suite_heavier_than_capacity_takes_the_whole_queue(self):
        _, _, out_b, times = self.two_runs(2, 5, 1, together=False)
        self.assertGreaterEqual(times["b1"][0], times["a1"][1])
        self.assertTrue(self.waiting_lines(out_b), out_b)

class ZeroWeightAndSkippedSuites(SeatQueueCase):
    """Contract items 3-4: a suite of weight 0 and one skipped without its variable do not wait for the queue."""

    MISSING = "TEST_AFFECTED_QUEUE_TEST_MISSING_VAR"

    def holder_and_other(self, specs_b, capacity=None, specs_a=None):
        specs_a = specs_a or {"a1": {"weight": 1}}
        holder = next(iter(specs_a))
        repo, other = self.trees(2)
        cfg_a = self.seat_config("cfg-a.json", specs_a, capacity)
        cfg_b = self.seat_config("cfg-b.json", specs_b, capacity)
        first = self.launch(repo, cfg_a, "--all")
        self.wait_for_start(holder)
        second = self.launch(other, cfg_b, "--all")
        out_b = self.done(second)
        self.assertFalse(self.has_mark("end", holder), "the second run ended only after the holder")
        self.release(holder)
        out_a = self.done(first)
        return out_a, out_b, self.times()

    def test_zero_weight_suite_runs_at_once_beside_a_heavy_run(self):
        _, out_b, times = self.holder_and_other({"z1": {"free": True, "weight": 0}})
        self.assertLess(times["z1"][1], times["a1"][1])
        self.assertEqual(self.waiting_lines(out_b), [])
        self.assertTrue(self.has_line(out_b, r"^OK\s+z1\b"), out_b)

    def test_suite_skipped_without_its_variable_does_not_wait(self):
        self.assertNotIn(self.MISSING, os.environ)
        _, out_b, times = self.holder_and_other({"s1": {"free": True, "weight": 1, "needs_env": self.MISSING}})
        self.assertTrue(self.has_line(out_b, rf"^SKIP\s+s1\s+no\s+{self.MISSING}\b"), out_b)
        self.assertEqual(self.waiting_lines(out_b), [])
        self.assertNotIn("s1", times)

class SeatSharing(SeatQueueCase):
    """Contract item 5: with capacity 2 two heavy runs go together, a third waits for the first to be freed."""

    def test_two_runs_overlap_and_the_third_starts_when_the_first_one_ends(self):
        first_tree, second_tree, third_tree = self.trees(3)
        cfg_a = self.seat_config("cfg-a.json", {"a1": {}}, 2)
        cfg_b = self.seat_config("cfg-b.json", {"b1": {}}, 2)
        cfg_c = self.seat_config("cfg-c.json", {"c1": {"free": True}}, 2)
        first = self.launch(first_tree, cfg_a, "--all")
        self.wait_for_start("a1")
        second = self.launch(second_tree, cfg_b, "--all")
        self.wait_for_start("b1")
        third = self.launch(third_tree, cfg_c, "--all")
        self.settle(third, "c1", together=False)
        self.release("a1")
        self.wait_for_start("c1")
        self.assertFalse(self.has_mark("end", "b1"), "the third run waited for the second too")
        self.release("b1")
        out_a = self.done(first)
        out_b = self.done(second)
        out_c = self.done(third)
        times = self.times()
        self.assertLess(times["b1"][0], times["a1"][1], "the suites of two runs did not overlap with capacity 2")
        self.assertEqual(self.waiting_lines(out_a), [])
        self.assertEqual(self.waiting_lines(out_b), [])
        lines = self.waiting_lines(out_c)
        self.assertTrue(lines, out_c)
        self.assertTrue(any(str(first_tree) in line and str(second_tree) in line for line in lines), lines)
        self.assertFalse(any(str(third_tree) in line for line in lines), lines)
        self.assertGreaterEqual(times["c1"][0], times["a1"][1])
        self.assertLess(times["c1"][0] - times["a1"][1], 2.0, "the third run started late after the first ended")

class SeatStatus(SeatQueueCase):
    """Contract item 6: --status names all the trees whose runs hold the queue."""

    def test_status_names_every_holder_in_one_line_and_not_the_waiter(self):
        first_tree, second_tree, third_tree, fourth_tree = self.trees(4)
        cfg_a = self.seat_config("cfg-a.json", {"a1": {}}, 2)
        cfg_b = self.seat_config("cfg-b.json", {"b1": {}}, 2)
        cfg_c = self.seat_config("cfg-c.json", {"c1": {"free": True}}, 2)
        first = self.launch(first_tree, cfg_a, "--all")
        self.wait_for_start("a1")
        second = self.launch(second_tree, cfg_b, "--all")
        self.wait_for_start("b1")
        third = self.launch(third_tree, cfg_c, "--all")
        self.wait_for_waiting(third)
        results = {}
        for label, tree in (("fourth", fourth_tree), ("first", first_tree), ("third", third_tree)):
            started = time.monotonic()
            results[label] = self.run_tool(tree, cfg_a, "--status", timeout=10)
            self.assertLess(time.monotonic() - started, 3.0, "--status waited for the queue")
        self.release("a1", "b1")
        for run in (first, second, third):
            self.done(run)
        for label, result in results.items():
            with self.subTest(status_from=label):
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = self.queue_lines(result.stdout)
                self.assertEqual(len(lines), 1, result.stdout)
                self.assertIn(str(first_tree), lines[0])
                self.assertIn(str(second_tree), lines[0])
        self.assertNotIn(str(third_tree), self.queue_lines(results["fourth"].stdout)[0])

    def test_status_line_is_gone_after_all_holders_finish(self):
        first_tree, second_tree = self.trees(2)
        cfg_a = self.seat_config("cfg-a.json", {"a1": {}}, 2)
        cfg_b = self.seat_config("cfg-b.json", {"b1": {}}, 2)
        first = self.launch(first_tree, cfg_a, "--all")
        second = self.launch(second_tree, cfg_b, "--all")
        self.wait_for_start("a1")
        self.wait_for_start("b1")
        self.release("a1", "b1")
        self.done(first)
        self.done(second)
        for tree in (first_tree, second_tree):
            with self.subTest(tree=str(tree)):
                self.assertEqual(self.queue_lines(self.run_tool(tree, cfg_a, "--status").stdout), [])


class SeatKill(SeatQueueCase):
    """Contract item 7: a run killed by SIGKILL releases its seats at once although its suites still live."""

    def test_waiting_run_starts_soon_after_the_holder_is_killed(self):
        holder_tree, waiter_tree = self.trees(2)
        holder, _, survivor_pid = self.survivor_run(holder_tree, "cfg-a.json")
        cfg_b = self.seat_config("cfg-b.json", {"b1": {"free": True}})
        waiter = self.launch(waiter_tree, cfg_b, "--all")
        self.settle(waiter, "b1", together=False)
        killed_at = time.time()
        os.kill(holder.pid, signal.SIGKILL)
        holder.wait()
        self.wait_for_start("b1", timeout=8)
        started = self.times()["b1"][0]
        self.assertLess(started - killed_at, 3.0, "the seats of the killed run were freed late")
        self.assertTrue(process_alive(survivor_pid), "the killed run's suite is no longer alive: the check proves nothing")
        self.assertIsNone(self.times()["a1"][1])
        self.done(waiter)

class SeatsHeldByTheRun(SeatQueueCase):
    """Contract item 8: a run holds seats while its remaining suites need them."""

    def test_other_run_does_not_start_between_heavy_suites_of_one_run(self):
        holder_tree, waiter_tree = self.trees(2)
        names = ["h1", "h2", "h3", "h4"]
        cfg_a = self.seat_config("cfg-a.json", {n: {"weight": 1} for n in names})
        cfg_b = self.seat_config("cfg-b.json", {"b1": {"free": True, "weight": 1}})
        first = self.launch(holder_tree, cfg_a, "--all")
        self.wait_for_start("h1")
        second = self.launch(waiter_tree, cfg_b, "--all")
        self.settle(second, "b1", together=False)
        for done_name, next_name in zip(names, names[1:]):
            self.release(done_name)
            self.wait_for_start(next_name)
            self.assertFalse(self.has_mark("start", "b1"), f"another's suite cut in after {done_name}")
        self.release(names[-1])
        self.done(first)
        out_b = self.done(second)
        times = self.times()
        self.assertGreaterEqual(times["b1"][0], times["h4"][1], "another's suite cut in between the run's suites")
        self.assertTrue(self.waiting_lines(out_b), out_b)

class SeatGrowthAndWaiters(SeatQueueCase):
    """A run needing more seats than it holds and several waiting for the whole queue do not get stuck forever."""

    def assert_apart(self, times, names):
        spans = sorted(times[name] for name in names)
        for (_, end), (start, _) in zip(spans, spans[1:]):
            self.assertGreaterEqual(start, end, times)

    def test_two_runs_growing_from_one_seat_to_two_both_finish(self):
        repo, other = self.trees(2)
        cfg_a = self.seat_config("cfg-a.json", {"a1": {}, "a2": {"free": True, "weight": 2}}, 2)
        cfg_b = self.seat_config("cfg-b.json", {"b1": {}, "b2": {"free": True, "weight": 2}}, 2)
        first = self.launch(repo, cfg_a, "--all")
        second = self.launch(other, cfg_b, "--all")
        self.wait_for_start("a1")
        self.wait_for_start("b1")
        self.release("a1", "b1")
        self.done(first)
        self.done(second)
        times = self.times()
        for whole in ("a2", "b2"):
            others = [name for name in times if name != whole]
            for name in others:
                with self.subTest(whole=whole, other=name):
                    self.assertTrue(times[name][1] <= times[whole][0] or times[name][0] >= times[whole][1], times)

class ParallelRunsOfOneRepo(SeatQueueCase):
    """Runs from different working trees of one repository go together and all reach their result."""

    def test_parallel_light_runs_of_two_worktrees_all_finish(self):
        repo, other = self.trees(2)
        cfg = self.seat_config("cfg.json", {"z": {"suite": {"cmd": [sys.executable, "-c", "pass"]}, "weight": 0}})
        for attempt in range(15):
            runs = [self.launch(tree, cfg, "--all") for tree in (repo, other)]
            for run in runs:
                with self.subTest(attempt=attempt, out=str(run.out_path)):
                    out = self.done(run)
                    self.assertTrue(self.has_line(out, r"^RESULT OK "), out)


if __name__ == "__main__":
    unittest.main()
