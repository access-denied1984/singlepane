"""Results by inputs, files and ancestors of `tools/test-affected`."""
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from affected_support import (
    AncestorVerdictCase,
    HERE,
    VERDICT_SCRIPT,
    git,
    setUpModule,
    write,
)


class VerdictByInputs(AncestorVerdictCase):
    """A suite result is taken by its inputs wherever the commit with them lies: another branch, a reverted change."""

    def test_same_inputs_on_a_branch_off_the_line_take_the_verdict(self):
        name = self.fresh_name()
        repo, base = self.lineage(name)
        self.commit_change(repo, "src/f", "A")
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 0, one.stdout)
        git(repo, "checkout", "-q", "-b", "side", base)
        self.commit_change(repo, "other/f", "side")
        head = self.commit_change(repo, "src/f", "A")
        two = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1"], "the same inputs on another branch reran the suite")
        self.assert_taken(two.stdout, name, one.stdout)

    def test_changed_input_on_another_branch_runs(self):
        name = self.fresh_name()
        repo, base = self.lineage(name)
        self.commit_change(repo, "src/f", "A")
        self.assertEqual(self.invoke(repo, "--all").returncode, 0)
        git(repo, "checkout", "-q", "-b", "side", base)
        head = self.commit_change(repo, "src/f", "B")
        two = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1", "v1"])
        self.assert_ran(two.stdout, name)

    def test_tool_change_on_a_descendant_does_not_take_the_verdict_of_the_ancestor(self):
        name = self.fresh_name()
        repo, base = self.lineage(name)
        self.assertEqual(self.invoke(repo, "--all").returncode, 0)
        write(repo, "tools/test-affected", "changed tool")
        head = self.commit_change(repo, "src/f", "A")
        self.assert_diff_selects(repo, base, head, name)
        two = self.invoke(repo, "--all")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1", "v1"])
        self.commit_change(repo, "other/f", "B")
        three = self.invoke(repo, "--all")
        self.assertEqual(self.runs(name), ["v1", "v1"], "the result of the same inputs was not taken")
        write(repo, "tools/test-affected", "changed again")
        self.commit_all(repo, "tool again")
        four = self.invoke(repo, "--all")
        self.assertEqual(four.returncode, 0, four.stdout)
        self.assertEqual(self.runs(name), ["v1", "v1", "v1"], "an ancestor's result of another tool version was taken")
        self.assertNotIn("at ancestor", self.row(four.stdout, name))

    def token_config(self, name):
        return self.config({name: self.counting(name)}, ignore=["docs/**"],
                           rules=[{"glob": "src/**", "suites": [name]},
                                  {"glob": "**", "diff_matches": "USE_TOKE[N]", "suites": [name], "despite_ignore": True}])

    def test_file_with_the_diff_matches_token_is_an_input(self):
        name = self.fresh_name()
        repo, base = self.lineage_with(self.token_config(name))
        self.commit_change(repo, "docs/a.md", "USE_TOKEN\none")
        self.assertEqual(self.invoke(repo, "--all").returncode, 0)
        git(repo, "checkout", "-q", "-b", "side", base)
        self.commit_change(repo, "docs/a.md", "USE_TOKEN\ntwo")
        two = self.invoke(repo, "--all")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1", "v1"], "the file with the marker did not enter the inputs")

class FileVerdicts(AncestorVerdictCase):
    """A partial suite runs only the test files without a green result under the key "common inputs + file"."""

    PARTIAL = {"files": ["src/t/*.spec"], "args": ["--by-path"], "relative_to": "src"}

    def start(self, files=("a", "b", "c")):
        name = self.fresh_name()
        cfg = self.config({name: self.counting(name, partial=self.PARTIAL)})
        repo, base = self.lineage_with(cfg, {f"src/t/{f}.spec": f for f in files})
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 0, one.stdout)
        self.assertEqual(self.runs(name), ["v1"])
        return name, repo, base

    def branch(self, repo, base, label, changes):
        git(repo, "checkout", "-q", "-b", label, base)
        for rel, text in changes.items():
            write(repo, rel, text)
        return self.commit_all(repo, label)

    def run_on(self, repo, base, head):
        out = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(out.returncode, 0, out.stdout)
        return out.stdout

    def test_shared_input_change_runs_every_file(self):
        name, repo, base = self.start()
        head = self.branch(repo, base, "one", {"src/f": "changed", "src/t/a.spec": "a1"})
        out = self.run_on(repo, base, head)
        self.assertEqual(self.runs(name)[-1], "v1")
        self.assertNotIn("test files run", self.row(out, name))

    def test_every_file_ready_means_the_suite_does_not_run(self):
        name, repo, base = self.start()
        self.run_on(repo, base, self.branch(repo, base, "one", {"src/t/a.spec": "a1"}))
        self.run_on(repo, base, self.branch(repo, base, "two", {"src/t/b.spec": "b1"}))
        both = self.branch(repo, base, "both", {"src/t/a.spec": "a1", "src/t/b.spec": "b1"})
        out = self.run_on(repo, base, both)
        self.assertEqual(len(self.runs(name)), 3, "the suite started although all files are ready")
        self.assertIn("all 3 test files taken ready", self.row(out, name))
        self.assertEqual(self.last_line(out), f"RESULT OK {both[:12]}")

    def test_new_test_file_alone_is_run(self):
        name, repo, base = self.start()
        head = self.branch(repo, base, "one", {"src/t/d.spec": "d"})
        self.run_on(repo, base, head)
        self.assertEqual(self.runs(name)[-1], "v1 --by-path t/d.spec")

    def test_red_run_records_no_file_verdicts(self):
        name, repo, base = self.start()
        head = self.branch(repo, base, "one", {"src/t/a.spec": "a1"})
        self.set_exit(name, 1)
        out = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertTrue(self.row(out.stdout, name).startswith("FAIL"), out.stdout)
        self.set_exit(name, 0)
        again = self.branch(repo, base, "again", {"src/t/a.spec": "a1", "src/t/b.spec": "b2"})
        self.run_on(repo, base, again)
        self.assertEqual(self.runs(name)[-1], "v1 --by-path t/a.spec t/b.spec", "a file result was written by a red run")

    def test_without_any_verdict_the_whole_suite_runs(self):
        name = self.fresh_name()
        cfg = self.config({name: self.counting(name, partial=self.PARTIAL)})
        repo, base = self.lineage_with(cfg, {"src/t/a.spec": "a"})
        head = self.commit_change(repo, "src/t/a.spec", "a2")
        self.run_on(repo, base, head)
        self.assertEqual(self.runs(name), ["v1"])

    def test_rerun_runs_the_whole_suite(self):
        name, repo, base = self.start()
        head = self.branch(repo, base, "one", {"src/t/a.spec": "a1"})
        out = self.invoke(repo, "--rerun", "--range", f"{base}..{head}")
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertEqual(self.runs(name), ["v1", "v1"])

    def test_partial_cmd_takes_the_files_in_place_of_its_marker(self):
        name = self.fresh_name()
        partial = {"files": ["src/t/*.spec"], "relative_to": "src/t",
                   "cmd": [sys.executable, "-c", VERDICT_SCRIPT, str(self.sync), name, "own", "--files", "{files}", "--end"]}
        cfg = self.config({name: self.counting(name, partial=partial)})
        repo, base = self.lineage_with(cfg, {"src/t/a.spec": "a", "src/t/b.spec": "b"})
        self.assertEqual(self.invoke(repo, "--all").returncode, 0)
        head = self.commit_change(repo, "src/t/b.spec", "b2")
        self.run_on(repo, base, head)
        self.assertEqual(self.runs(name), ["v1", "own --files b.spec --end"])

    def test_except_file_is_a_shared_input(self):
        name = self.fresh_name()
        partial = dict(self.PARTIAL, **{"except": ["src/t/base.spec"]})
        cfg = self.config({name: self.counting(name, partial=partial)})
        repo, base = self.lineage_with(cfg, {"src/t/a.spec": "a", "src/t/b.spec": "b", "src/t/base.spec": "x"})
        self.assertEqual(self.invoke(repo, "--all").returncode, 0)
        head = self.commit_change(repo, "src/t/base.spec", "x2")
        out = self.run_on(repo, base, head)
        self.assertEqual(self.runs(name), ["v1", "v1"], "a change of a common test file did not rerun the whole suite")
        self.assertNotIn("test files run", self.row(out, name))
        other = self.commit_change(repo, "src/t/a.spec", "a2")
        self.run_on(repo, head, other)
        self.assertEqual(self.runs(name)[-1], "v1 --by-path t/a.spec")

class UnittestFiles(unittest.TestCase):
    """tools/unittest-files runs the named files, as unittest discover -s <folder> does."""

    TOOL = HERE / "unittest-files"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="unittest-files-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        folder = self.tmp / "tests"
        folder.mkdir()
        (folder / "helper.py").write_text("VALUE = 1\n")
        (folder / "test_a.py").write_text("import unittest, helper\n"
                                          "class A(unittest.TestCase):\n"
                                          "    def test_one(self): self.assertEqual(helper.VALUE, 1)\n"
                                          "    def test_two(self): pass\n")
        (folder / "test_b.py").write_text("import unittest\n"
                                          "class B(unittest.TestCase):\n"
                                          "    def test_red(self): self.fail('red')\n")

    def run_files(self, *files):
        return subprocess.run([sys.executable, str(self.TOOL), "tests", *files], cwd=str(self.tmp),
                              capture_output=True, text=True, timeout=30)

    def test_named_file_runs_alone_with_its_folder_importable(self):
        out = self.run_files("test_a.py")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(out.stderr, r"(?m)^Ran 2 tests in")

    def test_red_file_fails_the_run(self):
        out = self.run_files("test_a.py", "test_b.py")
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertRegex(out.stderr, r"(?m)^Ran 3 tests in")

    def test_a_package_of_the_current_directory_is_importable(self):
        (self.tmp / "pkg").mkdir()
        (self.tmp / "pkg" / "__init__.py").write_text("")
        (self.tmp / "tests" / "test_c.py").write_text("import unittest, pkg\n"
                                                      "class C(unittest.TestCase):\n"
                                                      "    def test_one(self): pass\n")
        for files in (["test_c.py"], []):
            with self.subTest(files=files):
                out = self.run_files(*files)
                self.assertNotIn("ModuleNotFoundError", out.stderr)
                self.assertEqual(out.returncode, 0 if files else 1, out.stderr)  # test_b is red

    def test_missing_folder_is_refused(self):
        out = subprocess.run([sys.executable, str(self.TOOL), "nowhere", "test_a.py"], cwd=str(self.tmp),
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("not a folder", out.stderr)

    def test_without_names_every_test_file_of_the_folder_runs(self):
        out = self.run_files()
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertRegex(out.stderr, r"(?m)^Ran 3 tests in")

class VerdictOfAncestorTaken(AncestorVerdictCase):
    """Contract A.1, 7: a green result of an ancestor is taken if the diff from the ancestor does not select the suite."""

    def test_green_verdict_of_the_ancestor_is_taken_in_every_mode(self):
        for mode in ("all", "range", "range3"):
            with self.subTest(mode=mode):
                name = self.fresh_name()
                repo, base = self.lineage(name)
                ancestor = self.commit_change(repo, "src/f", "A")
                one = self.invoke(repo, "--all")
                self.assertEqual(one.returncode, 0, one.stdout)
                self.assertEqual(self.runs(name), ["v1"])
                head = self.commit_change(repo, "other/f", "B")
                self.assert_diff_does_not_select(repo, ancestor, head, name)
                two = self.invoke(repo, *self.modes(base, head)[mode])
                self.assertEqual(two.returncode, 0, two.stdout)
                self.assertEqual(self.runs(name), ["v1"], "the suite command ran on the descendant")
                self.assert_taken_from_ancestor(two.stdout, name, one.stdout, ancestor)
                self.assertEqual(self.last_line(two.stdout), f"RESULT OK {head[:12]}")

    def test_ancestor_further_than_the_parent_is_found_through_non_selecting_commits(self):
        name = self.fresh_name()
        repo, base = self.lineage(name)
        ancestor = self.commit_change(repo, "src/f", "A")
        one = self.invoke(repo, "--all")
        self.commit_change(repo, "other/f", "mid1")
        self.commit_change(repo, "other/g", "mid2")
        head = self.commit_change(repo, "other/h", "B")
        self.assert_diff_does_not_select(repo, ancestor, head, name)
        two = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1"])
        self.assert_taken_from_ancestor(two.stdout, name, one.stdout, ancestor)
        self.assertEqual(self.last_line(two.stdout), f"RESULT OK {head[:12]}")

    def test_diff_only_in_ignored_paths_takes_the_verdict_of_the_ancestor(self):
        name = self.fresh_name()
        cfg = self.config({name: self.counting(name)}, ignore=["**/*.md"],
                          rules=[{"glob": "**", "suites": [name]}])
        repo, base = self.lineage_with(cfg)
        ancestor = self.commit_change(repo, "src/f", "A")
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 0, one.stdout)
        write(repo, "docs/NOTES.md", "note")
        write(repo, "docs/deep/guide.md", "guide")
        head = self.commit_all(repo, "docs only")
        self.assert_diff_does_not_select(repo, ancestor, head, name)
        two = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1"], "a change of *.md only reran the suite")
        self.assert_taken_from_ancestor(two.stdout, name, one.stdout, ancestor)
        self.assertEqual(self.last_line(two.stdout), f"RESULT OK {head[:12]}")

class VerdictOfAncestorNotTaken(AncestorVerdictCase):
    """Contract A.2, 3, 4, 5, 6: when an ancestor's result is no good."""

    def test_diff_selecting_the_suite_runs_it_again(self):
        for mode in ("all", "range"):
            with self.subTest(mode=mode):
                name = self.fresh_name()
                repo, base = self.lineage(name)
                ancestor = self.commit_change(repo, "src/f", "A")
                one = self.invoke(repo, "--all")
                self.assertEqual(one.returncode, 0, one.stdout)
                head = self.commit_change(repo, "src/f", "B")
                self.assert_diff_selects(repo, ancestor, head, name)
                two = self.invoke(repo, *self.modes(base, head)[mode])
                self.assertEqual(two.returncode, 0, two.stdout)
                self.assertEqual(self.runs(name), ["v1", "v1"], "the suite was taken instead of started")
                self.assert_ran(two.stdout, name)
                self.assertNotIn("at ancestor", two.stdout)
                self.assertEqual(self.last_line(two.stdout), f"RESULT OK {head[:12]}")

    def test_red_verdict_of_the_ancestor_is_not_taken(self):
        name = self.fresh_name()
        repo, base = self.lineage(name)
        ancestor = self.commit_change(repo, "src/f", "A")
        self.set_exit(name, 1)
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 1, one.stdout)
        self.assert_ran(one.stdout, name, "FAIL")
        self.set_exit(name, 0)
        head = self.commit_change(repo, "other/f", "B")
        self.assert_diff_does_not_select(repo, ancestor, head, name)
        two = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1", "v1"], "a red ancestor result was not rerun")
        self.assert_ran(two.stdout, name)
        self.assertNotIn("at ancestor", two.stdout)
        self.assertEqual(self.last_line(two.stdout), f"RESULT OK {head[:12]}")

    def test_changed_suite_command_in_the_config_between_the_commits_reruns_the_suite(self):
        name = self.fresh_name()
        repo, base = self.lineage(name, tag="v1")
        ancestor = self.commit_change(repo, "src/f", "A")
        one = self.invoke(repo, "--all")
        self.assertEqual(one.returncode, 0, one.stdout)
        cfg = self.config({name: self.counting(name, "v2")})
        head = self.commit_change(repo, "tools/test-affected.json", json.dumps(cfg), "config")
        self.assert_diff_does_not_select(repo, ancestor, head, name)
        two = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1", "v2"], "an ancestor result was taken with another suite definition")
        self.assert_ran(two.stdout, name)
        self.assertNotIn("at ancestor", two.stdout)

    def test_rerun_runs_the_suite_even_when_the_verdict_of_the_ancestor_is_usable(self):
        for mode in ("all", "range"):
            with self.subTest(mode=mode):
                name = self.fresh_name()
                repo, base = self.lineage(name)
                ancestor = self.commit_change(repo, "src/f", "A")
                self.invoke(repo, "--all")
                head = self.commit_change(repo, "other/f", "B")
                self.assert_diff_does_not_select(repo, ancestor, head, name)
                two = self.invoke(repo, "--rerun", *self.modes(base, head)[mode])
                self.assertEqual(two.returncode, 0, two.stdout)
                self.assertEqual(self.runs(name), ["v1", "v1"], "--rerun took an ancestor result")
                self.assert_ran(two.stdout, name)
                self.assertNotIn("at ancestor", two.stdout)


class VerdictOfAncestorDiffMatches(AncestorVerdictCase):
    """Contract A.8: a rule with diff_matches selects a suite only with a matching line in the ancestor's diff."""

    NEEDLE = "NEEDLE_VALUE_7"

    def setup_repo(self, name):
        cfg = self.config({name: self.counting(name)},
                          rules=[{"glob": "src/**", "diff_matches": "NEEDLE_VALUE_[7]", "suites": [name]}])
        repo, base = self.lineage_with(cfg, files={"src/rule.txt": "plain\nsecond\n"})
        ancestor = self.commit_change(repo, "src/rule.txt", f"plain\nsecond\n{self.NEEDLE}\n", "A adds the needle")
        one = self.invoke(repo, "--range", f"{base}..{ancestor}")
        self.assertEqual(one.returncode, 0, one.stdout)
        self.assertEqual(self.runs(name), ["v1"], "test precondition broken: the suite did not start on the ancestor")
        return repo, base, ancestor, one

    def test_added_line_under_the_regex_runs_the_suite(self):
        name = self.fresh_name()
        repo, base, ancestor, one = self.setup_repo(name)
        head = self.commit_change(repo, "src/rule.txt", f"plain\nsecond\n{self.NEEDLE}\nanother {self.NEEDLE}\n")
        self.assert_diff_selects(repo, ancestor, head, name)
        two = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1", "v1"], "a matching line was added, the suite did not start")
        self.assert_ran(two.stdout, name)

    def test_change_of_the_same_file_without_such_a_line_takes_the_verdict_of_the_ancestor(self):
        name = self.fresh_name()
        repo, base, ancestor, one = self.setup_repo(name)
        head = self.commit_change(repo, "src/rule.txt", f"plain\nchanged second\nextra\n{self.NEEDLE}\n")
        self.assert_diff_does_not_select(repo, ancestor, head, name)
        two = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1"], "a change without a matching line reran the suite")
        self.assert_taken_from_ancestor(two.stdout, name, one.stdout, ancestor)
        self.assertEqual(self.last_line(two.stdout), f"RESULT OK {head[:12]}")


class VerdictOfAncestorSameTreeFirst(AncestorVerdictCase):
    """Contract A.9: a result on the very tree of the checked commit is taken before an ancestor's result."""

    def test_green_verdict_of_the_tree_is_taken_without_the_ancestor_mark(self):
        name = self.fresh_name()
        repo, base = self.lineage(name)
        ancestor = self.commit_change(repo, "src/f", "A")
        one = self.invoke(repo, "--all")
        head = self.commit_change(repo, "other/f", "B")
        rerun = self.invoke(repo, "--rerun", "--all")
        self.assertEqual(self.runs(name), ["v1", "v1"])
        two = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(two.returncode, 0, two.stdout)
        self.assertEqual(self.runs(name), ["v1", "v1"])
        source = self.assert_taken(two.stdout, name, rerun.stdout)
        self.assertNotEqual(source, self.logs_path(one.stdout).name)
        self.assertNotIn("at ancestor", self.row(two.stdout, name))

class VerdictOfAncestorLimits(AncestorVerdictCase):
    """An ancestor's result is good for no more than 7 days and only for the container modules it covers."""

    def age_records(self, repo, days):
        records = list((self.common_dir(repo) / "test-affected-results").rglob("*.json"))
        self.assertTrue(records)
        for path in records:
            record = json.loads(path.read_text(encoding="utf-8"))
            record["at"] = time.time() - days * 24 * 3600
            path.write_text(json.dumps(record), encoding="utf-8")

    def test_ancestor_verdict_older_than_seven_days_is_not_taken(self):
        name = self.fresh_name()
        repo, base = self.lineage(name)
        ancestor = self.commit_change(repo, "src/f", "A")
        self.assertEqual(self.invoke(repo, "--all").returncode, 0)
        self.age_records(repo, 7.1)
        head = self.commit_change(repo, "other/f", "B")
        self.assert_diff_does_not_select(repo, ancestor, head, name)
        again = self.invoke(repo, "--all")
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assert_ran(again.stdout, name)
        self.assertEqual(len(self.runs(name)), 2)

    def module_lineage(self):
        name = self.fresh_name()
        cfg = {"suites": {name: self.counting(name, container_modules=True)}, "order": [name],
               "rules": [{"glob": "container/**", "suites": [name]}], "ignore": []}
        files = {f"container/test_{module}.py": "pass\n" for module in "ab"}
        repo, base = self.lineage_with(cfg, files)
        changed_b = self.commit_change(repo, "container/test_b.py", "pass  # b\n")
        ancestor = self.commit_change(repo, "container/test_a.py", "pass  # a\n")
        one = self.invoke(repo, "--range", f"{changed_b}..{ancestor}")
        self.assertEqual(one.returncode, 0, one.stdout)
        self.assertEqual(set(self.runs(name)[0].split()[1:]), {"test_a"})
        head = self.commit_change(repo, "other/f", "B")
        self.assert_diff_does_not_select(repo, ancestor, head, name)
        return name, repo, base, changed_b, ancestor, head, one

if __name__ == "__main__":
    unittest.main()
