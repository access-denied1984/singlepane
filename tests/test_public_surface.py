"""The rest of the public surface: `harness path`, `harness install` without a machine file, `harness tracker
set-status`, `harness doctor --old-paths` and `agent_harness.api`."""
import contextlib
import importlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.core import old_paths  # noqa: E402
from singlepane.ports import tracker  # noqa: E402

CLONE = Path(__file__).resolve().parent.parent


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(args))
        except SystemExit as stop:
            code = stop.code
    return code, out.getvalue(), err.getvalue()


def _has_literal(path):
    return "playbook/scripts/connect-project.py" in path.read_text()


class Path_(unittest.TestCase):
    def test_each_name_prints_an_existing_folder_of_the_clone(self):
        for name in ("skills", "defaults", "plugins", "schemas", "docs"):
            code, out, _ = run_cli("--config", "/nowhere/machine.toml", "path", name)
            self.assertEqual(code, 0, name)
            self.assertEqual(Path(out.strip()), CLONE / name)
            self.assertTrue(Path(out.strip()).is_dir(), name)

    def test_an_unknown_name_is_refused_and_the_known_ones_are_named(self):
        code, out, err = run_cli("--config", "/nowhere/machine.toml", "path", "nothing")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("nothing", err)
        self.assertIn("skills", err)

    def test_it_needs_no_config_repository(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("HARNESS_CONFIG", None)
            os.environ.pop("SINGLEPANE_CONFIG", None)
            code, out, _ = run_cli("--config", "/nowhere/machine.toml", "path", "skills")
        self.assertEqual(code, 0)
        self.assertTrue(out.strip())


class InstallWithoutMachine(unittest.TestCase):
    def test_no_plugins_runs_before_any_config_repository_exists(self):
        with mock.patch.dict(os.environ), \
                mock.patch("singlepane.cli.pathinstall.have_pip", return_value=True), \
                mock.patch("singlepane.cli.pathinstall.old_distribution_installed", return_value=False), \
                mock.patch("singlepane.cli.subprocess.run") as pip, \
                mock.patch("singlepane.cli.link_plugins") as link:
            os.environ.pop("HARNESS_CONFIG", None)
            os.environ.pop("SINGLEPANE_CONFIG", None)
            pip.return_value = SimpleNamespace(returncode=0, stderr="")
            code, out, err = run_cli("--config", "/nowhere/machine.toml", "install", "--no-plugins", "--from-worktree")
        self.assertEqual(code, 0, err)
        pip.assert_called_once()
        link.assert_not_called()

    def test_a_failed_pip_is_reported_and_exits_1(self):
        with mock.patch("singlepane.cli.pathinstall.have_pip", return_value=True), \
                mock.patch("singlepane.cli.pathinstall.old_distribution_installed", return_value=False), \
                mock.patch("singlepane.cli.subprocess.run") as pip:
            pip.return_value = SimpleNamespace(returncode=1, stderr="boom")
            code, _, err = run_cli("--config", "/nowhere/machine.toml", "install", "--no-plugins", "--from-worktree")
        self.assertEqual(code, 1)
        self.assertIn("boom", err)

    def test_plugins_are_linked_unless_skipped(self):
        with mock.patch("singlepane.cli.pathinstall.have_pip", return_value=True), \
                mock.patch("singlepane.cli.pathinstall.old_distribution_installed", return_value=False), \
                mock.patch("singlepane.cli.subprocess.run") as pip, \
                mock.patch("singlepane.cli.link_plugins", return_value=0) as link:
            pip.return_value = SimpleNamespace(returncode=0, stderr="")
            code, _, _ = run_cli("--config", "/nowhere/machine.toml", "install", "--from-worktree")
        self.assertEqual(code, 0)
        link.assert_called_once()


class FakeTracker:
    moved = []

    def set_status(self, number, status):
        if status == "nope":
            raise tracker.TrackerError("no status nope")
        FakeTracker.moved.append((number, status))


class SetStatus(unittest.TestCase):
    def setUp(self):
        tracker.FACTORIES["fake"] = lambda project: FakeTracker()
        self.addCleanup(tracker.FACTORIES.pop, "fake", None)
        FakeTracker.moved = []
        self.dir = tempfile.TemporaryDirectory(prefix="harness-setstatus-")
        self.addCleanup(self.dir.cleanup)
        self.machine = Path(self.dir.name) / "machine.toml"
        self.machine.write_text('[pools.c]\nclient = "claude"\n[projects.acme]\nrepo = "/nowhere"\nkey = "ACME"\n'
                                'tracker = "fake"\n')

    def run_set(self, *args):
        return run_cli("--config", str(self.machine), "tracker", "set-status", *args)

    def test_moves_the_card_through_the_projects_tracker(self):
        code, out, err = self.run_set("acme", "7", "review")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(FakeTracker.moved, [(7, "review")])

    def test_unknown_project_is_refused_with_the_known_ones(self):
        code, _, err = self.run_set("other", "7", "review")
        self.assertEqual(code, 2)
        self.assertIn("other", err)
        self.assertIn("acme", err)
        self.assertEqual(FakeTracker.moved, [])

    def test_the_trackers_refusal_is_reported_not_raised(self):
        code, _, err = self.run_set("acme", "7", "nope")
        self.assertEqual(code, 2)
        self.assertIn("no status nope", err)

    def test_a_tracker_without_set_status_is_refused(self):
        tracker.FACTORIES["fake"] = lambda project: object()
        code, _, err = self.run_set("acme", "7", "review")
        self.assertEqual(code, 2)
        self.assertIn("set-status", err)

    def test_the_number_must_be_an_integer(self):
        code, _, _ = self.run_set("acme", "x", "review")
        self.assertEqual(code, 2)


class OldPaths(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix="harness-oldpaths-")
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.playbook = self.root / "agent-playbook"
        self.playbook.mkdir()

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def find(self, **kw):
        return old_paths.find([self.root], ["harness/harness", "hooks/command_gate.py", "scripts/run-until"],
                              playbook=self.playbook, **kw)

    def found(self, **kw):
        return {(Path(f.file).relative_to(self.root).as_posix(), f.old) for f in self.find(**kw)}

    def test_every_prefix_form_is_found(self):
        self.write("a.sh", "~/agent-playbook/harness/harness status\n")
        self.write("b.sh", "x playbook/hooks/command_gate.py\n")
        self.write("c.json", '"cmd": ".agents/playbook/scripts/run-until"')
        self.write("d.txt", f"{self.playbook}/harness/harness\n")
        self.write("e.txt", "<playbook>/harness/harness\n")
        self.assertEqual(self.found(), {("a.sh", "harness/harness"), ("b.sh", "hooks/command_gate.py"),
                                        ("c.json", "scripts/run-until"), ("d.txt", "harness/harness"),
                                        ("e.txt", "harness/harness")})

    def test_pythonpath_to_the_old_harness_folder_is_found(self):
        self.write("cron", "PYTHONPATH=/home/x/agent-playbook/harness python3 -m agent_harness tick\n")
        self.assertEqual({f for f, _ in self.found()}, {"cron"})

    def test_the_name_of_the_repository_alone_is_not_a_finding(self):
        self.write("a.toml", 'config_repo = "~/agent-playbook"\nmodule agent_harness\nharness-watch\n')
        self.assertEqual(self.found(), set())

    def test_a_relative_path_counts_only_in_a_file_that_enters_the_playbook(self):
        self.write("plain.sh", "run hooks/command_gate.py\n")
        self.write("cron.sh", "cd ~/agent-playbook && hooks/command_gate.py\n")
        self.write("p.json", '{"cwd": "/x/agent-playbook", "cmd": "scripts/run-until"}')
        self.assertEqual(self.found(), {("cron.sh", "hooks/command_gate.py"), ("p.json", "scripts/run-until")})

    def test_a_longer_name_is_not_the_old_path(self):
        self.write("a.sh", "agent-playbook/harness/harness-new\nagent-playbook/hooks/command_gate.pyc\n")
        self.assertEqual(self.found(), set())

    def test_excluded_things_are_never_searched(self):
        line = "agent-playbook/harness/harness\n"
        self.write("keep.sh", line)
        self.write(".hermes/sessions/s.json", line)
        self.write(".hermes/notes/n.md", line)
        self.write(".bash_history", line)
        self.write("old.pre-split/x.sh", line)
        self.write(".git/config", line)
        self.assertEqual({f for f, _ in self.found()}, {"keep.sh"})

    def test_the_caller_can_exclude_more(self):
        line = "agent-playbook/harness/harness\n"
        self.write("keep.sh", line)
        self.write("roles/worker.md", line)
        self.assertEqual({f for f, _ in self.found(exclude=["roles/*"])}, {"keep.sh"})

    def test_the_finding_names_the_line(self):
        self.write("a.sh", "ok\nagent-playbook/harness/harness\n")
        (finding,) = self.find()
        self.assertEqual(finding.line, 2)

    def test_binary_and_unreadable_files_are_skipped(self):
        (self.root / "bin").write_bytes(b"\x00agent-playbook/harness/harness")
        self.assertEqual(self.found(), set())

    def test_the_shipped_list_is_exactly_the_129_moved_and_5_rewritten_paths(self):
        paths = old_paths.shipped()
        self.assertEqual((len(paths), len(set(paths))), (134, 134))
        rewritten = {"harness/harness", "harness/architect-split", "harness/board-requeue",
                     "harness/on-board-done.sh", "harness/weekly-report.sh"}
        self.assertTrue(rewritten <= set(paths))
        for moved in ("hooks/shell_command.py", "harness/agent_harness/kanban_run.py", "retro/README.md",
                      "harness/tests/test_config.py", "skills/retro/SKILL.md", "harness/.gitignore"):
            self.assertIn(moved, paths)
        stays = ("scripts/sync-team-docs.py", "scripts/check-rules.py", "scripts/run-role.py",
                 "scripts/sync-hermes-skills.sh", "scripts/tests/test_check_rules.py",
                 "harness/shared.toml", "harness/GITHUB-FLOW.md", "hooks/output_gate.json",
                 "scripts/build-personal.py", ".gitignore", ".githooks/pre-push", "skills/task-work/SKILL.md")
        for stayed in stays:
            self.assertNotIn(stayed, paths)

    def test_the_shipped_list_keeps_the_historical_paths_named_by_a_private_project(self):
        def name(*codes):
            return "".join(map(chr, codes))
        first, second = name(99, 116, 114, 108, 110), name(119, 111, 119)
        old = {f"harness/agent_harness/{first}_plan.py", f"harness/tests/test_{first}_tracker.py",
               f"harness/tests/test_{second}_cutover.py"}
        self.assertTrue(old <= set(old_paths.shipped()))
        listed = old_paths.LIST.read_text().lower()
        self.assertNotIn(first, listed)
        self.assertNotIn(second, listed)

    def test_a_harness_checkout_in_the_home_does_not_report_its_own_text(self):
        header = 'f"Generated by {agents_dir}/playbook/scripts/connect-project.py from roles/{role}.md; do not edit."\n'
        consumer = "~/agent-playbook/harness/harness status\n"
        self.write("work/harness/singlepane/core/old_paths.py", "")
        self.write("work/harness/singlepane/client/connect_project.py", header)
        self.write("work/harness/tests/test_x.py", consumer)
        self.write("work/harness/defaults/old-paths.txt", "scripts/connect-project.py\n")
        self.write("work/harness/scripts/live.sh", consumer)
        self.write("work/harness/defaults/other.sh", consumer)
        # the same names outside a checkout are consumers
        self.write("other/tests/t.sh", consumer)
        self.write("other/agent_harness/run.sh", consumer)
        self.write("other/defaults/old-paths.txt", consumer)
        self.assertEqual(self.found(), {("work/harness/scripts/live.sh", "harness/harness"),
                                        ("work/harness/defaults/other.sh", "harness/harness"),
                                        ("other/tests/t.sh", "harness/harness"),
                                        ("other/agent_harness/run.sh", "harness/harness"),
                                        ("other/defaults/old-paths.txt", "harness/harness")})

    def test_the_real_checkout_text_is_clean_beside_a_live_consumer(self):
        repo = Path(old_paths.__file__).resolve().parents[2]
        self.assertTrue(_has_literal(repo / "singlepane/client/connect_project.py"))
        shutil.copytree(repo / "singlepane", self.root / "work/harness/singlepane")
        self.write("work/harness/defaults/old-paths.txt", (repo / "defaults/old-paths.txt").read_text())
        self.write("bin/run.sh", "~/agent-playbook/scripts/connect-project.py --all\n")
        found = old_paths.find([self.root], old_paths.shipped(), playbook=self.playbook)
        self.assertEqual({(Path(f.file).relative_to(self.root).as_posix(), f.old) for f in found},
                         {("bin/run.sh", "scripts/connect-project.py")})

    def test_a_symlinked_file_and_a_symlinked_folder_are_searched(self):
        outside = tempfile.TemporaryDirectory(prefix="harness-oldpaths-out-")
        self.addCleanup(outside.cleanup)
        (Path(outside.name) / "real.sh").write_text("~/agent-playbook/harness/harness tick\n")
        (Path(outside.name) / "dir").mkdir()
        (Path(outside.name) / "dir" / "unit.service").write_text("ExecStart=%h/agent-playbook/harness/harness watch\n")
        (self.root / "link.sh").symlink_to(Path(outside.name) / "real.sh")
        (self.root / "linkdir").symlink_to(Path(outside.name) / "dir")
        self.assertEqual(self.found(), {("link.sh", "harness/harness"), ("linkdir/unit.service", "harness/harness")})

    def test_links_in_a_cycle_end_and_a_link_to_nothing_is_no_problem(self):
        self.write("a/x.txt", "nothing\n")
        (self.root / "a" / "back").symlink_to(self.root)
        (self.root / "gone").symlink_to(self.root / "missing")
        problems = []
        self.assertEqual(self.find(problems=problems), [])
        self.assertEqual(problems, [])

    def test_a_file_that_cannot_be_read_is_a_problem_not_a_clean_scan(self):
        path = self.write("secret.sh", "~/agent-playbook/harness/harness tick\n")
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        if os.access(path, os.R_OK):
            self.skipTest("running as a user that reads anything")
        problems = []
        self.assertEqual(self.find(problems=problems), [])
        self.assertEqual(len(problems), 1)
        self.assertIn("secret.sh", problems[0])

    def test_an_oversized_file_is_skipped_quietly_and_counted(self):
        self.write("big.txt", "xx")
        problems, skipped = [], old_paths.Skipped()
        with mock.patch.object(old_paths, "MAX_BYTES", 0):
            self.find(problems=problems, skipped=skipped)
        self.assertEqual(problems, [])
        self.assertEqual((skipped.big_files, skipped.big_bytes), (1, 2))

    def test_task_worktrees_are_skipped_and_counted(self):
        line = "~/agent-playbook/harness/harness tick\n"
        for name in (".worktrees/t1/a.sh", ".claude/worktrees/t2/a.sh", "p/.worktrees/t3/a.sh", "real/a.sh"):
            self.write(name, line)
        skipped = old_paths.Skipped()
        self.assertEqual(self.found(skipped=skipped), {("real/a.sh", "harness/harness")})
        self.assertEqual(skipped.folders, 3)

    def test_the_option_brings_the_worktrees_back(self):
        self.write(".worktrees/t1/a.sh", "~/agent-playbook/harness/harness tick\n")
        self.assertEqual(self.found(worktrees=True), {(".worktrees/t1/a.sh", "harness/harness")})

    def test_a_worktree_of_the_config_repository_is_skipped(self):
        self.write("elsewhere/wt/a.sh", "~/agent-playbook/harness/harness tick\n")
        self.write("real/a.sh", "~/agent-playbook/harness/harness tick\n")
        found = self.found(skip_dirs=[self.root / "elsewhere" / "wt"])
        self.assertEqual(found, {("real/a.sh", "harness/harness")})

    def test_a_wrapper_naming_its_own_clone_is_not_a_finding(self):
        own = self.root / "harness"
        wrapper = (f"#!/bin/sh\nPYTHONPATH={own}${{PYTHONPATH:+:$PYTHONPATH}} export PYTHONPATH\n"
                   "exec python3 -P -m singlepane \"$@\"\n")
        self.write("harness/bin/harness", wrapper)
        self.write("bin/other.sh", f"PYTHONPATH={own} python3 -m x\n")
        self.assertEqual(self.found(), {("bin/other.sh", "harness")})

    def test_a_wrapper_line_naming_another_clone_is_still_a_finding(self):
        wrapper = ("#!/bin/sh\nPYTHONPATH=/home/x/harness export PYTHONPATH\n"
                   f"PYTHONPATH={self.root}/harness export PYTHONPATH\n"
                   "PYTHONPATH=/home/y/harness export PYTHONPATH\nexec python3 -m singlepane\n")
        self.write("harness/bin/harness", wrapper)
        found = [f for f in self.find() if f.file.endswith("bin/harness")]
        self.assertEqual([f.line for f in found], [2, 4])

    def test_a_wrapper_line_naming_the_old_playbook_copy_is_still_a_finding(self):
        wrapper = ("#!/bin/sh\nPYTHONPATH=/home/x/agent-playbook/harness python3 -m singlepane \"$@\"\n"
                   f"PYTHONPATH={self.root}/harness export PYTHONPATH\n")
        self.write("harness/bin/harness", wrapper)
        found = [f for f in self.find() if f.file.endswith("bin/harness")]
        self.assertEqual([f.line for f in found], [2])

    def test_git_and_node_modules_are_skipped_by_default_and_searched_with_the_option(self):
        line = "~/agent-playbook/harness/harness tick\n"
        for name in ("p/.git/hooks/a.sh", "p/node_modules/m/a.sh", "p/src/a.sh"):
            self.write(name, line)
        self.assertEqual(self.found(), {("p/src/a.sh", "harness/harness")})
        self.assertEqual({f for f, _ in self.found(worktrees=True)},
                         {"p/.git/hooks/a.sh", "p/node_modules/m/a.sh", "p/src/a.sh"})

    def test_a_big_worktree_is_not_walked_or_read(self):
        for i in range(300):
            self.write(f"p/.worktrees/t/d{i % 10}/f{i}.sh", "x\n")
        self.write("real/a.sh", "~/agent-playbook/harness/harness tick\n")
        read = []
        original = old_paths._read
        with mock.patch.object(old_paths, "_read", side_effect=lambda p, *a: read.append(str(p)) or original(p, *a)):
            found = self.found()
        self.assertEqual(found, {("real/a.sh", "harness/harness")})
        self.assertEqual([r for r in read if ".worktrees" in r], [])

    def test_crontab_and_unit_lines_are_searched(self):
        found = old_paths.find([], ["harness/harness"], playbook=self.playbook,
                               extra={"crontab": "0 * * * * ~/agent-playbook/harness/harness tick\n"})
        self.assertEqual([f.file for f in found], ["crontab"])


class SystemTexts(unittest.TestCase):
    def run_with(self, result=None, error=None):
        problems = []
        with mock.patch.object(old_paths.subprocess, "run", return_value=result, side_effect=error):
            texts = old_paths.system_texts(problems)
        return texts, problems

    def done(self, code, out="", err=""):
        return subprocess.CompletedProcess(["crontab", "-l"], code, out, err)

    def test_the_crontab_text_is_returned(self):
        self.assertEqual(self.run_with(self.done(0, "* * * * * x\n")), ({"crontab": "* * * * * x\n"}, []))

    def test_no_crontab_is_the_documented_empty_case(self):
        self.assertEqual(self.run_with(self.done(1, "", "no crontab for dev\n")), ({}, []))

    def test_any_other_failure_is_a_problem(self):
        texts, problems = self.run_with(self.done(1, "", "crontab: permission denied\n"))
        self.assertEqual(texts, {})
        self.assertEqual(len(problems), 1)
        self.assertIn("crontab", problems[0])

    def test_a_missing_crontab_command_is_a_problem_not_a_traceback(self):
        texts, problems = self.run_with(error=FileNotFoundError(2, "No such file or directory"))
        self.assertEqual((texts, len(problems)), ({}, 1))


class OldPathsCommand(unittest.TestCase):
    def test_a_big_worktree_in_a_fake_home_is_skipped_and_a_real_finding_reported(self):
        with tempfile.TemporaryDirectory(prefix="harness-oldpaths-home-") as directory:
            home = Path(directory)
            line = "~/agent-playbook/harness/harness tick\n"
            (home / "proj" / ".worktrees" / "t1").mkdir(parents=True)
            (home / "proj" / ".worktrees" / "t1" / "a.sh").write_text(line)
            (home / "proj" / "node_modules" / "m").mkdir(parents=True)
            (home / "proj" / "node_modules" / "m" / "a.sh").write_text(line)
            (home / "real.sh").write_text(line)
            args = ("--config", "/nowhere/machine.toml", "doctor", "--old-paths")
            with mock.patch("singlepane.cli.Path.home", return_value=home), \
                    mock.patch("singlepane.cli.old_paths.system_texts", return_value={}):
                code, out, _ = run_cli(*args)
                with_worktrees = run_cli(*args, "--worktrees")[1]
        self.assertEqual(code, 1)
        self.assertIn("real.sh:1", out)
        self.assertNotIn("t1/a.sh", out)
        self.assertEqual(len([l for l in out.splitlines() if l.startswith("skipped:")]), 1)
        self.assertIn("1 task worktree folder", out)
        self.assertIn("t1/a.sh", with_worktrees)

    def test_an_incomplete_scan_is_not_ok(self):
        with tempfile.TemporaryDirectory(prefix="harness-oldpaths-cli-") as directory:
            path = Path(directory) / "a.sh"
            path.write_text("true\n")
            args = ("--config", "/nowhere/machine.toml", "doctor", "--old-paths", "--root", directory)
            with mock.patch("singlepane.cli.old_paths.find") as find:
                find.side_effect = lambda *a, problems, **k: problems.append("x: not readable") or []
                code, out, err = run_cli(*args)
        self.assertEqual(code, 1)
        self.assertNotIn("ok", out.split())
        self.assertIn("incomplete: x: not readable", err)

    def test_clean_tree_exits_0_and_a_finding_exits_1(self):
        with tempfile.TemporaryDirectory(prefix="harness-oldpaths-cli-") as directory:
            root = Path(directory)
            (root / "a.sh").write_text("true\n")
            args = ("--config", "/nowhere/machine.toml", "doctor", "--old-paths", "--root", str(root))
            with mock.patch("singlepane.cli.old_paths.system_texts", return_value={}):  # --root skips it anyway
                self.assertEqual(run_cli(*args)[0], 0)
                (root / "a.sh").write_text("~/agent-playbook/harness/harness tick\n")
                code, out, _ = run_cli(*args)
        self.assertEqual(code, 1)
        self.assertIn("a.sh:1", out)
        self.assertIn("harness/harness", out)


class Api(unittest.TestCase):
    NAMES = ("forgejo_transport", "workflow_data", "Issues", "Refused", "ClaimLost", "Neighbours", "Task",
             "Workflow", "header_field", "batch_delivery", "shell_command", "load_config", "build_tracker",
             "TrackerError", "register_tracker", "Access", "Blocker", "Card", "Member", "planning")
    SHELL = ("PYTHON", "PYTHON_VALUE_OPTIONS", "SHELLS", "UNDER_XARGS", "Refused", "positional", "walk_command",
             "walk_text")

    def test_exactly_the_designed_names(self):
        api = importlib.import_module("singlepane.api")
        self.assertEqual(sorted(api.__all__), sorted(self.NAMES))
        for name in self.NAMES:
            self.assertTrue(hasattr(api, name), name)

    def test_the_names_are_the_real_objects(self):
        from singlepane import api
        from singlepane.adapters.forgejo import forgejo_issues, forgejo_relations, forgejo_workflow
        self.assertIs(api.Issues, forgejo_issues.Issues)
        self.assertIs(api.Refused, forgejo_issues.Refused)
        self.assertIs(api.ClaimLost, forgejo_relations.ClaimLost)
        self.assertIs(api.Workflow, forgejo_workflow.Workflow)
        self.assertIs(api.header_field, forgejo_workflow.header_field)

    def test_shell_command_has_what_the_projects_hook_imports(self):
        from singlepane.api import shell_command
        for name in self.SHELL:
            self.assertTrue(hasattr(shell_command, name), name)

    def test_import_from_a_fresh_interpreter(self):
        code = "from singlepane.api import " + ", ".join(self.NAMES)
        done = subprocess.run([sys.executable, "-c", code], cwd=CLONE, capture_output=True, text=True,
                              env={"PYTHONPATH": str(CLONE), "PATH": os.environ["PATH"]})
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
