#!/usr/bin/env python3
"""connect-project.py turns roles/<role>.md into a Claude agent file and a Codex agent TOML."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

PLAYBOOK = Path(__file__).resolve().parent.parent.parent
SCRIPT = PLAYBOOK / "scripts" / "connect-project.py"


def frontmatter(text):
    _, head, body = text.split("---", 2)
    return dict(line.split(":", 1) for line in head.strip().splitlines()), body.strip()


class ConnectRoles(unittest.TestCase):
    def connect(self, roles=None):
        root = Path(tempfile.mkdtemp(prefix="connect-roles-")).resolve()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        agents = root / ".agents"
        agents.mkdir()
        project = {"title": "t", "hooks": "local", "playbook_skills": []}
        if roles is not None:
            project["playbook_roles"] = roles
        (agents / "project.json").write_text(json.dumps(project))
        (agents / "project-rules.md").write_text("## Project\n")
        (agents / "playbook").symlink_to(PLAYBOOK)
        result = subprocess.run([sys.executable, str(SCRIPT), str(root)], capture_output=True, text=True,
                                env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
        self.assertEqual(result.returncode, 0, result.stderr)
        return root

    def test_default_roles_are_the_harness_roles(self):
        root = self.connect()
        names = sorted(p.stem for p in (root / ".codex" / "agents").glob("*.toml"))
        self.assertEqual(names, ["architect", "critic", "orchestrator", "reviewer", "worker"])

    def test_claude_agent_carries_model_effort_and_tools_from_the_role(self):
        root = self.connect(["architect", "worker"])
        architect, body = frontmatter((root / ".claude" / "agents" / "architect.md").read_text())
        self.assertEqual(architect["model"].strip(), "opus")
        self.assertEqual(architect["effort"].strip(), "high")
        self.assertEqual(architect["tools"].strip(), "Read, Grep, Glob, Bash")
        self.assertIn("You design one epic", body)
        worker, _ = frontmatter((root / ".claude" / "agents" / "worker.md").read_text())
        self.assertEqual(worker["model"].strip(), "sonnet")
        self.assertEqual(worker["effort"].strip(), "medium")
        self.assertEqual(worker["tools"].strip(), "Read, Grep, Glob, Bash, Write, Edit")
        self.assertFalse((root / ".claude" / "agents" / "worker.md").is_symlink())

    def test_codex_agent_carries_effort_sandbox_and_instructions(self):
        root = self.connect(["critic", "worker"])
        critic = tomllib.loads((root / ".codex" / "agents" / "critic.toml").read_text())
        self.assertEqual(critic["name"], "critic")
        self.assertEqual(critic["model_reasoning_effort"], "high")
        self.assertEqual(critic["sandbox_mode"], "read-only")
        self.assertIn("cut corners", critic["description"])
        self.assertIn("Design review", critic["developer_instructions"])
        worker = tomllib.loads((root / ".codex" / "agents" / "worker.toml").read_text())
        self.assertEqual(worker["sandbox_mode"], "workspace-write")

    def test_effort_without_base_takes_the_first_event(self):
        root = self.connect(["orchestrator"])
        fields, _ = frontmatter((root / ".claude" / "agents" / "orchestrator.md").read_text())
        self.assertEqual(fields["effort"].strip(), "low")

    def test_legacy_lens_role_still_connects(self):
        root = self.connect(["reviewer-failures"])
        self.assertTrue((root / ".claude" / "agents" / "reviewer-failures.md").is_symlink())
        lens = tomllib.loads((root / ".codex" / "agents" / "reviewer-failures.toml").read_text())
        self.assertIn("Reviewer output format", lens["developer_instructions"])

    def test_rerun_replaces_an_old_link_with_the_generated_file(self):
        root = self.connect(["reviewer"])
        target = root / ".claude" / "agents" / "reviewer.md"
        target.unlink()
        target.symlink_to(PLAYBOOK / "roles" / "reviewer.md")
        subprocess.run([sys.executable, str(SCRIPT), str(root)], capture_output=True, check=True)
        self.assertFalse(target.is_symlink())


if __name__ == "__main__":
    unittest.main()
