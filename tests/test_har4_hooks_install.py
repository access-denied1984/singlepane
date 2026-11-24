#!/usr/bin/env python3
"""Tests for the `harness hook` and `harness install` CLI subcommands."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

WORKTREE = Path(__file__).resolve().parent.parent
HARNESS_MODULE = str(WORKTREE / "agent_harness")


class HookCommand(unittest.TestCase):
    """`harness hook <name>` dispatches to `python -m agent_harness.core.<name>`."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-hook-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def test_known_hook_names(self):
        """All known hook names are recognized."""
        from agent_harness.cli import HOOK_MODULES
        for name in ("blocked", "board-done", "review-cap", "owner-decision",
                     "command-gate", "output-gate", "question-first",
                     "rebuild-agents-md", "notify-done", "session-end"):
            self.assertIn(name, HOOK_MODULES, f"{name!r} not in HOOK_MODULES")

    def test_board_done_returns_empty_json(self):
        """`run_board_done` returns 0 and prints {} to stdout."""
        from agent_harness.cli import run_board_done
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = run_board_done()
        self.assertEqual(result, 0)
        output = buf.getvalue().strip()
        self.assertEqual(json.loads(output), {})


class InstallCommand(unittest.TestCase):
    """`harness install` links plugins into ~/.hermes/plugins/ and ~/.hermes/desktop-plugins/."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-install-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        # Create a fake plugins directory
        self.plugins_dir = self.dir / "plugins"
        self.plugins_dir.mkdir()
        # Create agent-harness plugin
        ah = self.plugins_dir / "agent-harness"
        ah.mkdir()
        (ah / "dashboard").mkdir()
        (ah / "desktop").mkdir()
        # Create agent-limits plugin
        al = self.plugins_dir / "agent-limits"
        al.mkdir()
        (al / "dashboard").mkdir()
        (al / "desktop").mkdir()

    def test_link_plugins(self):
        """link_plugins creates symlinks for both dashboard and desktop plugins."""
        from agent_harness.cli import link_plugins, HERMES_PLUGINS, HERMES_DESKTOP_PLUGINS
        result = link_plugins(str(self.plugins_dir))
        self.assertEqual(result, 0)
        # Verify symlinks exist
        self.assertTrue((HERMES_PLUGINS / "agent-harness").is_symlink())
        self.assertTrue((HERMES_PLUGINS / "agent-limits").is_symlink())
        self.assertTrue((HERMES_DESKTOP_PLUGINS / "agent-harness").is_symlink())
        self.assertTrue((HERMES_DESKTOP_PLUGINS / "agent-limits").is_symlink())


if __name__ == "__main__":
    unittest.main()
