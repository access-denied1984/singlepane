"""Memory peak and cores of `tools/test-affected` suites."""
import re
import sys
import unittest
from pathlib import Path
from affected_support import (
    NO_PEAK_NOTE,
    PeakCase,
    setUpModule,
    systemd_scope_available,
)


class SuitePeakInRow(PeakCase):
    """Contract item 1: a suite line ends its time part with ", peak N MiB", N — memory.peak of its cgroup."""

    def test_ok_row_of_a_suite_holding_memory_reports_at_least_that_peak(self):
        self.need_systemd()
        repo, base, head = self.committed_repo(self.config({"big": self.holding(200)}))
        result = self.invoke(repo, "--all")
        self.assertEqual(result.returncode, 0, result.stdout)
        peak = self.peak_row(result.stdout, "big")
        self.assertGreaterEqual(peak, 200, result.stdout)
        self.assertLess(peak, 200 + 120, result.stdout)
        self.assertEqual(self.last_line(result.stdout), f"RESULT OK {head[:12]}")
        self.assertEqual(self.notes(result.stdout), [])

    def test_fail_row_of_a_suite_holding_memory_reports_code_and_peak(self):
        self.need_systemd()
        repo, base, head = self.committed_repo(self.config({"big": self.holding(160, code=3)}))
        result = self.invoke(repo, "--all")
        self.assertEqual(result.returncode, 1, result.stdout)
        code, peak, line = self.peak_fail_row(result.stdout, "big")
        self.assertEqual(code, 3, line)
        self.assertGreaterEqual(peak, 160, line)
        self.assertLess(peak, 160 + 120, line)
        journal = re.search(r"; log (/\S+?); ", line)
        assert journal, line
        self.assertTrue(Path(journal.group(1)).is_file(), line)
        self.assertEqual(self.last_line(result.stdout), f"RESULT FAIL {head[:12]}")

    def test_peak_of_a_suite_is_in_the_status_with_the_same_number(self):
        self.need_systemd()
        suites = {"big": self.holding(200), "red": self.holding(90, code=3)}
        repo, base, head = self.committed_repo(self.config(suites))
        result = self.invoke(repo, "--all")
        self.assertEqual(result.returncode, 1, result.stdout)
        status = self.invoke(repo, "--status")
        self.assertEqual(status.returncode, 0, status.stdout)
        ok_peak = self.peak_row(status.stdout, "big")
        self.assertEqual(ok_peak, self.peak_row(result.stdout, "big"))
        self.assertGreaterEqual(ok_peak, 200, status.stdout)
        code, fail_peak, line = self.peak_fail_row(status.stdout, "red")
        self.assertEqual(code, 3, line)
        self.assertEqual(fail_peak, self.peak_fail_row(result.stdout, "red")[1])
        self.assertGreaterEqual(fail_peak, 90, line)

class TakenVerdictCarriesPeak(PeakCase):
    """Contract item 4: a result from another run carries the peak of that run."""

    def test_taken_green_verdict_carries_the_peak_of_the_original_run(self):
        self.need_systemd()
        runs = self.sync / "runs.txt"
        repo, base, head = self.committed_repo(self.config({"big": self.holding(200, runs=runs)}))
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 0, one.stdout)
        original = self.peak_row(one.stdout, "big")
        self.assertGreaterEqual(original, 200, one.stdout)
        two = self.invoke(repo, "--all")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(len(runs.read_text().splitlines()), 1, "the suite was rerun")
        line = self.row(two.stdout, "big")
        self.assertIn("; taken from run ", line)
        self.assertEqual(self.peak_in(line), original, line)
        self.assertRegex(line, r"^OK\s+big\s+\d+ tests\s+\d+(?:[.,]\d+)? s, peak \d+ MiB(?:, cores \d+\.\d)?; ")
        self.assert_taken(two.stdout, "big", one.stdout)

    def test_taken_red_verdict_carries_the_peak_of_the_original_run(self):
        self.need_systemd()
        runs = self.sync / "runs.txt"
        repo, base, head = self.committed_repo(self.config({"red": self.holding(170, code=3, runs=runs)}))
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 1, one.stdout)
        original = self.peak_fail_row(one.stdout, "red")[1]
        self.assertGreaterEqual(original, 170, one.stdout)
        two = self.invoke(repo, "--all")
        self.assertEqual(two.returncode, 1, two.stdout)
        self.assertEqual(len(runs.read_text().splitlines()), 1, "the suite was rerun")
        code, peak, line = self.peak_fail_row(two.stdout, "red")
        self.assertEqual((code, peak), (3, original), line)
        self.assertIn("; taken from run ", line)

class PeakUnavailable(PeakCase):
    """Contract item 2: no systemd-run or it refused — the run goes on, the peak is over the suite's process tree, one line
    about the reason."""

    def two_suites(self):
        runs = self.sync / "runs.txt"
        suites = {"a": self.holding(150, runs=runs, hold=1), "b": self.holding(40, runs=runs, hold=1)}
        suites["a"]["prepare"] = ["p"]
        prepare = {"p": {"cmd": [sys.executable, "-c", "pass"]}}
        repo, base, head = self.committed_repo(self.config(suites, prepare=prepare))
        return repo, head, runs

    def assert_run_with_process_peaks(self, result, head, runs, reason_part):
        out = result.stdout
        self.assertEqual(result.returncode, 0, out)
        self.assertEqual(len(runs.read_text().splitlines()), 2, "the suites did not run")
        a, b = self.peak_row(out, "a"), self.peak_row(out, "b")
        self.assertGreaterEqual(a, 150, out)
        self.assertLess(a, 150 + 120, out)
        self.assertGreaterEqual(b, 40, out)
        self.assertLess(b, 150, out)
        notes = self.notes(out)
        self.assertEqual(len(notes), 1, out)
        self.assertIn(reason_part, notes[0][len(NO_PEAK_NOTE):])
        self.assertEqual(self.last_line(out), f"RESULT OK {head[:12]}")

    def test_refusing_systemd_run_does_not_fail_the_run_and_names_the_last_stderr_line(self):
        repo, head, runs = self.two_suites()
        calls = self.fake_systemd_run("first-stderr-line-31c", "Failed to connect to user bus: boom 7f3")
        result = self.invoke(repo, "--all", env={"PATH": self.path_with_fake()})
        self.assert_run_with_process_peaks(result, head, runs, "Failed to connect to user bus: boom 7f3")
        self.assertTrue(calls.exists(), "the fake systemd-run of PATH was not called")
        self.assertNotIn("first-stderr-line-31c", self.notes(result.stdout)[0])

    def test_missing_systemd_run_says_so_and_still_measures(self):
        repo, head, runs = self.two_suites()
        result = self.invoke(repo, "--all", env={"PATH": self.path_without_systemd_run()})
        self.assert_run_with_process_peaks(result, head, runs, "no systemd-run")

class WrapperKeepsSuiteOutcome(PeakCase):
    """Contract item 3: the wrapper does not change a suite's outcome; a suite killed by a signal leaves no result."""

    def environments(self):
        envs = [("fake-refusing", self.refusing_env), ("no-systemd-run", self.bare_env)]
        if systemd_scope_available():
            envs.insert(0, ("systemd", dict))
        return envs

    def refusing_env(self):
        self.fake_systemd_run("Failed to connect to user bus: boom 7f3")
        return {"PATH": self.path_with_fake()}

    def bare_env(self):
        return {"PATH": self.path_without_systemd_run()}

    def killing(self, runs, signame):
        script = f"echo run >> '{runs}'; kill -{signame} $$"
        return {"cmd": ["sh", "-c", script]}

    def test_exit_code_three_is_fail_code_three_in_every_environment(self):
        for label, make_env in self.environments():
            with self.subTest(env=label):
                repo, base, head = self.committed_repo(self.config({"three": self.holding(5, code=3)}))
                result = self.invoke(repo, "--all", env=make_env())
                self.assertEqual(result.returncode, 1, result.stdout)
                line = self.row(result.stdout, "three")
                self.assertRegex(line, r"^FAIL\s+three\s+exit 3\s+\d+(?:[.,]\d+)? s(?:, peak \d+ MiB)?(?:, cores [\d.]+)?; log /")
                self.assertEqual(self.last_line(result.stdout), f"RESULT FAIL {head[:12]}")

    def test_suite_killed_by_sigterm_is_fail_with_negative_code(self):
        for label, make_env in self.environments():
            with self.subTest(env=label):
                runs = self.sync / f"term-{label}.runs"
                repo, base, head = self.committed_repo(self.config({"term": self.killing(runs, "TERM")}))
                result = self.invoke(repo, "--all", env=make_env())
                self.assertEqual(result.returncode, 1, result.stdout)
                line = self.row(result.stdout, "term")
                self.assertRegex(line, r"^FAIL\s+term\s+exit -15\s+\d+(?:[.,]\d+)? s(?:, peak \d+ MiB)?(?:, cores [\d.]+)?; log /")
                self.assertEqual(self.last_line(result.stdout), f"RESULT FAIL {head[:12]}")

    def test_killed_suite_is_run_again_without_rerun_and_its_verdict_is_not_taken(self):
        for label, make_env in self.environments():
            for signame, code in (("TERM", -15), ("KILL", -9)):
                with self.subTest(env=label, signal=signame):
                    runs = self.sync / f"again-{label}-{signame}.runs"
                    repo, base, head = self.committed_repo(self.config({"k": self.killing(runs, signame)}))
                    env = make_env()
                    self.invoke(repo, "--all", env=env)
                    two = self.invoke(repo, "--all", env=env)
                    self.assertEqual(two.returncode, 1, two.stdout)
                    self.assertEqual(runs.read_text().splitlines(), ["run", "run"])
                    line = self.row(two.stdout, "k")
                    self.assertNotIn("taken from run", line)
                    self.assertRegex(line, rf"^FAIL\s+k\s+exit {code}\s")
                    three = self.invoke(repo, "--all", env=env)
                    self.assertEqual(len(runs.read_text().splitlines()), 3)
                    self.assertNotIn("taken from run", self.row(three.stdout, "k"))

if __name__ == "__main__":
    unittest.main()
