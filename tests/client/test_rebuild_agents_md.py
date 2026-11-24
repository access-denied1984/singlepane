import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent.parent / "agent_harness" / "client" / "rebuild_agents_md.py"


def run(cwd):
    payload = json.dumps({"hook_event_name": "SessionStart", "cwd": str(cwd)})
    return subprocess.run([sys.executable, "-I", str(HOOK)], input=payload, capture_output=True, text=True, timeout=30)


def project(root):
    agents = root / "docs" / "agents"
    agents.mkdir(parents=True)
    (agents / "project.json").write_text(json.dumps({"title": "Demo"}))
    (agents / "project-rules.md").write_text("## Project\n\n- demo-only rule\n")
    return root


class RebuildAgentsMd(unittest.TestCase):

    def test_stale_file_is_rebuilt_from_a_subdirectory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = project(Path(tmp))
            (root / "AGENTS.md").write_text("old")
            result = run(root / "docs")
            self.assertEqual(result.returncode, 0)
            text = (root / "AGENTS.md").read_text()
            self.assertIn("demo-only rule", text)
            self.assertIn("# Demo", text)

    def test_linked_file_of_a_worktree_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = project(Path(tmp) / "wt")
            canonical = Path(tmp) / "canonical-AGENTS.md"
            canonical.write_text("canonical")
            (root / "AGENTS.md").symlink_to(canonical)
            self.assertEqual(run(root).returncode, 0)
            self.assertEqual(canonical.read_text(), "canonical")

    def test_directory_without_a_project_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run(Path(tmp))
            self.assertEqual(result.returncode, 0)
            self.assertFalse((Path(tmp) / "AGENTS.md").exists())

    def test_broken_input_never_fails_the_session(self):
        result = subprocess.run([sys.executable, "-I", str(HOOK)], input="not json", capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
