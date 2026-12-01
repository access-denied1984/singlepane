"""No tracked file outside `extras/` names a private project, machine or host (`tests/deny_terms.txt`).

The same test runs on the public tree, where `extras/` no longer exists."""
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIST = "tests/deny_terms.txt"


def terms() -> list[str]:
    lines = (ROOT / LIST).read_text(encoding="utf-8").splitlines()
    return [t.strip().lower() for t in lines if t.strip()]


def tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [p for p in out.split("\0") if p and p != LIST and not p.startswith("extras/") and (ROOT / p).is_file()]


class DenyTermsTest(unittest.TestCase):
    def test_list_has_terms(self):
        self.assertTrue(terms())

    def test_no_tracked_path_names_a_term(self):
        found = [p for p in tracked() if any(t in p.lower() for t in terms())]
        self.assertEqual(found, [])

    def test_no_tracked_file_names_a_term(self):
        wanted, found = terms(), []
        for path in tracked():
            text = (ROOT / path).read_bytes().decode("utf-8", "replace").lower()
            for n, line in enumerate(text.splitlines(), 1):
                if any(t in line for t in wanted):
                    found.append(f"{path}:{n}")
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
