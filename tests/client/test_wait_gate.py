import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent.parent / "agent_harness" / "client" / "command_gate.py"
ROOT = HOOK.parent


def run(command):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
               "session_id": "s-wait-gate"}
    return subprocess.run([sys.executable, str(HOOK), "wait"], input=json.dumps(payload), capture_output=True, text=True, timeout=20,
                          cwd=ROOT, env={"PATH": "/usr/local/bin:/usr/bin:/bin"})


class WaitGate(unittest.TestCase):

    def assert_refused(self, command):
        result = run(command)
        self.assertEqual(result.returncode, 2, f"{command!r} passed: {result.stderr}")
        self.assertIn("run_until", result.stderr, command)

    def assert_passes(self, command):
        result = run(command)
        self.assertEqual(result.returncode, 0, f"{command!r}: {result.stderr}")

    def test_timer_waits_are_refused(self):
        for command in (
            "while pgrep -f 'tools/integrate X' >/dev/null; do sleep 20; done; echo finished",
            "until grep -q OK log; do sleep 5; done",
            "sleep 240; tail -2 log",
            "sleep 1",
            "/bin/sleep 3 && cat f",
            "timeout 60 sleep 30",
            "nice -n 5 sleep 2",
            "bash -c 'sleep 5; echo done'",
            "sh -lc \"while true; do sleep 1; done\"",
            "eval sleep 3",
            "x=$(sleep 2; echo y)",
            "watch -n 5 git status",
            "for i in 1 2 3; do curl -s x || sleep 2; done",
            "find . -name f -exec sleep 1 ';'",
            "cmd & sleep 5 && kill %1",
            "echo a && \\\nsleep 5",
            "sleep\\\n 5",
            "echo $((1<<n))\nsleep 5",
            "echo a#b; sleep 5",
            "time -p sleep 5",
            "usleep 100",
            "read -t 30 x",
            "read -rt 5",
            "echo \"#\"; sleep 5",
            "git commit -m \"#264 fix\" && sleep 5",
            "echo '# x'; sleep 5",
            "echo hi # c\n\nsleep 5",
            "echo hi; # c\n\n\nsleep 5",
            "x=1 # c\n\nsleep 5",
            "echo a\\\\\nsleep 5",
        ):
            with self.subTest(command=command):
                self.assert_refused(command)

    def test_mentions_of_sleep_that_are_not_commands_pass(self):
        for command in (
            "grep -rn sleep src/",
            "echo 'sleep 5'",
            "git commit -m \"docs: no sleep loops\"",
            "python3 -c 'import time; time.sleep(1)'",
            "cat > f.md <<'EOF'\nwhile true; do sleep 1; done\nEOF",
            "pgrep -af 'sleep 600'",
            "kill 123",
            "for f in *.py; do wc -l \"$f\"; done",
            "while read line; do echo \"$line\"; done < list",
            "tools/run-until --ok READY --deadline 60 -- tail -F log",
            "command -v watch >/dev/null && echo ok",
            "command -V sleep",
            "make build # then; sleep 5",
            "# sleep 5\ngit status",
            "read -r line < f",
        ):
            with self.subTest(command=command):
                self.assert_passes(command)

    def test_idle_no_op_commands_are_refused(self):
        for command in ("echo .", "echo", "true", ":", "  echo ...  ", "echo -"):
            with self.subTest(command=command):
                result = run(command)
                self.assertEqual(result.returncode, 2, f"{command!r} passed: {result.stderr}")
                self.assertIn("end the turn", result.stderr)

    def test_commands_that_do_something_pass(self):
        for command in ("echo done", "echo . > marker", "true && git status", "echo $HOME", "echo 'a'"):
            with self.subTest(command=command):
                self.assert_passes(command)

    def run_after(self, history, command, agent=None):
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory) / "t.jsonl"
            transcript = main if agent is None else Path(directory) / "t" / "subagents" / f"agent-{agent}.jsonl"
            transcript.parent.mkdir(parents=True, exist_ok=True)
            main.write_text("", encoding="utf-8")
            lines = []
            for index, (previous, output) in enumerate(history):
                lines.append({"type": "assistant", "isSidechain": agent is not None, "message": {"content": [
                    {"type": "tool_use", "id": f"t{index}", "name": "Bash", "input": {"command": previous}}]}})
                lines.append({"type": "user", "isSidechain": agent is not None, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": f"t{index}", "content": output}]}})
            transcript.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
            payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
                       "session_id": "s-wait-gate", "transcript_path": str(main)}
            if agent is not None:
                payload["agent_id"] = agent
            return subprocess.run([sys.executable, str(HOOK), "wait"], input=json.dumps(payload), capture_output=True, text=True,
                                  timeout=20, cwd=ROOT, env={"PATH": "/usr/local/bin:/usr/bin:/bin"})

    def test_third_same_command_with_unchanged_output_is_refused(self):
        for command in ("echo wait", "pwd", "date +%F", "git status --short"):
            with self.subTest(command=command):
                result = self.run_after([(command, "x"), (command, "x")], command)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("in a row", result.stderr)

    def test_a_subagent_repeat_is_read_from_its_own_transcript(self):
        result = self.run_after([("echo wait", "wait"), ("echo wait", "wait")], "echo wait", agent="a5248cf2")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("in a row", result.stderr)

    def test_repeats_that_learn_something_pass(self):
        for history, command in (
            ([("git status", "a"), ("git status", "b")], "git status"),
            ([("ls", "x"), ("pwd", "x")], "ls"),
            ([("ls", "x")], "ls"),
            ([("ls", "x"), ("ls", "x")], "ls -la"),
        ):
            with self.subTest(history=history, command=command):
                result = self.run_after(history, command)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_unparsable_command_is_refused(self):
        result = run("echo 'unterminated")
        self.assertEqual(result.returncode, 2)
        self.assertTrue(result.stderr.strip())

    def test_payload_without_command_passes(self):
        result = subprocess.run([sys.executable, str(HOOK), "wait"], input="{}", capture_output=True, text=True, timeout=20, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
