#!/usr/bin/env python3
"""`harness project-setting <project> <remote|commit_author>`: what a project's hook reads, so that the `pre-push` hook
and the harness never keep two copies of the push rules. Prints one line (empty for no remote), changes nothing and
touches no tracker."""
import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness import cli  # noqa: E402


class ProjectSetting(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="harness-setting-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.machine = self.dir / "machine.toml"
        self.machine.write_text('[pools.c]\nclient = "claude"\n[projects.acme]\nrepo = "/nowhere"\nkey = "ACME"\n')

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(["--config", str(self.machine), "project-setting", *args])
            except SystemExit as stop:          # a refusal exits through argparse
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    def test_the_acme_file_gives_no_remote_and_the_commit_author(self):
        self.assertEqual(self.run_cli("acme", "remote"), (0, "\n", ""))
        self.assertEqual(self.run_cli("acme", "commit_author"), (0, "anon <anon@localhost>\n", ""))

    def test_the_machine_file_overrides_a_key_as_everywhere(self):
        self.machine.write_text(self.machine.read_text() + 'remote = "forgejo"\n')
        self.assertEqual(self.run_cli("acme", "remote"), (0, "forgejo\n", ""))

    def test_an_unknown_project_or_key_is_an_error_with_nothing_printed(self):
        for args in (("nope", "remote"), ("acme", "delivery")):
            with self.subTest(args=args):
                code, out, err = self.run_cli(*args)
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()
