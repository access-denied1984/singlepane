#!/usr/bin/env python3
"""`regenerate_on_conflict`: a merge that conflicts only in generated files is finished by their command; any other
conflict, a failing command or leftover conflict markers leave the merge as it was for a worker."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import regenerate  # noqa: E402

RULES = ({"paths": ("pnpm-lock.yaml", "**/yarn.lock"), "command": "echo regenerated > pnpm-lock.yaml"},)


def sh(cwd, *args, check=True):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "-C", str(cwd), *args], check=check,
                          capture_output=True, text=True).stdout.strip()


class Glob(unittest.TestCase):
    def test_a_pattern_matches_a_path_and_a_leading_double_star_also_the_root(self):
        self.assertTrue(regenerate.matches("pnpm-lock.yaml", ("pnpm-lock.yaml",)))
        self.assertTrue(regenerate.matches("web/yarn.lock", ("**/yarn.lock",)))
        self.assertTrue(regenerate.matches("yarn.lock", ("**/yarn.lock",)))
        self.assertFalse(regenerate.matches("src/pnpm-lock.yaml", ("pnpm-lock.yaml",)))
        self.assertFalse(regenerate.matches("a.py", ("*.lock",)))


class Resolve(unittest.TestCase):
    def setUp(self):
        self.tree = Path(tempfile.mkdtemp())
        sh(self.tree, "init", "-q", "-b", "base")
        sh(self.tree, "config", "user.name", "t")            # `resolve` commits with the tree's own identity:
        sh(self.tree, "config", "user.email", "t@e")         # the machine may have no global one
        (self.tree / "pnpm-lock.yaml").write_text("base\n")
        (self.tree / "src.py").write_text("base\n")
        sh(self.tree, "add", ".")
        sh(self.tree, "commit", "-qm", "base")
        sh(self.tree, "checkout", "-qb", "feat")

    def conflict(self, *files):
        """feat and base both change each of `files`; leaves a merge of base into feat in progress."""
        for name in files:
            (self.tree / name).write_text("feat\n")
        sh(self.tree, "commit", "-qam", "feat")
        sh(self.tree, "checkout", "-q", "base")
        for name in files:
            (self.tree / name).write_text("base side\n")
        sh(self.tree, "commit", "-qam", "base moves")
        sh(self.tree, "checkout", "-q", "feat")
        sh(self.tree, "merge", "-q", "--no-edit", "base", check=False)

    def test_a_lock_only_conflict_is_regenerated_and_committed(self):
        self.conflict("pnpm-lock.yaml")
        self.assertEqual(regenerate.resolve(self.tree, RULES), (True, ["pnpm-lock.yaml"]))
        self.assertEqual((self.tree / "pnpm-lock.yaml").read_text(), "regenerated\n")
        self.assertEqual(sh(self.tree, "status", "--porcelain"), "")
        self.assertEqual(len(sh(self.tree, "rev-list", "--parents", "-n1", "HEAD").split()), 3)     # a merge commit

    def test_a_lock_and_a_source_conflict_is_left_alone(self):
        self.conflict("pnpm-lock.yaml", "src.py")
        ok, files = regenerate.resolve(self.tree, RULES)
        self.assertEqual((ok, sorted(files)), (False, ["pnpm-lock.yaml", "src.py"]))
        self.assertIn("<<<<<<<", (self.tree / "pnpm-lock.yaml").read_text())      # nothing was touched
        self.assertEqual(sh(self.tree, "diff", "--name-only", "--diff-filter=U").split(), ["pnpm-lock.yaml", "src.py"])

    def test_a_failing_command_leaves_the_conflict_for_the_worker(self):
        self.conflict("pnpm-lock.yaml")
        rules = ({"paths": ("pnpm-lock.yaml",), "command": "exit 3"},)
        self.assertEqual(regenerate.resolve(self.tree, rules), (False, ["pnpm-lock.yaml"]))
        self.assertIn("<<<<<<<", (self.tree / "pnpm-lock.yaml").read_text())      # the markers are back
        self.assertEqual(sh(self.tree, "diff", "--name-only", "--diff-filter=U"), "pnpm-lock.yaml")

    def test_a_failed_command_restores_the_three_index_stages_and_undoes_its_side_effects(self):
        self.conflict("pnpm-lock.yaml")
        before = sh(self.tree, "ls-files", "-u")
        marked = (self.tree / "pnpm-lock.yaml").read_text()
        rules = ({"paths": ("pnpm-lock.yaml",), "command": "echo x > new.txt; echo y >> src.py; exit 3"},)
        self.assertEqual(regenerate.resolve(self.tree, rules), (False, ["pnpm-lock.yaml"]))
        self.assertEqual(sh(self.tree, "ls-files", "-u"), before)
        self.assertEqual(len(before.splitlines()), 3)
        self.assertEqual((self.tree / "pnpm-lock.yaml").read_text(), marked)
        self.assertFalse((self.tree / "new.txt").exists())
        self.assertEqual((self.tree / "src.py").read_text(), "base\n")

    def test_a_command_that_leaves_conflict_markers_is_a_failure(self):
        self.conflict("pnpm-lock.yaml")
        rules = ({"paths": ("pnpm-lock.yaml",), "command": "printf '<<<<<<< x\\n=======\\n>>>>>>> y\\n' > pnpm-lock.yaml"},)
        self.assertEqual(regenerate.resolve(self.tree, rules), (False, ["pnpm-lock.yaml"]))
        self.assertEqual(sh(self.tree, "diff", "--name-only", "--diff-filter=U"), "pnpm-lock.yaml")

    def test_no_rules_is_no_resolution(self):
        self.conflict("pnpm-lock.yaml")
        self.assertEqual(regenerate.resolve(self.tree, ()), (False, ["pnpm-lock.yaml"]))

    def test_a_merge_without_conflicts_is_not_this_helpers_business(self):
        self.assertEqual(regenerate.resolve(self.tree, RULES), (False, []))


if __name__ == "__main__":
    unittest.main()
