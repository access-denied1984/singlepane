#!/usr/bin/env python3
"""`harness status`: every pool of the machine config with its windows and whether it is open."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def executable(path, body):
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class Status(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-status-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        # Fake Claude Code: the usage depends on the account directory it is pointed at.
        executable(self.dir / "claude", """import json, os, sys
assert sys.argv[1:] == ["-p", "/usage", "--output-format", "json"], sys.argv
assert os.environ["TZ"] == "UTC"
used = {"work": (5, 52), "personal": (7, 98)}[os.path.basename(os.environ["CLAUDE_CONFIG_DIR"])]
print(json.dumps({"num_turns": 0, "result": "You are currently using your subscription to power your Claude Code usage\\n"
                  f"Current session: {used[0]}% used\\n"
                  f"Current week (all models): {used[1]}% used\\n"}))
""")
        executable(self.dir / "codex", """import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("method") == "initialize":
        print(json.dumps({"id": msg["id"], "result": {}}), flush=True)
    elif msg.get("method") == "account/rateLimits/read":
        print(json.dumps({"id": msg["id"], "result": {"rateLimits": {
            "primary": {"usedPercent": 0, "resetsAt": None}, "secondary": {"usedPercent": 96, "resetsAt": None}}}}),
            flush=True)
        break
""")
        self.config = self.dir / "machine.toml"
        self.config.write_text(f"""
[pools.claude-work]
client = "claude"
binary = "{self.dir / 'claude'}"
env = {{ CLAUDE_CONFIG_DIR = "{self.dir / 'work'}" }}

[pools.claude-personal]
client = "claude"
binary = "{self.dir / 'claude'}"
env = {{ CLAUDE_CONFIG_DIR = "{self.dir / 'personal'}" }}

[pools.codex]
client = "codex"
binary = "{self.dir / 'codex'}"

[limits]
five_hour_max = 85
weekly_max = 95
weekly_buffer = 10
""")

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "singlepane", "--config", str(self.config), *args],
                              capture_output=True, text=True, timeout=60, cwd=ROOT)

    def test_json_lists_each_pool_with_windows_and_verdict(self):
        result = self.run_cli("status", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        pools = {p["pool"]: p for p in json.loads(result.stdout)["pools"]}
        self.assertEqual(set(pools), {"claude-work", "claude-personal", "codex"})
        self.assertEqual((pools["claude-work"]["five_hour"], pools["claude-work"]["week"]), (5, 52))
        self.assertTrue(pools["claude-work"]["open"])
        self.assertFalse(pools["claude-personal"]["open"])
        self.assertIn("week at 98%", pools["claude-personal"]["reason"])
        self.assertFalse(pools["codex"]["open"])

    def test_unreadable_pool_is_reported_closed_not_fatal(self):
        (self.dir / "claude").write_text(f"#!{sys.executable}\nprint('not json')\n")
        result = self.run_cli("status", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        pools = {p["pool"]: p for p in json.loads(result.stdout)["pools"]}
        self.assertFalse(pools["claude-work"]["open"])
        self.assertIn("unreadable", pools["claude-work"]["reason"])
        self.assertEqual(pools["codex"]["week"], 96)

    def test_table_for_people(self):
        result = self.run_cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("claude-personal", result.stdout)
        self.assertIn("closed", result.stdout)


if __name__ == "__main__":
    unittest.main()
