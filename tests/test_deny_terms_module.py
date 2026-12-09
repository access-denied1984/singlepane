"""`singlepane.core.deny_terms`: where the private-name list lives, how it is read, and how it is matched."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from singlepane.core import deny_terms

ROOT = Path(__file__).resolve().parents[1]
GUARD = "tests/test_deny_terms.py"
SYNTHETIC = ["acme-secret", "/home/someone"]


def git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def write(root, rel, text):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class LockfileChecksumTest(unittest.TestCase):
    def test_a_checksum_line_of_a_lockfile_is_not_a_hit_but_other_lines_are(self):
        with tempfile.TemporaryDirectory() as repo:
            git(repo, "init", "-q")
            write(repo, "stories/package-lock.json",
                  '{\n  "integrity": "sha512-xxAbCxx==",\n  "name": "abc"\n}\n')
            write(repo, "notes.txt", '"integrity": "sha512-abc=="\n')
            git(repo, "add", ".")
            self.assertEqual(deny_terms.find_lines(repo, ["abc"]),
                             ["notes.txt:1", "stories/package-lock.json:3"])


class PathTest(unittest.TestCase):
    def test_env_names_the_file(self):
        self.assertEqual(deny_terms.path({"SINGLEPANE_DENY_TERMS": "/x/list.txt"}, home="/h"), Path("/x/list.txt"))

    def test_unset_uses_the_machine_folder(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(deny_terms.path({}, home=home), Path(home) / ".config" / "singlepane" / "deny_terms.txt")

    def test_empty_env_counts_as_unset(self):
        with tempfile.TemporaryDirectory() as home:
            write(home, ".config/singlepane/machine.toml", "")
            self.assertEqual(deny_terms.path({"SINGLEPANE_DENY_TERMS": ""}, home=home),
                             Path(home) / ".config/singlepane/deny_terms.txt")


class LoadTest(unittest.TestCase):
    def test_blank_lines_ignored_and_terms_lowercased(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "l.txt", "Acme-Secret\n\n  \n/Home/Someone  \n")
            self.assertEqual(deny_terms.load(Path(d) / "l.txt"), SYNTHETIC)


class FindTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        git(self.repo, "init", "-q")

    def track(self, *rels):
        git(self.repo, "add", "--", *rels)

    def test_term_in_content_is_reported_as_path_line_in_any_case(self):
        write(self.repo, "a/b.txt", "fine\nsee ACME-Secret here\n")
        self.track("a/b.txt")
        self.assertEqual(deny_terms.find(self.repo, SYNTHETIC), ["a/b.txt:2"])

    def test_term_in_tracked_path_is_reported(self):
        write(self.repo, "docs/Acme-Secret.md", "clean\n")
        self.track("docs/Acme-Secret.md")
        self.assertEqual(deny_terms.find(self.repo, SYNTHETIC), ["docs/Acme-Secret.md"])

    def test_slash_term_matches_content(self):
        write(self.repo, "c.txt", "cd /home/someone/x\n")
        self.track("c.txt")
        self.assertEqual(deny_terms.find(self.repo, SYNTHETIC), ["c.txt:1"])

    def test_untracked_file_is_not_reported(self):
        write(self.repo, "kept.txt", "clean\n")
        self.track("kept.txt")
        write(self.repo, "loose.txt", "acme-secret\n")
        self.assertEqual(deny_terms.find(self.repo, SYNTHETIC), [])

    def test_extras_is_not_reported(self):
        write(self.repo, "extras/pkg/acme-secret.py", "acme-secret\n")
        self.track("extras/pkg/acme-secret.py")
        self.assertEqual(deny_terms.find(self.repo, SYNTHETIC), [])


def run_guard(env_extra, required=None):
    env = {k: v for k, v in os.environ.items() if k not in ("SINGLEPANE_DENY_TERMS", "SINGLEPANE_DENY_TERMS_REQUIRED")}
    env.update(env_extra)
    if required is not None:
        env["SINGLEPANE_DENY_TERMS_REQUIRED"] = required
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-rsf", "-p", "no:cacheprovider", GUARD], cwd=ROOT,
                          env=env, capture_output=True, text=True)


class GuardTest(unittest.TestCase):
    def test_missing_list_skips_with_the_path(self):
        with tempfile.TemporaryDirectory() as d:
            missing = Path(d) / "none.txt"
            r = run_guard({"SINGLEPANE_DENY_TERMS": str(missing)})
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertIn(f"no private-name list at {missing}; set SINGLEPANE_DENY_TERMS", r.stdout)

    def test_missing_list_fails_when_required(self):
        with tempfile.TemporaryDirectory() as d:
            r = run_guard({"SINGLEPANE_DENY_TERMS": str(Path(d) / "none.txt")}, required="1")
            self.assertNotEqual(r.returncode, 0, r.stdout)

    def test_empty_list_fails_list_has_terms(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "l.txt", "\n\n")
            r = run_guard({"SINGLEPANE_DENY_TERMS": str(Path(d) / "l.txt")})
            self.assertIn("FAILED tests/test_deny_terms.py::DenyTermsTest::test_list_has_terms", r.stdout)

    def test_loaded_terms_reach_both_checks(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, "l.txt", "singlepane\n")
            r = run_guard({"SINGLEPANE_DENY_TERMS": str(Path(d) / "l.txt")})
            self.assertIn("FAILED tests/test_deny_terms.py::DenyTermsTest::test_no_tracked_path_names_a_term", r.stdout)
            self.assertIn("FAILED tests/test_deny_terms.py::DenyTermsTest::test_no_tracked_file_names_a_term", r.stdout)


if __name__ == "__main__":
    unittest.main()
