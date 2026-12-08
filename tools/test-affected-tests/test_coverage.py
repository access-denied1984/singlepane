"""The coverage map of `tools/test-affected`."""
import json
import subprocess
import sys
import unittest
from affected_support import (
    CoverageCase,
    HERE,
    setUpModule,
)


class CoverageMapSelection(CoverageCase):
    """The map contract: after a change only the test files that executed the changed function run."""

    def test_function_change_runs_only_the_files_that_executed_it(self):
        repo, _ = self.started()
        head = self.edit(repo, "src/mod.py", "return 1", "return 1 + 0")
        out = self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), ["a"])
        row = self.row(out, "py")
        self.assertIn("run 1 of 3", row)
        self.assertIn("executed changed src/mod.py: used_by_a", row)

    def test_function_nobody_executed_runs_no_file(self):
        repo, _ = self.started()
        head = self.edit(repo, "src/mod.py", "return 4", "return 4 + 0")
        out = self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), [])
        self.assertIn("all 3 test files taken ready", self.row(out, "py"))

    def test_change_outside_functions_runs_every_file(self):
        repo, _ = self.started()
        head = self.edit(repo, "src/mod.py", "CONST = 1", "CONST = 2")
        out = self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), ["a", "b", "c"])
        self.assertIn("change outside functions src/mod.py", self.row(out, "py"))

    def test_comment_outside_functions_does_not_count_as_a_change_outside_functions(self):
        repo, _ = self.started()
        text = (repo / "src/mod.py").read_text(encoding="utf-8")
        head = self.commit_change(repo, "src/mod.py", text.replace("CONST = 1", "# x\nCONST = 1").replace(
            "return 2", "return 2 + 0"))
        self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), ["b"])

    def test_input_listed_in_whole_runs_every_file(self):
        repo, _ = self.started(coverage={"whole": ["src/child.py"]})
        head = self.edit(repo, "src/child.py", "print(mod.used_by_child())", "print(mod.used_by_child() + 0)")
        out = self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), ["a", "b", "c"])
        self.assertIn("full-run input src/child.py", self.row(out, "py"))

    def test_new_source_file_runs_every_file(self):
        repo, _ = self.started()
        head = self.commit_change(repo, "src/extra.py", "def f():\n    return 1\n")
        self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), ["a", "b", "c"])

    def test_text_reader_runs_on_a_function_change_it_did_not_execute(self):
        repo, _ = self.started(comment_only={"readers": {"test_b.py": ["src/*"]}})
        head = self.edit(repo, "src/mod.py", "return 1", "return 1 + 0")
        out = self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), ["a", "b"])
        self.assertIn("reads the text of src/mod.py", self.row(out, "py"))

    def test_changed_test_file_runs_alone(self):
        repo, _ = self.started()
        head = self.edit(repo, "tests/test_b.py", "self.assertTrue", "self.assertTrue(True)\n        self.assertTrue")
        self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), ["b"])

    def test_dry_run_names_the_files_and_why(self):
        repo, _ = self.started()
        head = self.edit(repo, "src/mod.py", "return 2", "return 2 + 0")
        out = self.go(repo, "--dry-run", "--range", f"{head}~1..{head}")
        self.assertIn("files py: run 1 of 3; why: 1 — executed changed src/mod.py: used_by_b", out)
        self.assertEqual(self.ran(), [])

    def test_dry_run_of_a_function_nobody_executed_names_no_file_to_run(self):
        repo, _ = self.started()
        head = self.edit(repo, "src/mod.py", "return 4", "return 4 + 0")
        out = self.go(repo, "--dry-run", "--range", f"{head}~1..{head}")
        self.assertIn("files py: run 0 of 3", out)
        self.assertEqual(self.ran(), [])

class CoverageRedFiles(CoverageCase):
    """A red run with a map writes the green files; --retry-red reruns the red on the same tree once."""

    def red(self, name, on=True):
        path = self.sync / (name + ".red")
        if on:
            path.write_text("1")
        else:
            path.unlink(missing_ok=True)

    def test_red_run_keeps_its_green_files_for_the_next_run(self):
        repo, _ = self.started()
        self.red("b")
        head = self.edit(repo, "src/mod.py", "CONST = 1", "CONST = 2")
        self.go(repo, "--range", f"{head}~1..{head}", code=1)
        self.red("b", on=False)
        fixed = self.edit(repo, "tests/test_b.py", "self.assertTrue", "self.assertTrue(True)\n        self.assertTrue")
        self.go(repo, "--range", f"{fixed}~1..{fixed}")
        self.assertEqual(self.ran(), ["b"], "the green files of a red run were rerun")

    def test_retry_red_runs_only_the_red_file_and_names_the_environment_failure(self):
        repo, _ = self.started()
        self.red("b")
        head = self.edit(repo, "src/mod.py", "CONST = 1", "CONST = 2")
        self.go(repo, "--range", f"{head}~1..{head}", code=1)
        self.red("b", on=False)
        out = self.go(repo, "--range", f"{head}~1..{head}", "--retry-red")
        self.assertEqual(self.ran(), ["b"])
        self.assertIn("green — environment failure", self.row(out, "py"))
        again = self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), [])
        self.assertIn("taken from run", self.row(again, "py"))

    def test_plain_run_takes_the_red_result_ready(self):
        repo, _ = self.started()
        self.red("b")
        head = self.edit(repo, "src/mod.py", "CONST = 1", "CONST = 2")
        self.go(repo, "--range", f"{head}~1..{head}", code=1)
        self.red("b", on=False)
        self.go(repo, "--range", f"{head}~1..{head}", code=1)
        self.assertEqual(self.ran(), [])


class CoverageConfigRefusals(CoverageCase):
    """The coverage field is checked when the config is parsed: a refusal naming the suite."""

    def refused(self, cfg, text):
        repo, _ = self.lineage_with(cfg, {"tests/test_a.py": "x"})
        out = self.invoke(repo, "--all")
        self.assertEqual(out.returncode, 2, out.stdout)
        self.assertIn(text, out.stderr)

    def test_coverage_without_partial_is_refused(self):
        cfg = self.coverage_config()
        del cfg["suites"]["py"]["partial"]
        self.refused(cfg, "suite py: coverage needs partial")

FAKE_JS_COLLECTOR = r"""
import glob, json, os, sys
sync = sys.argv[1]
files = sys.argv[2:] or sorted(glob.glob("tests/*.spec.ts"))
points = json.load(open("tests/points.json"))
root = os.path.realpath(os.environ["TEST_AFFECTED_COVERAGE_ROOT"])
out = os.path.join(os.environ["TEST_AFFECTED_COVERAGE"], "fake-%d.jsonl" % os.getpid())
with open(os.path.join(sync, "ran.log"), "a") as ran, open(out, "a") as lines:
    for path in files:
        rel = os.path.relpath(os.path.realpath(path), root)
        ran.write(os.path.basename(rel).split(".")[0] + "\n")
        executed = {os.path.join(root, source): spots for source, spots in points.get(rel, {}).items()}
        lines.write(json.dumps({"t": os.path.join(root, rel), "ok": True, "done": True, "blind": [], "x": executed}) + "\n")
"""


TS_LIB = """import { thing } from './thing.js';

/** First. */
export function first(x: number): number {
  return x + 1;
}

export class Box {
  @tracked()
  second(): number {
    return [2].map((v) => v)[0];
  }
}

export const third = () => thing;
"""


class CoverageMapTypescript(CoverageCase):
    """The map over TS: functions and skeleton come from the TypeScript AST (tools/coverage/units.mjs); the collector is
    faked: it writes the points of executed functions from tests/points.json."""

    def setUp(self):
        super().setUp()
        probe = subprocess.run(["node", str(HERE / "coverage" / "units.mjs")], input='{"files": []}', capture_output=True,
                               text=True)
        if probe.returncode != 0:
            self.skipTest("no typescript for tools/coverage/units.mjs: %s" % probe.stderr.strip()[-200:])

    def ts_repo(self):
        partial = {"files": ["tests/*.spec.ts"], "relative_to": ".",
                   "cmd": [sys.executable, "-c", FAKE_JS_COLLECTOR, str(self.sync), "{files}"]}
        suite = {"cmd": [sys.executable, "-c", FAKE_JS_COLLECTOR, str(self.sync)], "partial": partial,
                 "comment_only": {}, "coverage": {"collector": "jest"}}
        cfg = self.config({"js": suite}, rules=[{"glob": "src/**", "suites": ["js"]}, {"glob": "tests/**", "suites": ["js"]}],
                          coverage={"collectors": {"jest": {"languages": ["typescript"]}}})
        points = {"tests/a.spec.ts": {"src/lib.ts": [[4, 7], [6, 1]]},
                  "tests/b.spec.ts": {"src/lib.ts": [[10, 2], [12, 3], [11, 20]]},
                  "tests/c.spec.ts": {"src/lib.ts": [[15, 20], [15, 33]]}}
        files = {"src/lib.ts": TS_LIB, "src/thing.ts": "export const thing = 1;\n", "tests/points.json": json.dumps(points)}
        files.update({"tests/%s.spec.ts" % name: "test('%s', () => {});\n" % name for name in "abc"})
        repo, base = self.lineage_with(cfg, files)
        self.go(repo, "--all")
        self.assertEqual(self.ran(), ["a", "b", "c"])
        return repo

    def test_body_change_runs_only_the_file_that_executed_the_function(self):
        repo = self.ts_repo()
        head = self.edit(repo, "src/lib.ts", "return [2].map((v) => v)[0];", "return [2].map((v) => v * 1)[0];")
        out = self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), ["b"])
        self.assertIn("executed changed src/lib.ts: Box.second", self.row(out, "js"))

    def test_comment_and_formatting_outside_bodies_keep_the_skeleton(self):
        repo = self.ts_repo()
        text = (repo / "src/lib.ts").read_text(encoding="utf-8")
        head = self.commit_change(repo, "src/lib.ts", text.replace("/** First. */", "/** First function. */\n").replace(
            "return x + 1;", "return x + 2;"))
        self.go(repo, "--range", f"{head}~1..{head}")
        self.assertEqual(self.ran(), ["a"])

if __name__ == "__main__":
    unittest.main()
