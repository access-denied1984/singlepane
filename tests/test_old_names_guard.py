"""Nothing tracked brings back the old names. `agent_harness` (the old package) and the `harness` command in an
instruction are refused everywhere except in the files that name them on purpose: the list of old paths the doctor
looks for, the tests of that, and a fixture that is a historical project file."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HISTORICAL = {"defaults/old-paths.txt", "tests/test_public_surface.py", "tests/test_singlepane_names.py",
              "tests/test_old_names_guard.py", "tests/fixtures/config_repo/projects/acme.toml"}
COMMAND = re.compile(r"\$\(harness path|`harness (retro|path|run-until|item|kanban|tick|doctor|status)\b")
SHIPPED = ("skills/", "defaults/", "singlepane/", "gateway_hooks/", "plugins/singlepane/dashboard/", "docs/")


def tracked():
    out = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True).split("\n")
    return [p for p in out if p and (ROOT / p).is_file()]


def text(path):
    try:
        return (ROOT / path).read_text()
    except (UnicodeDecodeError, OSError):
        return ""


class OldNamesGuard(unittest.TestCase):
    def test_no_tracked_file_names_the_old_package(self):
        hits = [p for p in tracked() if p not in HISTORICAL and "agent_harness" in text(p)]
        self.assertEqual(hits, [])

    def test_no_shipped_instruction_runs_the_old_command(self):
        hits = [f"{p}:{n}" for p in tracked() if p.startswith(SHIPPED) and p not in HISTORICAL
                for n, line in enumerate(text(p).split("\n"), 1) if COMMAND.search(line)]
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
