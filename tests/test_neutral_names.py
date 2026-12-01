"""The harness code names none of our projects, machines, people or addresses."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Built from pieces so that this file does not hold the names itself.
NAMES = [
    "ac" + "me", r"\b" + "ac" + "me" + r"\b", "coll" + "eague", "study" + "-app",
    "/home/(" + "us" + "er)", "app" + "-repo", "git" + "-ho" + "st", "192" + r"\.0\.2",
]


class NeutralNamesTest(unittest.TestCase):
    def test_no_tracked_file_names_them(self):
        found = subprocess.run(["git", "grep", "-n", "-iE", "|".join(NAMES), "--", ".", ":!tests/deny_terms.txt"], cwd=ROOT,
                               capture_output=True, text=True).stdout
        self.assertEqual(found, "")

    def test_no_tracked_path_names_them(self):
        paths = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
        bad = [p for p in paths if re.search("|".join(NAMES), p, re.I)]
        self.assertEqual(bad, [])

    def test_card_reference_has_no_default_key(self):
        from singlepane.core import next_cards
        import inspect
        for fn in (next_cards.report_cycles, next_cards.run):
            self.assertIs(inspect.signature(fn).parameters["ref"].default, inspect.Parameter.empty)


if __name__ == "__main__":
    unittest.main()
