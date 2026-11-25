import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
HOOK = [sys.executable, "-m", "agent_harness", "hook", "output-gate"]
LIMITS = json.loads((ROOT / "agent_harness" / "client" / "output_gate.json").read_text(encoding="utf-8"))


class OutputGate(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def run_hook(self, agent: str, payload: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ, CLAUDE_CODE_TMPDIR=str(self.folder / "tmp"))
        return subprocess.run([*HOOK, agent], input=json.dumps(payload), capture_output=True,
                              text=True, timeout=20, env=env, cwd=ROOT)

    def read(self, name: str, size: int, **extra: Any) -> subprocess.CompletedProcess[str]:
        path = self.folder / name
        path.write_text("ж" * size, encoding="utf-8")
        return self.run_hook("claude", {"hook_event_name": "PreToolUse", "tool_name": "Read",
                                        "tool_input": {"file_path": str(path), **extra}})

    def bash(self, agent: str, response: Any) -> subprocess.CompletedProcess[str]:
        return self.run_hook(agent, {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                                     "tool_input": {"command": "x"}, "tool_response": response})

    def assert_silent(self, done: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual((0, ""), (done.returncode, done.stdout), done.stderr)

    def spilled(self, text: str) -> str:
        line = text[text.index("whole: ") + len("whole: "):]
        return Path(line[:line.index(";")]).read_text(encoding="utf-8")

    def test_long_read_without_limit_is_refused_with_a_hint(self) -> None:
        done = self.read("big.md", LIMITS["read_chars"] + 1)
        self.assertEqual(2, done.returncode)
        self.assertIn(f"longer than {LIMITS['read_chars']} characters", done.stderr)
        for hint in ("offset/limit", "grep -n", "sed -n"):
            self.assertIn(hint, done.stderr)

    def test_limit_short_file_and_images_pass(self) -> None:
        self.assert_silent(self.read("big.md", LIMITS["read_chars"] + 1, offset=1, limit=100))
        self.assert_silent(self.read("short.md", LIMITS["read_chars"]))
        self.assert_silent(self.read("shot.png", LIMITS["read_chars"] + 1))

    def test_long_claude_bash_output_is_cut_and_kept_whole_in_a_file(self) -> None:
        stdout = "a" * LIMITS["bash_chars"] + "конец"
        done = self.bash("claude", {"stdout": stdout, "stderr": "ошибка", "interrupted": False, "isImage": False})
        self.assertEqual(0, done.returncode, done.stderr)
        output = json.loads(done.stdout)["hookSpecificOutput"]
        self.assertEqual("PostToolUse", output["hookEventName"])
        updated = output["updatedToolOutput"]
        self.assertEqual((False, False, "ошибка"), (updated["interrupted"], updated["isImage"], updated["stderr"]))
        self.assertLess(len(updated["stdout"]), LIMITS["bash_chars"] + 300)
        self.assertIn("конец", updated["stdout"])
        self.assertEqual(stdout + "\n--- stderr ---\nошибка", self.spilled(updated["stdout"]))

    def test_image_output_and_unwritable_spill_pass_uncut(self) -> None:
        self.assert_silent(self.bash("claude", {"stdout": "i" * (LIMITS["bash_chars"] * 2), "stderr": "", "isImage": True}))
        blocker = self.folder / "tmp"
        blocker.write_text("not a directory", encoding="utf-8")
        done = self.bash("claude", {"stdout": "a" * (LIMITS["bash_chars"] * 2), "stderr": ""})
        self.assert_silent(done)
        self.assertIn("left uncut", done.stderr)

    def test_broken_input_is_skipped(self) -> None:
        done = subprocess.run([*HOOK, "claude"], input="{", capture_output=True, text=True, timeout=20, cwd=ROOT)
        self.assert_silent(done)

    def test_short_bash_output_passes(self) -> None:
        self.assert_silent(self.bash("claude", {"stdout": "a" * LIMITS["bash_chars"], "stderr": ""}))
        self.assert_silent(self.bash("codex", "a" * LIMITS["bash_chars"]))

    def test_long_codex_bash_output_is_replaced_by_block_feedback(self) -> None:
        text = "b" * (LIMITS["bash_chars"] * 2)
        done = self.bash("codex", text)
        self.assertEqual(0, done.returncode, done.stderr)
        output = json.loads(done.stdout)
        self.assertEqual("block", output["decision"])
        self.assertLess(len(output["reason"]), LIMITS["bash_chars"] + 300)
        self.assertEqual(text, self.spilled(output["reason"]))

    def test_unknown_agent_is_an_error(self) -> None:
        self.assertEqual(1, self.run_hook("other", {}).returncode)


if __name__ == "__main__":
    unittest.main()
