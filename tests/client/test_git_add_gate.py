import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent.parent / "agent_harness" / "client" / "command_gate.py"


def run(command, *rules):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    return subprocess.run([sys.executable, str(HOOK), *(rules or ("git-add",))], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=20, cwd=HOOK.parent)


class GitAddGate(unittest.TestCase):

    def test_broad_staging_is_refused(self):
        for command in (
            "git add -A",
            "git add --all",
            "git add .",
            "git add -f docs/agents/grants.md",
            "git add --force x",
            "git add -Af",
            "git -C /repo add .",
            "git -c core.x=y add :/",
            "cd /repo && git add -A && git commit -m x",
            "GIT_DIR=x git add .",
            "bash -c 'git add -A'",
            "x=$(git add .)",
            "env -u FOO git add '*'",
            "git add -- .",
            "python3 - <<'EOF'\nprint(1)\nEOF\ngit add .",
        ):
            with self.subTest(command=command):
                result = run(command)
                self.assertEqual(result.returncode, 2, f"{command!r} passed")
                self.assertIn("explicit task paths", result.stderr)

    def test_explicit_paths_and_mentions_pass(self):
        for command in (
            "git add apps/api/src/a.ts libs/b.ts",
            "git add -p src/a.ts",
            "git add -- -dash-file",
            "git status --short",
            "git commit -m 'never git add -A'",
            "echo 'git add .'",
            "grep -rn 'git add -A' docs",
            "cat > note.md <<'EOF'\nrun git add -A here\nEOF",
            "git -C /repo add src/a.ts",
            "git stash -a",
        ):
            with self.subTest(command=command):
                result = run(command)
                self.assertEqual(result.returncode, 0, f"{command!r}: {result.stderr}")

    def test_rules_combine(self):
        self.assertEqual(run("sleep 5", "git-add", "wait").returncode, 2)
        self.assertEqual(run("git add .", "git-add", "wait").returncode, 2)
        self.assertEqual(run("git add a.ts", "git-add", "wait").returncode, 0)

    def test_unknown_rule_is_an_error(self):
        self.assertEqual(run("ls", "nope").returncode, 1)


if __name__ == "__main__":
    unittest.main()
