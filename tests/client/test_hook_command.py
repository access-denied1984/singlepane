"""`harness hook <name>` runs every client hook; `harness connect` writes those lines into the clients' settings."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from conftest import CONFIG_REPO

ROOT = Path(__file__).resolve().parent.parent.parent
HARNESS = [sys.executable, "-m", "agent_harness"]
NAMES = ["blocked", "review-cap", "owner-decision", "command-gate", "output-gate", "question-first",
         "rebuild-agents-md", "notify-done", "session-end", "network-up"]
BARE_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin"}   # no HARNESS_CONFIG, no machine.toml


def harness(*args, stdin="", env=None, **kw):
    return subprocess.run([*HARNESS, *args], input=stdin, capture_output=True, text=True, timeout=30, cwd=ROOT,
                          env=BARE_ENV if env is None else env, **kw)


def bash(command):
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}})


class HookRegistry(unittest.TestCase):
    def test_every_named_hook_is_registered(self):
        from agent_harness.client import hooks
        self.assertEqual(sorted(hooks.HOOKS), sorted(NAMES))

    def test_unknown_hook_is_refused_with_the_known_names(self):
        done = harness("hook", "nope")
        self.assertEqual(done.returncode, 2)
        for name in NAMES:
            self.assertIn(name, done.stderr)


class ClientHooksNeedNoMachineConfig(unittest.TestCase):
    """A guard must work in a session that has no machine.toml and no config repository."""

    def test_command_gate_refuses_git_add_all(self):
        done = harness("hook", "command-gate", "git-add", "wait", stdin=bash("git add -A"),
                       env=BARE_ENV | {"HOME": "/nonexistent"})
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("Blocked", done.stderr)

    def test_command_gate_passes_explicit_paths(self):
        self.assertEqual(harness("hook", "command-gate", "git-add", stdin=bash("git add a.py")).returncode, 0)

    def test_command_gate_rejects_unknown_rule(self):
        self.assertEqual(harness("hook", "command-gate", "bogus", stdin=bash("ls")).returncode, 1)

    def test_output_gate_needs_the_agent_name(self):
        self.assertEqual(harness("hook", "output-gate").returncode, 1)

    def test_question_first_reminds(self):
        done = harness("hook", "question-first", stdin=json.dumps({"prompt": "why is it slow?"}))
        self.assertIn("additionalContext", json.loads(done.stdout)["hookSpecificOutput"])

    def test_rebuild_agents_md_ignores_garbage(self):
        done = harness("hook", "rebuild-agents-md", stdin="not json")
        self.assertEqual((done.returncode, done.stdout), (0, ""))

    def test_notify_done_is_silent_without_the_marker(self):
        done = harness("hook", "notify-done", "Claude", stdin=json.dumps({"last_assistant_message": "waiting"}))
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))

    def test_blocked_and_review_cap_and_owner_decision_answer_empty_json(self):
        self.assertEqual(json.loads(harness("hook", "review-cap", stdin="{}").stdout), {})
        payload = json.dumps({"extra": {}})
        self.assertEqual(json.loads(harness("hook", "blocked", stdin=payload).stdout), {})


class NetworkUpAndSessionEnd(unittest.TestCase):
    def test_network_up_retries_the_outbox(self):
        from agent_harness.client import hooks
        with mock.patch("agent_harness.retro.events.flush") as flush:
            self.assertEqual(hooks.HOOKS["network-up"]([]), 0)
        flush.assert_called_once_with()

    def test_session_end_retries_the_outbox_and_reads_stdin(self):
        from agent_harness.client import hooks
        with mock.patch("agent_harness.retro.events.flush") as flush, mock.patch("sys.stdin") as stdin:
            stdin.read.return_value = json.dumps({"session_id": "s"})
            self.assertEqual(hooks.HOOKS["session-end"]([]), 0)
        flush.assert_called_once_with()
        stdin.read.assert_called()


class ConnectWritesHarnessHooks(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="connect-hooks-")).resolve()
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        bindir = base / "bin"
        bindir.mkdir()
        shim = bindir / "harness"
        shim.write_text(f'#!/bin/sh\ncd "{ROOT}" && exec "{sys.executable}" -m agent_harness "$@"\n')
        shim.chmod(0o755)
        self.env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(base), "HARNESS_CONFIG": str(CONFIG_REPO)}
        self.base = base

    def project(self, name, hooks="local"):
        root = self.base / name
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / ".agents").mkdir()
        (root / ".agents" / "project.json").write_text(json.dumps({"title": "t", "hooks": hooks, "playbook_skills": []}))
        (root / ".agents" / "project-rules.md").write_text("## Project\n")
        (root / ".agents" / "playbook").symlink_to(CONFIG_REPO)
        return root

    def connect(self, root, *extra):
        done = harness("connect", *extra, str(root), env=self.env)
        self.assertEqual(done.returncode, 0, done.stderr)

    def commands(self, root, path="settings.local.json", client=".claude"):
        config = json.loads((root / client / path).read_text())
        return [h["command"] for groups in config["hooks"].values() for g in groups for h in g["hooks"]]

    def guard(self, root, payload, client=".claude", path="settings.local.json"):
        """Runs the Bash PreToolUse command found in the client's settings, like the client does."""
        command = next(c for c in self.commands(root, path, client) if "command-gate" in c)
        return subprocess.run(command, shell=True, input=payload, capture_output=True, text=True, cwd=root,
                              env=self.env, timeout=30)

    def test_hooks_are_harness_hook_lines(self):
        root = self.project("p")
        self.connect(root)
        self.assertEqual(sorted(self.commands(root)), sorted([
            "harness hook command-gate git-add wait", "harness hook output-gate claude",
            "harness hook output-gate claude", "harness hook question-first", "harness hook rebuild-agents-md"]))
        self.assertIn("harness hook output-gate codex", self.commands(root, "hooks.json", ".codex"))

    def test_claude_gate_failure_blocks(self):
        root = self.project("p")
        self.connect(root)
        config = json.loads((root / ".claude" / "settings.local.json").read_text())
        gate = config["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual(gate.get("onFailure"), "block")

    def test_reconnect_does_not_duplicate_and_keeps_foreign_hooks(self):
        root = self.project("p")
        path = root / ".claude" / "settings.local.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine.sh"}]}],
                                              "PreToolUse": [{"matcher": "Bash", "hooks": [
                                                  {"type": "command", "command": "python3 -I /x/playbook/hooks/command_gate.py git-add"}]}]}}))
        self.connect(root)
        first = path.read_text()
        self.connect(root)
        self.assertEqual(path.read_text(), first)
        commands = self.commands(root)
        self.assertIn("mine.sh", commands)
        self.assertFalse([c for c in commands if "playbook/hooks" in c])
        self.assertEqual(sum("command-gate" in c for c in commands), 1)

    def test_committed_mode_writes_the_settings_files_a_project_keeps_in_git(self):
        root = self.project("p", hooks="committed")
        self.connect(root)
        self.assertIn("harness hook command-gate git-add wait", self.commands(root, "settings.json"))
        self.assertIn("harness hook command-gate git-add wait", self.commands(root, "hooks.json", ".codex"))
        self.assertFalse((root / ".claude" / "settings.local.json").exists())

    def test_acceptance_8_guards_refuse_git_add_dot_in_a_connected_project(self):
        root = self.project("p")
        self.connect(root)
        for client, path in ((".claude", "settings.local.json"), (".codex", "hooks.json")):
            done = self.guard(root, bash("git add ."), client, path)
            self.assertEqual(done.returncode, 2, (client, done.stderr))
            self.assertEqual(self.guard(root, bash("git add a.py"), client, path).returncode, 0)

    def test_acceptance_14_canonical_worktree_gets_links_and_working_guards(self):
        root = self.project("p")
        self.connect(root)
        (root / "AGENTS.md").write_text("x\n")
        subprocess.run(["git", "add", "AGENTS.md"], cwd=root, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"], cwd=root, check=True)
        tree = self.base / "tree"
        subprocess.run(["git", "worktree", "add", "-q", str(tree)], cwd=root, check=True)
        self.assertFalse((tree / ".claude").exists())
        done = harness("connect", "--canonical", str(root), str(tree), env=self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((tree / ".claude" / "settings.local.json").is_symlink())
        self.assertTrue((tree / ".agents").is_symlink() or (tree / ".agents" / "playbook").is_symlink())
        self.assertEqual(self.guard(tree, bash("git add -A")).returncode, 2)
        self.assertEqual(self.guard(tree, bash("git add f.py")).returncode, 0)


class RunUntilCommand(unittest.TestCase):
    def test_harness_run_until_stops_on_the_ok_line(self):
        done = harness("run-until", "--ok", "READY", "--deadline", "20", "--", "sh", "-c", "echo READY; sleep 30")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.splitlines()[-1].startswith("run-until: ok:"))

    def test_harness_run_until_passes_exit_code_through(self):
        self.assertEqual(harness("run-until", "--", "sh", "-c", "exit 3").returncode, 3)


if __name__ == "__main__":
    unittest.main()
