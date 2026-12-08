"""The suite queue of `tools/test-affected`."""
import json
import sys
import time
import unittest
from affected_support import (
    QueueHarness,
    TOOL,
    git,
    setUpModule,
)


class SuiteQueue(QueueHarness):
    """The queue of suite runs: one run at a time per repository (or per common queue file)."""

    def test_two_worktrees_of_one_repo_run_one_after_another_and_the_waiter_names_the_first(self):
        repo, other = self.two_worktrees()
        out_a, out_b = self.run_pair(repo, other)
        self.assert_serial(["a1", "a2"], ["b1", "b2"])
        lines = self.queue_lines(out_b, "queue: waiting")
        self.assertTrue(lines, out_b)
        self.assertTrue(any(str(repo) in line for line in lines), lines)
        self.assertFalse(any(str(other) in line for line in lines), lines)
        self.assertEqual(self.queue_lines(out_a, "queue: waiting"), [])

    def test_range_run_in_second_worktree_also_waits(self):
        repo, other = self.two_worktrees()
        base = git(repo, "rev-parse", "HEAD~1").stdout.strip()
        head = git(repo, "rev-parse", "HEAD").stdout.strip()
        self.run_pair(repo, other, args_b=("--range", f"{base}..{head}"))
        self.assert_serial(["a1", "a2"], ["b1", "b2"])

    def test_run_alone_does_not_print_a_waiting_line(self):
        repo = self.committed_repo()
        cfg = self.marker_config("cfg-a.json", ["a1"])
        self.release("a1")
        result = self.run_tool(repo, cfg, "--all")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.queue_lines(result.stdout, "queue: waiting"), [])
        self.assertTrue(self.has_line(result.stdout, r"^OK\s+a1\b"), result.stdout)

    def test_two_different_repos_run_suites_at_the_same_time_by_default(self):
        repo_a = self.committed_repo()
        repo_b = self.committed_repo()
        _, out_b = self.run_pair(repo_a, repo_b, together=True)
        _, first_end = self.span(["a1", "a2"])
        second_start, _ = self.span(["b1", "b2"])
        self.assertLess(second_start, first_end, "the suites of different repositories did not overlap")
        self.assertEqual(self.queue_lines(out_b, "queue: waiting"), [])

    def test_shared_queue_variable_serialises_runs_of_different_repos(self):
        repo_a = self.committed_repo()
        repo_b = self.committed_repo()
        env = self.clean_env(TEST_AFFECTED_QUEUE=str(self.tmp / "shared-queue"))
        _, out_b = self.run_pair(repo_a, repo_b, env_a=env, env_b=env)
        self.assert_serial(["a1", "a2"], ["b1", "b2"])
        lines = self.queue_lines(out_b, "queue: waiting")
        self.assertTrue(any(str(repo_a) in line for line in lines), out_b)

    def test_different_queue_files_do_not_serialise_runs(self):
        repo_a = self.committed_repo()
        repo_b = self.committed_repo()
        env_a = self.clean_env(TEST_AFFECTED_QUEUE=str(self.tmp / "queue-a"))
        env_b = self.clean_env(TEST_AFFECTED_QUEUE=str(self.tmp / "queue-b"))
        self.run_pair(repo_a, repo_b, env_a=env_a, env_b=env_b, together=True)
        _, first_end = self.span(["a1", "a2"])
        second_start, _ = self.span(["b1", "b2"])
        self.assertLess(second_start, first_end)

    def test_nested_run_inside_a_suite_of_the_same_repo_does_not_wait(self):
        repo = self.committed_repo()
        inner_cfg = self.marker_config("cfg-inner.json", ["inner"])
        self.release("inner")
        launcher = (
            "import subprocess, sys; "
            "sys.exit(subprocess.call([sys.executable, sys.argv[1], '--config', sys.argv[2], '--all'], cwd=sys.argv[3]))"
        )
        outer_cfg = self.tmp / "cfg-outer.json"
        outer_cfg.write_text(json.dumps({
            "suites": {"outer": {"cmd": [sys.executable, "-c", launcher, str(TOOL), str(inner_cfg), str(repo)]}},
            "order": ["outer"],
            "rules": [],
            "ignore": [],
        }), encoding="utf-8")
        proc = self.launch(repo, outer_cfg, "--all")
        out = self.finish(proc, timeout=30)
        self.assertEqual(proc.returncode, 0, out + proc.err_path.read_text())
        self.assertTrue(self.has_line(out, r"^OK\s+outer\b"), out)
        self.assertEqual([(k, n) for k, n, _ in self.read_marks()], [("start", "inner"), ("end", "inner")])

    def test_status_shows_the_queue_line_of_the_running_tree_from_any_worktree_and_only_while_it_runs(self):
        repo, other = self.two_worktrees()
        cfg = self.marker_config("cfg-a.json", ["a1", "a2"])
        for tree in (repo, other):
            with self.subTest(moment="before", tree=str(tree)):
                before = self.run_tool(tree, cfg, "--status")
                self.assertEqual(before.returncode, 0, before.stderr)
                self.assertEqual(self.queue_lines(before.stdout), [], before.stdout)
        running = self.launch(repo, cfg, "--all")
        self.wait_for_start("a1")
        during = {label: self.run_tool(tree, cfg, "--status") for label, tree in (("same", repo), ("other", other))}
        self.release("a1", "a2")
        self.finish(running)
        self.assertEqual(running.returncode, 0, running.err_path.read_text())
        for label, result in during.items():
            with self.subTest(moment="during", tree=label):
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = self.queue_lines(result.stdout)
                self.assertEqual(len(lines), 1, result.stdout)
                self.assertTrue(any(str(repo) in line for line in lines), lines)
        for tree in (repo, other):
            with self.subTest(moment="after", tree=str(tree)):
                after = self.run_tool(tree, cfg, "--status")
                self.assertEqual(after.returncode, 0, after.stderr)
                self.assertEqual(self.queue_lines(after.stdout), [], after.stdout)

    def test_dry_run_and_status_do_not_wait_for_a_running_tree(self):
        repo, other = self.two_worktrees()
        cfg_a = self.marker_config("cfg-a.json", ["a1", "a2"])
        cfg_b = self.marker_config("cfg-b.json", ["b1"])
        running = self.launch(repo, cfg_a, "--all")
        self.wait_for_start("a1")
        for args in (("--dry-run", "--all"), ("--status",)):
            with self.subTest(args=args):
                started = time.monotonic()
                result = self.run_tool(other, cfg_b, *args, timeout=10)
                self.assertLess(time.monotonic() - started, 1.2)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.queue_lines(result.stdout, "queue: waiting"), [])
        self.release("a1", "a2")
        self.finish(running)
        self.assertFalse(any(n == "b1" for _, n, _ in self.read_marks()))


if __name__ == "__main__":
    unittest.main()
