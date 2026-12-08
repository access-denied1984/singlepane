"""Suite parts (`split`) of `tools/test-affected` and parsing its internals."""
import json
import re
import sys
import time
import unittest
from pathlib import Path
from affected_support import (
    SPLIT_SCRIPT,
    SplitCase,
    git,
    must,
    setUpModule,
    write,
)


class SplitParts(SplitCase):
    """The split contract: a partial suite goes in parts by the measured file times, without them in equal shares; a part is
    its own start of the command and its own queue entry; the suite result sums up the parts; the per-file cache is as without."""

    def test_whole_run_goes_in_parts_at_once_and_every_file_runs_once(self):
        repo, _ = self.split_repo({"s": self.split_suite("s")})
        self.control("s", ".barrier", 3)
        out = self.go(repo, "--all")
        runs = self.part_runs("s")
        self.assertEqual(sorted(tuple(run["items"]) for run in runs),
                         [("t/a.spec", "t/d.spec"), ("t/b.spec", "t/shared.spec"), ("t/c.spec",)])
        row = self.row(out, "s")
        self.assertTrue(row.startswith("OK   s"), row)
        self.assertIn("3 parts in equal shares: no file times measured", row)
        self.assertRegex(row, r"\b5 tests\b")

    def test_measured_file_times_split_the_suite_longest_first(self):
        repo, _ = self.split_repo({"s": self.split_suite("s", part_seconds=5)})
        self.control("s", ".times", {"t/a.spec": 9, "t/b.spec": 1, "t/c.spec": 1, "t/d.spec": 1, "t/shared.spec": 1})
        self.go(repo, "--all")
        before = len(self.part_runs("s"))
        out = self.go(repo, "--all", "--rerun")
        runs = self.part_runs("s")[before:]
        self.assertEqual(sorted(tuple(run["items"]) for run in runs),
                         [("t/a.spec",), ("t/b.spec", "t/d.spec"), ("t/c.spec", "t/shared.spec")])
        self.assertIn("3 parts by the measured file times", self.row(out, "s"))

    def test_red_part_does_not_stop_the_others_and_green_parts_keep_their_files(self):
        repo, _ = self.split_repo({"s": self.split_suite("s")})
        self.control("s", ".red", ["t/c.spec"])
        out = self.go(repo, "--all", code=1)
        self.assertEqual(len(self.part_runs("s")), 3)
        row = self.fail_line(out, "s")
        self.assertIn("test_red", row)
        self.assertIn("3/3 exit 1", row)
        log = Path(must(re.search(r"log (\S+);", row)).group(1))
        text = log.read_text(encoding="utf-8")
        self.assertIn("== part 1/3: exit 0", text)
        self.assertIn("FAIL: test_red (t/c.spec)", text)
        self.control("s", ".red", [])
        before = len(self.part_runs("s"))
        self.go(repo, "--all", "--retry-red")
        self.assertEqual([run["items"] for run in self.part_runs("s")[before:]], [["t/c.spec"]],
                         "the files of green parts were rerun")

    def test_partial_run_splits_only_the_files_it_runs(self):
        repo, base = self.split_repo({"s": self.split_suite("s", part_seconds=0.4)})
        self.go(repo, "--all")
        before = len(self.part_runs("s"))
        head = self.commit_change(repo, "src/t/a.spec", "a2")
        self.commit_change(repo, "src/t/b.spec", "b2")
        head = self.head_of(repo)
        out = self.go(repo, "--range", f"{base}..{head}")
        self.assertEqual(sorted(run["items"] for run in self.part_runs("s")[before:]), [["t/a.spec"], ["t/b.spec"]])
        self.assertIn("run 2 of 4", self.row(out, "s"))

    def test_first_steps_run_before_the_file_parts_and_a_red_step_cancels_them(self):
        step = [{"name": "build", "cmd": [sys.executable, "-c", SPLIT_SCRIPT, str(self.sync), "build", "step"]}]
        repo, _ = self.split_repo({"s": self.split_suite("s", first=step)})
        out = self.go(repo, "--all")
        built = self.ends("build")[0]["end"]
        self.assertTrue(all(run["start"] >= built for run in self.part_runs("s")), "a file part before the step")
        self.assertIn("build ", self.row(out, "s"))
        self.control("build", ".red", ["step"])
        before = len(self.part_runs("s"))
        out = self.go(repo, "--all", "--rerun", code=1)
        self.assertEqual(self.part_runs("s")[before:], [], "file parts ran after a red step")
        row = self.fail_line(out, "s")
        self.assertIn("build exit 1", row)
        self.assertIn("1/3 not run", row)

    def test_merge_stops_on_the_first_red_part(self):
        name = "s"
        repo = self.make_repo()
        write(repo, "tools/test-affected.json", json.dumps(self.config({name: self.split_suite(name)})))
        for f in ("a", "b", "c"):
            write(repo, f"src/t/{f}.spec", f)
        self.commit_all(repo, "base")
        git(repo, "branch", "side")
        write(repo, "src/m.txt", "main")
        self.commit_all(repo, "main side")
        git(repo, "checkout", "-q", "side")
        write(repo, "src/s.txt", "side")
        self.commit_all(repo, "other side")
        git(repo, "checkout", "-q", "-")
        git(repo, "merge", "-q", "--no-ff", "--no-edit", "side")
        self.control(name, ".red", ["t/a.spec", "t/b.spec", "t/c.spec"])
        out = self.go(repo, "--merge", code=1, env={"TEST_AFFECTED_CAPACITY": "1"})
        self.assertEqual(len(self.part_runs(name)), 1, "after a red part --merge started the next ones")
        row = self.fail_line(out, name)
        self.assertIn("2/3 not run", row)

    def test_dry_run_names_the_parts_and_the_seats_of_a_part(self):
        repo, _ = self.split_repo({"s": self.split_suite("s")})
        common = self.common_dir(repo)
        entry = common / "test-affected-results" / ("%s-%s" % ("e" * 40, "f" * 16))
        entry.mkdir(parents=True)
        (entry / "all.json").write_text(json.dumps({
            "suite": "s", "ok": True, "modules": None, "at": time.time() + 86400, "line": "OK   s",
            "parts": [{"label": "1/2", "step": None, "peak": 1500}, {"label": "2/2", "step": None, "peak": 2600}]}))
        out = self.invoke(repo, "--dry-run", "--all", env=self.WIDE)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("s: file part 3 (peak 2600 MiB)", out.stdout)
        self.assertIn("parts s: 3 in equal shares", out.stdout)

class SplitConfigRefusals(SplitCase):
    def refused(self, suite, said):
        repo, _ = self.lineage_with(self.config({"s": suite}))
        out = self.invoke(repo, "--dry-run", "--all")
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn(said, out.stderr)

    def test_split_needs_partial_or_container_modules(self):
        self.refused({"cmd": ["true"], "split": {"part_seconds": 1}}, "split needs partial or container_modules")

    def test_part_seconds_is_a_positive_number(self):
        for value in (0, -1, "10", True, None):
            with self.subTest(value=value):
                self.refused(self.split_suite("s", part_seconds=value), "split.part_seconds")

if __name__ == "__main__":
    unittest.main()
