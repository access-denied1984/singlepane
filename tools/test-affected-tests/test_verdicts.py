"""Suite results of `tools/test-affected`: storing, reuse, lifetime."""
import json
import os
import sys
import time
import unittest
from affected_support import (
    VerdictCase,
    git,
    setUpModule,
    write,
)


VERDICT_MISSING_VAR = "VERDICT_CONTRACT_MISSING_VAR_7c2a"


VERDICT_UNBUFFERED = {"PYTHONUNBUFFERED": "1"}


VERDICT_WAIT_LINE = "result: waiting for run"


class VerdictStorage(VerdictCase):
    """Contract item 1: a result lies in the common directory of the repository, the key is tree, suite and suite definition."""

    def test_verdict_of_a_suite_is_not_taken_by_another_suite_of_the_same_tree(self):
        first, second = self.fresh_name(), self.fresh_name()
        repo, base, head = self.one_suite_repo(first)
        only_first = self.external_config({first: self.counting(first)}, "only-first.json")
        both = self.external_config(
            {first: self.counting(first), second: self.counting(second)}, "both.json",
        )
        one = self.invoke(repo, "--all", config=only_first)
        self.assertEqual(one.returncode, 0, one.stdout)
        two = self.invoke(repo, "--all", config=both)
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(first), ["v1"])
        self.assertEqual(self.runs(second), ["v1"])
        self.assert_taken(two.stdout, first, one.stdout)
        self.assert_ran(two.stdout, second)

class VerdictReuse(VerdictCase):
    """Contract items 2, 3: a ready result of the same tree is not rerun in any mode or worktree."""

    def modes(self, base, head):
        return {
            "all": ("--all",),
            "range": ("--range", f"{base}..{head}"),
            "range3": ("--range", f"{base}...{head}"),
        }

    def reuse_matrix(self, exit_code, kind):
        keys = ["all", "range", "range3"]
        for first, second in zip(keys, keys[1:] + keys[:1]):
            with self.subTest(first=first, second=second):
                name = self.fresh_name()
                repo, base, head = self.one_suite_repo(name)
                self.set_exit(name, exit_code)
                modes = self.modes(base, head)
                one = self.invoke(repo, *modes[first])
                self.assertEqual(one.returncode, exit_code, one.stdout)
                self.assert_ran(one.stdout, name, kind)
                self.assertEqual(self.runs(name), ["v1"])
                two = self.invoke(repo, *modes[second])
                self.assertEqual(two.returncode, exit_code, two.stdout)
                self.assertEqual(self.runs(name), ["v1"], "the suite command was started again")
                self.assert_taken(two.stdout, name, one.stdout)
                self.assertEqual(self.last_line(two.stdout), f"RESULT {kind} {head[:12]}")

    def test_green_verdict_is_taken_in_each_mode_after_another(self):
        self.reuse_matrix(0, "OK")

    def test_red_verdict_is_taken_in_each_mode_after_another_and_exits_one(self):
        self.reuse_matrix(1, "FAIL")

    def test_merge_mode_takes_and_gives_verdicts(self):
        for kind, code in (("OK", 0), ("FAIL", 1)):
            for first, second in (("merge", "all"), ("all", "merge"), ("merge", "range"), ("range", "merge")):
                with self.subTest(kind=kind, first=first, second=second):
                    name = self.fresh_name()
                    repo, base, head = self.merge_repo(name)
                    self.set_exit(name, code)
                    modes = {"merge": ("--merge",), "all": ("--all",), "range": ("--range", f"{base}...{head}")}
                    one = self.invoke(repo, *modes[first])
                    self.assertEqual(one.returncode, code, one.stdout)
                    self.assert_ran(one.stdout, name, kind)
                    two = self.invoke(repo, *modes[second])
                    self.assertEqual(two.returncode, code, two.stdout)
                    self.assertEqual(self.runs(name), ["v1"], "the suite command was started again")
                    self.assert_taken(two.stdout, name, one.stdout)
                    self.assertEqual(self.last_line(two.stdout), f"RESULT {kind} {head[:12]}")

    def test_other_worktree_on_the_same_commit_takes_the_verdict_in_both_directions(self):
        for kind, code in (("OK", 0), ("FAIL", 1)):
            for linked_first in (False, True):
                with self.subTest(kind=kind, linked_first=linked_first):
                    name = self.fresh_name()
                    repo, base, head = self.one_suite_repo(name)
                    self.set_exit(name, code)
                    linked = self.add_worktree(repo, head)
                    trees = (linked, repo) if linked_first else (repo, linked)
                    one = self.invoke(trees[0], "--range", f"{base}..{head}")
                    self.assertEqual(one.returncode, code, one.stdout)
                    two = self.invoke(trees[1], "--range", f"{base}..{head}")
                    self.assertEqual(two.returncode, code, two.stdout)
                    self.assertEqual(self.runs(name), ["v1"], "the second worktree reran the suite")
                    self.assert_taken(two.stdout, name, one.stdout)
                    self.assertEqual(self.last_line(two.stdout), f"RESULT {kind} {head[:12]}")


class VerdictSameTree(VerdictCase):
    """Contract item 4: the key is the tree, not the commit SHA."""

    def test_empty_commit_with_the_same_tree_takes_the_verdict_and_signs_its_own_sha(self):
        for kind, code in (("OK", 0), ("FAIL", 1)):
            with self.subTest(kind=kind):
                name = self.fresh_name()
                repo, base, head = self.one_suite_repo(name)
                self.set_exit(name, code)
                one = self.invoke(repo, "--all")
                self.assertEqual(one.returncode, code, one.stdout)
                git(repo, "commit", "--allow-empty", "-q", "-m", "empty")
                new = self.head_of(repo)
                self.assertNotEqual(new, head)
                two = self.invoke(repo, "--all")
                self.assertEqual(two.returncode, code, two.stdout)
                self.assertEqual(self.runs(name), ["v1"])
                self.assert_taken(two.stdout, name, one.stdout)
                self.assertEqual(self.last_line(two.stdout), f"RESULT {kind} {new[:12]}")

    def test_different_tree_runs_the_suite_again(self):
        name = self.fresh_name()
        repo, base, head = self.one_suite_repo(name)
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 0, one.stdout)
        write(repo, "src/f", "other")
        other = self.commit_all(repo, "other")
        two = self.invoke(repo, "--range", f"{head}..{other}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1", "v1"])
        self.assert_ran(two.stdout, name)
        self.assertEqual(self.last_line(two.stdout), f"RESULT OK {other[:12]}")


class VerdictFingerprint(VerdictCase):
    """Contract item 5: a change of the suite definition reruns it, an unchanged definition does not."""

    def assert_rerun_on_change(self, first_args, second_args):
        name = self.fresh_name()
        repo, base, head = self.one_suite_repo(name)
        one_cfg, one_env = first_args(name)
        two_cfg, two_env = second_args(name)
        one = self.invoke(repo, "--all", config=one_cfg, env=one_env)
        self.assertEqual(one.returncode, 0, one.stdout)
        self.assertEqual(len(self.runs(name)), 1)
        two = self.invoke(repo, "--all", config=two_cfg, env=two_env)
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(len(self.runs(name)), 2, "the suite was not rerun after a definition change")
        self.assert_ran(two.stdout, name)
        three = self.invoke(repo, "--all", config=two_cfg, env=two_env)
        self.assertEqual(three.returncode, 0, three.stdout)
        self.assertEqual(len(self.runs(name)), 2, "an unchanged definition was rerun")
        self.assert_taken(three.stdout, name, two.stdout)

    def test_changed_command_of_the_suite_reruns_it(self):
        def config(tag):
            return lambda name: (
                self.external_config({name: self.counting(name, tag)}, f"cmd-{tag}.json"), None,
            )
        self.assert_rerun_on_change(config("v1"), config("v2"))

    def test_changed_content_of_an_untracked_file_reruns_the_suite(self):
        name = self.fresh_name()
        suite = self.counting(name, untracked=["secret.key"])
        repo, base, head = self.committed_repo(self.config({name: suite}), files={".gitignore": "secret.key\n"})
        write(repo, "secret.key", "k1")
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 0, one.stdout)
        self.assertEqual(len(self.runs(name)), 1)
        write(repo, "secret.key", "k2")
        two = self.invoke(repo, "--all")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(len(self.runs(name)), 2, "the suite was not rerun after a change of an untracked file")
        self.assert_ran(two.stdout, name)
        three = self.invoke(repo, "--all")
        self.assertEqual(len(self.runs(name)), 2, "an unchanged untracked file was rerun")
        self.assert_taken(three.stdout, name, two.stdout)


class VerdictConcurrent(VerdictCase):
    """Contract item 6: a second start of the same suite on the same tree waits for the first and takes its result."""

    def setup_pair(self, exit_code):
        name = self.fresh_name()
        repo, base, head = self.one_suite_repo(name)
        self.set_exit(name, exit_code)
        self.hold(name)
        linked = self.add_worktree(repo, head)
        args = ("--range", f"{base}..{head}")
        first = self.launch(repo, *args, env=VERDICT_UNBUFFERED)
        self.wait_runs(name, 1)
        second = self.launch(linked, *args, env=VERDICT_UNBUFFERED)
        self.wait_line(second, VERDICT_WAIT_LINE)
        return name, repo, head, first, second

    def test_second_run_waits_and_takes_the_verdict_of_the_first_without_running(self):
        for kind, code in (("OK", 0), ("FAIL", 1)):
            with self.subTest(kind=kind):
                name, repo, head, first, second = self.setup_pair(code)
                time.sleep(0.5)
                self.assertIsNone(second.poll(), "the second start did not wait for the first")
                self.assertEqual(self.runs(name), ["v1"])
                self.release(name)
                out_first = self.done(first, code)
                out_second = self.done(second, code)
                self.assertEqual(self.runs(name), ["v1"], "the suite command was started twice")
                self.assert_ran(out_first, name, kind)
                self.assert_taken(out_second, name, out_first)
                self.assertEqual(self.last_line(out_second), f"RESULT {kind} {head[:12]}")

class VerdictRerun(VerdictCase):
    """Contract item 7: --rerun runs again, does not wait for a running run, and its result becomes the current one."""

    def test_rerun_runs_again_and_its_verdict_replaces_the_previous_one(self):
        for first_code, second_code in ((0, 1), (1, 0)):
            with self.subTest(first=first_code, second=second_code):
                name = self.fresh_name()
                repo, base, head = self.one_suite_repo(name)
                self.set_exit(name, first_code)
                one = self.invoke(repo, "--all")
                self.assertEqual(one.returncode, first_code, one.stdout)
                self.set_exit(name, second_code)
                plain = self.invoke(repo, "--all")
                self.assertEqual(plain.returncode, first_code, plain.stdout)
                self.assertEqual(len(self.runs(name)), 1)
                rerun = self.invoke(repo, "--rerun", "--all")
                self.assertEqual(rerun.returncode, second_code, rerun.stdout)
                self.assertEqual(len(self.runs(name)), 2)
                kind = "OK" if second_code == 0 else "FAIL"
                self.assert_ran(rerun.stdout, name, kind)
                after = self.invoke(repo, "--all")
                self.assertEqual(after.returncode, second_code, after.stdout)
                self.assertEqual(len(self.runs(name)), 2)
                source = self.assert_taken(after.stdout, name, rerun.stdout)
                self.assertEqual(source, self.logs_path(rerun.stdout).name)

class VerdictContainerModules(VerdictCase):
    """Contract item 8: results of suites with container_modules are compared by modules."""

    def module_repo(self):
        suite = self.counting("c", container_modules=True)
        repo = self.make_repo()
        write(repo, "tools/test-affected.json", json.dumps({
            "suites": {"c": suite},
            "order": ["c"],
            "rules": [{"glob": "container/**", "suites": ["c"]}],
            "ignore": [],
        }))
        for module in "abc":
            write(repo, f"container/test_{module}.py", "pass\n")
        shas = [self.commit_all(repo, "c0")]
        for module in "abc":
            write(repo, f"container/test_{module}.py", "pass  # changed\n")
            shas.append(self.commit_all(repo, f"change {module}"))
        c0, c1, c2, c3 = shas
        return repo, {
            "c": ("--range", f"{c2}..{c3}"),
            "bc": ("--range", f"{c1}..{c3}"),
            "abc": ("--range", f"{c0}..{c3}"),
            "all": ("--all",),
        }

    def modules_of(self, line):
        return set(line.split()[1:])

    def test_green_verdict_of_a_superset_serves_a_smaller_selection(self):
        repo, ranges = self.module_repo()
        one = self.invoke(repo, *ranges["bc"])
        self.assertEqual(one.returncode, 0, one.stdout)
        two = self.invoke(repo, *ranges["c"])
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(len(self.runs("c")), 1, "a smaller selection was rerun with a green superset")
        self.assert_taken(two.stdout, "c", one.stdout)

    def test_green_verdict_of_a_subset_does_not_serve_a_bigger_selection(self):
        repo, ranges = self.module_repo()
        one = self.invoke(repo, *ranges["c"])
        self.assertEqual(one.returncode, 0, one.stdout)
        two = self.invoke(repo, *ranges["bc"])
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(len(self.runs("c")), 2, "a larger selection was taken from a subset's result")
        self.assertEqual(self.modules_of(self.runs("c")[1]), {"test_b", "test_c"})
        self.assert_ran(two.stdout, "c")
        three = self.invoke(repo, *ranges["abc"])
        self.assertEqual(three.returncode, 0, three.stdout)
        self.assertEqual(len(self.runs("c")), 3, "a still larger selection was taken from a subset's result")
        self.assert_ran(three.stdout, "c")

    def test_red_verdict_serves_only_the_same_modules(self):
        repo, ranges = self.module_repo()
        self.set_exit("c", 1)
        one = self.invoke(repo, *ranges["bc"])
        self.assertEqual(one.returncode, 1, one.stdout)
        same = self.invoke(repo, *ranges["bc"])
        self.assertEqual(same.returncode, 1, same.stdout)
        self.assertEqual(len(self.runs("c")), 1)
        self.assert_taken(same.stdout, "c", one.stdout)
        smaller = self.invoke(repo, *ranges["c"])
        self.assertEqual(smaller.returncode, 1, smaller.stdout)
        self.assertEqual(len(self.runs("c")), 2, "a red superset result was taken for a smaller selection")
        self.assert_ran(smaller.stdout, "c", "FAIL")

class VerdictNotRecorded(VerdictCase):
    """Contract item 9: a result where the suite command did not run to its end is not recorded."""

    def twice(self, repo, *args):
        first = self.invoke(repo, *args)
        second = self.invoke(repo, *args)
        for result in (first, second):
            self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("taken from run", second.stdout)
        return first, second

    def test_skip_without_the_variable_is_not_recorded(self):
        name = self.fresh_name()
        repo, base, head = self.one_suite_repo(name, needs_env=VERDICT_MISSING_VAR)
        self.assertNotIn(VERDICT_MISSING_VAR, os.environ)
        first, second = self.twice(repo, "--all")
        for result in (first, second):
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertTrue(
                self.has_line(result.stdout, rf"^SKIP\s+{name}\s+no\s+{VERDICT_MISSING_VAR}\b"), result.stdout,
            )
        self.assertEqual(self.runs(name), [])
        third = self.invoke(repo, "--all", env={VERDICT_MISSING_VAR: "x"})
        self.assertEqual(third.returncode, 0, third.stdout)
        self.assertEqual(self.runs(name), ["v1"])
        self.assert_ran(third.stdout, name)

    def test_failed_prepare_step_is_not_recorded(self):
        name = self.fresh_name()
        step = {"cmd": [sys.executable, "-c", "import sys; sys.exit(int(open(sys.argv[1]).read()))",
                        str(self.sync / "boot.exit")]}
        cfg = self.config({name: self.counting(name, prepare=["boot"])}, prepare={"boot": step})
        repo, base, head = self.committed_repo(cfg)
        (self.sync / "boot.exit").write_text("1")
        first, second = self.twice(repo, "--all")
        for result in (first, second):
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("preparation boot", self.fail_line(result.stdout, name))
        self.assertEqual(self.runs(name), [])
        (self.sync / "boot.exit").write_text("0")
        third = self.invoke(repo, "--all")
        self.assertEqual(third.returncode, 0, third.stdout)
        self.assertEqual(self.runs(name), ["v1"], "the suite was not tried after the step was fixed")
        self.assert_ran(third.stdout, name)

VERDICT_KILLED_SCRIPT = r"""
import os, signal, sys
with open(sys.argv[1], "a") as handle:
    handle.write("killed\n")
os.kill(os.getpid(), signal.SIGKILL)
"""


class VerdictKilledSuite(VerdictCase):
    """A suite killed by a signal leaves no result: the next start runs it again."""

    def test_suite_killed_by_a_signal_is_run_again(self):
        runs = self.sync / "killed.runs"
        repo, base, head = self.committed_repo(self.config({"k": {"cmd": [
            sys.executable, "-c", VERDICT_KILLED_SCRIPT, str(runs)]}}))
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 1, one.stdout)
        two = self.invoke(repo, "--all")
        self.assertEqual(two.returncode, 1, two.stdout)
        self.assert_ran(two.stdout, "k", "FAIL")
        self.assertEqual(runs.read_text().splitlines(), ["killed", "killed"])


class VerdictExpiry(VerdictCase):
    """A result lives for 7 days: older — not taken and removed."""

    def age_records(self, repo, days):
        records = list((self.common_dir(repo) / "test-affected-results").rglob("*.json"))
        self.assertTrue(records)
        for path in records:
            record = json.loads(path.read_text(encoding="utf-8"))
            record["at"] = time.time() - days * 24 * 3600
            path.write_text(json.dumps(record), encoding="utf-8")
        return records

    def test_verdict_older_than_seven_days_is_not_taken(self):
        name = self.fresh_name()
        repo, base, head = self.one_suite_repo(name)
        self.assertEqual(self.invoke(repo, "--all").returncode, 0)
        self.age_records(repo, 7.1)
        again = self.invoke(repo, "--all")
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assert_ran(again.stdout, name)
        self.assertEqual(len(self.runs(name)), 2)

    def test_verdict_younger_than_seven_days_is_taken(self):
        name = self.fresh_name()
        repo, base, head = self.one_suite_repo(name)
        first = self.invoke(repo, "--all")
        self.age_records(repo, 6.9)
        again = self.invoke(repo, "--all")
        self.assert_taken(again.stdout, name, first.stdout)

if __name__ == "__main__":
    unittest.main()
