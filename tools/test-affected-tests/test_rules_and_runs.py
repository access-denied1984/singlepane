"""Rules, ignoring, launch modes, status and merge of `tools/test-affected`."""
import os
import re
import subprocess
import sys
import unittest
from affected_support import (
    TOOL,
    ToolTestCase,
    git,
    setUpModule,
    write,
)


class DryRunFormatting(ToolTestCase):
    """Contract items 1 and 3: the output format of --dry-run and the union of rules by order."""

    def test_dry_run_reports_none_when_no_rule_matches(self):
        repo = self.make_repo()
        config = {
            "suites": {"alpha": {"cmd": [sys.executable, "-c", "pass"]}},
            "order": ["alpha"],
            "rules": [{"glob": "src/**", "suites": ["alpha"]}],
            "ignore": [],
        }
        cfg = self.write_config(repo, config)
        base = self.commit_all(repo, "base")
        write(repo, "other/file.txt", "1")
        head = self.commit_all(repo, "unrelated change")
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.suite_line(result.stdout), [])

    def test_rule_union_orders_output_by_order_list_not_rule_declaration(self):
        repo = self.make_repo()
        config = {
            "suites": {
                name: {"cmd": [sys.executable, "-c", "pass"]}
                for name in ("gamma", "alpha", "beta")
            },
            "order": ["gamma", "alpha", "beta"],
            "rules": [
                {"glob": "src/b/**", "suites": ["beta"]},
                {"glob": "src/a/**", "suites": ["alpha"]},
            ],
            "ignore": [],
        }
        cfg = self.write_config(repo, config)
        base = self.commit_all(repo, "base")
        write(repo, "src/a/f.txt", "a")
        write(repo, "src/b/f.txt", "b")
        head = self.commit_all(repo, "touch a and b")
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.suite_line(result.stdout), ["alpha", "beta"])

    def test_all_flag_selects_every_suite_in_order_and_all_container_modules(self):
        repo = self.make_repo()
        config = {
            "suites": {
                "alpha": {"cmd": [sys.executable, "-c", "pass"]},
                "beta": {"cmd": [sys.executable, "-c", "pass"]},
                "container": {"cmd": [sys.executable, "-c", "pass"], "container_modules": True},
            },
            "order": ["alpha", "beta", "container"],
            "rules": [{"glob": "src/**", "suites": ["alpha"]}],
            "ignore": [],
        }
        cfg = self.write_config(repo, config)
        self.commit_all(repo, "base")
        result = self.run_tool(repo, cfg, "--dry-run", "--all")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.suite_line(result.stdout), ["alpha", "beta", "container"])
        self.assertEqual(self.container_line(result.stdout), "all")

    def test_bad_stop_grace_is_refused_at_start(self):
        repo = self.make_repo()
        cfg = self.write_config(repo, {"suites": {}, "order": [], "rules": [], "ignore": []})
        self.commit_all(repo, "base")
        for value in ("abc", "0", "-1", "inf", "nan"):
            with self.subTest(value=value):
                result = self.run_tool(repo, cfg, "--dry-run", "--all", env={"TEST_AFFECTED_STOP_GRACE": value})
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertIn("TEST_AFFECTED_STOP_GRACE", result.stderr)


class IgnoreRules(ToolTestCase):
    """Contract item 2: ignore excludes suites even if a rule would match."""

    def test_ignored_only_changes_are_nothing_to_run(self):
        repo = self.make_repo()
        config = {
            "suites": {"alpha": {"cmd": [sys.executable, "-c", "pass"]}},
            "order": ["alpha"],
            "rules": [{"glob": "**/*.md", "suites": ["alpha"]}],
            "ignore": ["**/*.md"],
        }
        cfg = self.write_config(repo, config)
        base = self.commit_all(repo, "base")
        write(repo, "docs/x.md", "hello")
        write(repo, "a/b.md", "hello")
        head = self.commit_all(repo, "docs only")

        dry = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(self.suite_line(dry.stdout), [])

        real = self.run_tool(repo, cfg, "--range", f"{base}..{head}")
        self.assertEqual(real.returncode, 0, real.stderr)
        self.assertIn("nothing to run", real.stdout)

    def test_rule_despite_ignore_sees_ignored_paths_other_rules_do_not(self):
        repo = self.make_repo()
        config = {
            "suites": {"alpha": {"cmd": [sys.executable, "-c", "pass"]},
                       "beta": {"cmd": [sys.executable, "-c", "pass"]}},
            "order": ["alpha", "beta"],
            "rules": [{"glob": "**/AGENTS.md", "suites": ["beta"], "despite_ignore": True},
                      {"glob": "**/*.md", "suites": ["alpha"]}],
            "ignore": ["**/*.md"],
        }
        cfg = self.write_config(repo, config)
        base = self.commit_all(repo, "base")
        write(repo, "a/AGENTS.md", "rules")
        write(repo, "docs/x.md", "hello")
        head = self.commit_all(repo, "rules and docs")

        dry = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(self.suite_line(dry.stdout), ["beta"])


class RuleExcept(ToolTestCase):
    """A rule with except does not fire on a path under its patterns; other rules on the same path do."""

    def plan_for(self, *paths):
        repo = self.make_repo()
        config = {
            "suites": {name: {"cmd": [sys.executable, "-c", "pass"]} for name in ("all", "unit", "int")},
            "order": ["all", "unit", "int"],
            "rules": [{"glob": "srv/**", "except": ["srv/test/unit/**", "srv/test/int/**"], "suites": ["all"]},
                      {"glob": "srv/test/unit/**", "suites": ["unit"]},
                      {"glob": "srv/test/int/**", "suites": ["int"]}],
        }
        cfg = self.write_config(repo, config)
        for path in paths:
            write(repo, path, "old")
        base = self.commit_all(repo, "base")
        for path in paths:
            write(repo, path, "new")
        head = self.commit_all(repo, "edit")
        dry = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        return self.suite_line(dry.stdout)

    def test_excepted_path_fires_only_its_own_rule(self):
        self.assertEqual(self.plan_for("srv/test/unit/a.ts"), ["unit"])

    def test_path_outside_except_still_fires_the_rule(self):
        self.assertEqual(self.plan_for("srv/test/helpers/h.ts"), ["all"])

class RuleFilesField(ToolTestCase):
    """A rule with a files field narrows a suite's run to the named test files if by the diff all
    paths of the suite came through rules with this field; a single one without files — the suite runs as before."""

    def suite(self):
        return {
            "cmd": [sys.executable, "-c", "pass"],
            "partial": {"files": ["t/test_*.py"], "cmd": [sys.executable, "-c", "pass", "{files}"],
                        "relative_to": "t"},
        }

    def narrow_config(self, extra_rules=(), suite=None):
        return {
            "suites": {"alpha": suite if suite is not None else self.suite()},
            "order": ["alpha"],
            "rules": [
                {"glob": "src/narrow/**", "suites": ["alpha"], "files": ["test_one.py"]},
                {"glob": "src/wide/**", "suites": ["alpha"]},
                {"glob": "t/**", "suites": ["alpha"]},
                *extra_rules,
            ],
            "ignore": [],
        }

    def dry_lines(self, repo, cfg, base, head):
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def narrow_line(self, stdout):
        for line in stdout.splitlines():
            if line.startswith("narrowing:"):
                return line[len("narrowing:"):].strip()
        return None

    def run_with_change(self, repo, cfg, changes):
        for path in changes:
            write(repo, path, "old")
        base = self.commit_all(repo, "base")
        for path in changes:
            write(repo, path, "new")
        head = self.commit_all(repo, "edit")
        return self.dry_lines(repo, cfg, base, head)

    def test_restricted_rule_narrows_to_the_named_files(self):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.narrow_config())
        write(repo, "t/test_one.py", "pass\n")
        write(repo, "t/test_two.py", "pass\n")
        out = self.run_with_change(repo, cfg, ["src/narrow/a.txt"])
        self.assertEqual(self.suite_line(out), ["alpha"])
        self.assertEqual(self.narrow_line(out), "alpha=t/test_one.py")

    def test_unrestricted_rule_disables_narrowing_for_the_suite(self):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.narrow_config())
        write(repo, "t/test_one.py", "pass\n")
        out = self.run_with_change(repo, cfg, ["src/narrow/a.txt", "src/wide/b.txt"])
        self.assertEqual(self.suite_line(out), ["alpha"])
        self.assertIsNone(self.narrow_line(out))

    def test_files_field_on_suite_without_partial_is_a_refusal(self):
        config = self.narrow_config(suite={"cmd": [sys.executable, "-c", "pass"]})
        repo = self.make_repo()
        cfg = self.write_config(repo, config)
        write(repo, "src/narrow/a.txt", "old")
        base = self.commit_all(repo, "base")
        write(repo, "src/narrow/a.txt", "new")
        head = self.commit_all(repo, "edit")
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
        self.assertIn("alpha", result.stderr)
        self.assertIn("files needs", result.stderr)

    def test_all_mode_does_not_narrow_any_suite(self):
        config = self.narrow_config()
        repo = self.make_repo()
        cfg = self.write_config(repo, config)
        write(repo, "t/test_one.py", "pass\n")
        self.commit_all(repo, "base")
        result = self.run_tool(repo, cfg, "--dry-run", "--all")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.suite_line(result.stdout), ["alpha"])
        self.assertIsNone(self.narrow_line(result.stdout))


class RuleFilesInMergeMode(ToolTestCase):
    """In --merge a rule with files unites the files of both sides, but a single side without files — the whole suite."""

    SUITE = {
        "cmd": [sys.executable, "-c", "pass"],
        "partial": {"files": ["t/test_*.py"], "cmd": [sys.executable, "-c", "pass", "{files}"], "relative_to": "t"},
    }

    def config(self):
        return {
            "suites": {"alpha": dict(self.SUITE)},
            "order": ["alpha"],
            "rules": [
                {"glob": "src/one/**", "suites": ["alpha"], "files": ["test_one.py"]},
                {"glob": "src/two/**", "suites": ["alpha"], "files": ["test_two.py"]},
                {"glob": "src/wide/**", "suites": ["alpha"]},
            ],
            "ignore": [],
        }

    def narrow_line(self, stdout):
        for line in stdout.splitlines():
            if line.startswith("narrowing:"):
                return line[len("narrowing:"):].strip()
        return None

    def merged(self, main_files, side_files):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.config())
        write(repo, "t/test_one.py", "pass\n")
        write(repo, "t/test_two.py", "pass\n")
        self.commit_all(repo, "base")
        git(repo, "branch", "side")
        for path in main_files:
            write(repo, path, "main")
        self.commit_all(repo, "main side")
        git(repo, "checkout", "-q", "side")
        for path in side_files:
            write(repo, path, "side")
        self.commit_all(repo, "other side")
        git(repo, "checkout", "-q", "-")
        git(repo, "merge", "-q", "--no-ff", "--no-edit", "side")
        result = self.run_tool(repo, cfg, "--merge", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_merge_narrowed_both_sides_unions_files(self):
        out = self.merged(["src/one/a.txt"], ["src/two/b.txt"])
        self.assertEqual(self.narrow_line(out), "alpha=t/test_one.py t/test_two.py")

    def test_merge_wide_rule_on_one_side_drops_narrowing(self):
        out = self.merged(["src/one/a.txt"], ["src/wide/w.txt"])
        self.assertIsNone(self.narrow_line(out))


class RuleFilesLiveRun(ToolTestCase):
    """A run of a suite with a files rule: only the named test files run, the per-file cache is written
    only for them, no whole suite result is saved, a second run of the same diff takes the files ready."""

    def live_env(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("TEST_AFFECTED")}
        env["TMPDIR"] = str(self.tmp)
        return env

    def build(self, rule_files=("test_one.py",)):
        repo = self.make_repo()
        marker_a = self.tmp / f"ran_a_{len(list(self.tmp.iterdir()))}"
        marker_b = self.tmp / f"ran_b_{len(list(self.tmp.iterdir()))}"
        write(repo, "t/test_one.py",
              "import pathlib\npathlib.Path(%r).touch()\n" % str(marker_a))
        write(repo, "t/test_two.py",
              "import pathlib\npathlib.Path(%r).touch()\n" % str(marker_b))
        write(repo, "src/narrow/a.txt", "old")
        inline = "import runpy, sys\nfor p in sys.argv[1:]:\n    runpy.run_path(p)\n"
        full = "import glob, runpy\nfor p in sorted(glob.glob('test_*.py')):\n    runpy.run_path(p)\n"
        config = {
            "suites": {"alpha": {
                "cmd": [sys.executable, "-c", full], "cwd": "t",
                "partial": {"files": ["t/test_*.py"], "cwd": "t",
                            "cmd": [sys.executable, "-c", inline, "{files}"], "relative_to": "t"},
            }},
            "order": ["alpha"],
            "rules": [{"glob": "src/narrow/**", "suites": ["alpha"], "files": list(rule_files)},
                      {"glob": "t/**", "suites": ["alpha"]}],
            "ignore": [],
        }
        cfg = self.write_config(repo, config)
        base = self.commit_all(repo, "base")
        write(repo, "src/narrow/a.txt", "new")
        head = self.commit_all(repo, "edit")
        return repo, cfg, base, head, marker_a, marker_b

    def run_tool(self, repo, config_path, *args, timeout=60):
        return subprocess.run([sys.executable, str(TOOL), "--config", str(config_path), *args],
                              cwd=str(repo), capture_output=True, text=True, timeout=timeout, env=self.live_env())

    def test_restricted_rule_runs_only_the_named_test_file(self):
        repo, cfg, base, head, marker_a, marker_b = self.build()
        result = self.run_tool(repo, cfg, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        self.assertTrue(marker_a.exists(), "test_one was not run")
        self.assertFalse(marker_b.exists(), "test_two should not have run")
        self.assertIn("test files run 1 of 1", result.stdout)

    def test_restricted_rerun_takes_the_file_from_the_per_file_cache_without_running(self):
        repo, cfg, base, head, marker_a, marker_b = self.build()
        first = self.run_tool(repo, cfg, "--range", f"{base}..{head}")
        self.assertEqual(first.returncode, 0, first.stderr + "\n" + first.stdout)
        self.assertTrue(marker_a.exists())
        marker_a.unlink()
        marker_b.unlink(missing_ok=True)
        second = self.run_tool(repo, cfg, "--range", f"{base}..{head}")
        self.assertEqual(second.returncode, 0, second.stderr + "\n" + second.stdout)
        self.assertFalse(marker_a.exists(), "test_one re-ran despite per-file cache")
        self.assertFalse(marker_b.exists())
        self.assertIn("all 1 test files taken ready", second.stdout)

class ContainerModuleResolution(ToolTestCase):
    """Contract item 4: resolving container modules by direct and indirect mention."""

    def container_config(self):
        return {
            "suites": {"container": {"cmd": [sys.executable, "-c", "pass"], "container_modules": True}},
            "order": ["container"],
            "rules": [{"glob": "container/**", "suites": ["container"]}],
            "ignore": [],
        }

    def test_direct_test_file_change_maps_to_its_own_module(self):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.container_config())
        write(repo, "container/test_foo.py", "pass\n")
        write(repo, "container/test_bar.py", "pass\n")
        base = self.commit_all(repo, "base")
        write(repo, "container/test_foo.py", "pass  # changed\n")
        head = self.commit_all(repo, "change foo")
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.container_line(result.stdout), "test_foo")

    def test_firmware_change_maps_via_direct_and_transitive_mentions(self):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.container_config())
        write(repo, "container/firmware/fw1.bin", "FW1-INITIAL")
        write(repo, "container/firmware/fw2.bin", "depends on fw1.bin")
        write(repo, "container/test_direct.py", "# uses fw1.bin\npass\n")
        write(repo, "container/test_indirect.py", "# loads fw2.bin\npass\n")
        write(repo, "container/test_unrelated.py", "pass\n")
        base = self.commit_all(repo, "base")
        write(repo, "container/firmware/fw1.bin", "FW1-CHANGED")
        head = self.commit_all(repo, "change fw1")
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr)
        modules = set(self.container_line(result.stdout).split())
        self.assertEqual(modules, {"test_direct", "test_indirect"})

    def test_change_of_a_file_in_the_suite_command_takes_all_modules(self):
        repo = self.make_repo()
        config = self.container_config()
        config["suites"]["container"]["cmd"] = [sys.executable, "container/run_tests.py"]
        cfg = self.write_config(repo, config)
        write(repo, "container/run_tests.py", "pass\n")
        write(repo, "container/test_run_tests.py", "# checks run_tests.py\npass\n")
        write(repo, "container/test_other.py", "pass\n")
        base = self.commit_all(repo, "base")
        write(repo, "container/run_tests.py", "pass  # changed\n")
        head = self.commit_all(repo, "change runner")
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.container_line(result.stdout), "all")

class RunExecution(ToolTestCase):
    """Contract item 5: the OK/FAIL/SKIP lines, the result and passing modules to the suite."""

    MISSING_VAR = "TEST_AFFECTED_CONTRACT_MISSING_VAR_9f3c"

    def setUp(self):
        super().setUp()
        self.assertNotIn(self.MISSING_VAR, os.environ)

    def test_ok_fail_skip_lines_and_fail_verdict(self):
        repo = self.make_repo()
        config = {
            "suites": {
                "passes": {"cmd": [sys.executable, "-c", "pass"]},
                "fails": {"cmd": [sys.executable, "-c", "import sys; sys.exit(7)"]},
                "skips": {
                    "cmd": [sys.executable, "-c", "pass"],
                    "needs_env": self.MISSING_VAR,
                },
            },
            "order": ["passes", "fails", "skips"],
            "rules": [{"glob": "src/**", "suites": ["passes", "fails", "skips"]}],
            "ignore": [],
        }
        cfg = self.write_config(repo, config)
        write(repo, "src/trigger.txt", "1")
        base = self.commit_all(repo, "base")
        write(repo, "src/trigger.txt", "2")
        head = self.commit_all(repo, "trigger")

        result = self.run_tool(repo, cfg, "--all")
        self.assertEqual(result.returncode, 1, result.stdout)
        lines = result.stdout.splitlines()
        self.assertTrue(self.has_line(result.stdout, r"^OK\s+passes\b"), lines)
        self.assertTrue(self.has_line(result.stdout, r"^FAIL\s+fails\s+exit\s+7\b"), lines)
        self.assertTrue(
            self.has_line(result.stdout, rf"^SKIP\s+skips\s+no\s+{re.escape(self.MISSING_VAR)}\b"), lines,
        )
        self.assertEqual(lines[-1], f"RESULT FAIL {head[:12]}")

    def test_skip_does_not_redden_the_verdict(self):
        repo = self.make_repo()
        config = {
            "suites": {
                "passes": {"cmd": [sys.executable, "-c", "pass"]},
                "skips": {
                    "cmd": [sys.executable, "-c", "pass"],
                    "needs_env": self.MISSING_VAR,
                },
            },
            "order": ["passes", "skips"],
            "rules": [{"glob": "src/**", "suites": ["passes", "skips"]}],
            "ignore": [],
        }
        cfg = self.write_config(repo, config)
        write(repo, "src/trigger.txt", "1")
        base = self.commit_all(repo, "base")
        write(repo, "src/trigger.txt", "2")
        head = self.commit_all(repo, "trigger")

        result = self.run_tool(repo, cfg, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stdout)
        lines = result.stdout.splitlines()
        self.assertTrue(
            self.has_line(result.stdout, rf"^SKIP\s+skips\s+no\s+{re.escape(self.MISSING_VAR)}\b"), lines,
        )
        self.assertEqual(lines[-1], f"RESULT OK {head[:12]}")

    def test_container_modules_are_passed_as_trailing_arguments(self):
        repo = self.make_repo()
        marker = self.tmp / "argv-marker.txt"
        record_argv = (
            "import sys, pathlib; "
            f"pathlib.Path({str(marker)!r}).write_text(','.join(sys.argv[1:]))"
        )
        config = {
            "suites": {
                "container": {"cmd": [sys.executable, "-c", record_argv], "container_modules": True},
            },
            "order": ["container"],
            "rules": [{"glob": "container/**", "suites": ["container"]}],
            "ignore": [],
        }
        cfg = self.write_config(repo, config)
        write(repo, "container/test_mod1.py", "pass\n")
        base = self.commit_all(repo, "base")
        write(repo, "container/test_mod1.py", "pass  # changed\n")
        head = self.commit_all(repo, "change mod1")

        result = self.run_tool(repo, cfg, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(self.has_line(result.stdout, r"^OK\s+container\b"))
        self.assertTrue(marker.exists())
        self.assertEqual(marker.read_text(), "test_mod1")


class Gates(ToolTestCase):
    """Gates (gates of the config) go before the other suites of the plan; red ones — the others do not start."""

    def gated_repo(self, gate_code, **extra):
        repo = self.make_repo()
        marker = self.tmp / "gate-done"
        gate = "import pathlib, sys; pathlib.Path(%r).write_text('1'); print('FAIL: test_x (m.Case)' if %d else " \
               "'Ran 1 test in 0.0s'); sys.exit(%d)" % (str(marker), gate_code, gate_code)
        after = "import pathlib, sys; sys.exit(0 if pathlib.Path(%r).exists() else 9)" % str(marker)
        config = {
            "suites": {"gate": {"cmd": [sys.executable, "-c", gate]},
                       "alpha": {"cmd": [sys.executable, "-c", after]},
                       "beta": {"cmd": [sys.executable, "-c", after]}},
            "order": ["alpha", "beta", "gate"],
            "gates": ["gate"],
            "rules": [{"glob": "src/**", "suites": ["gate", "alpha", "beta"]}],
            "ignore": [],
        }
        config.update(extra)
        cfg = self.write_config(repo, config)
        write(repo, "src/trigger.txt", "1")
        self.commit_all(repo, "base")
        write(repo, "src/trigger.txt", "2")
        self.commit_all(repo, "trigger")
        return repo, cfg

    def run_tool(self, repo, config_path, *args, timeout=20, env=None):
        return super().run_tool(repo, config_path, *args, timeout=timeout,
                                env=dict({"TEST_AFFECTED_PARALLEL": "3"}, **(env or {})))

    def test_red_gate_keeps_the_other_suites_from_starting_and_names_it(self):
        repo, cfg = self.gated_repo(1)
        result = self.run_tool(repo, cfg, "--range", "HEAD~1..HEAD")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertTrue(self.has_line(result.stdout, r"^FAIL\s+gate\b"), result.stdout)
        self.assertFalse(self.has_line(result.stdout, r"^(OK|FAIL)\s+(alpha|beta)\b"), result.stdout)
        self.assertIn("gates red — gate: not run — alpha, beta", result.stdout)

    def test_green_gate_finishes_before_the_other_suites_start(self):
        repo, cfg = self.gated_repo(0)
        result = self.run_tool(repo, cfg, "--range", "HEAD~1..HEAD")
        self.assertEqual(result.returncode, 0, result.stdout)
        ran = [line.split()[1] for line in result.stdout.splitlines() if line.startswith("OK ")]
        self.assertEqual(ran[0], "gate", result.stdout)
        self.assertEqual(sorted(ran[1:]), ["alpha", "beta"], result.stdout)

class StatusReporting(ToolTestCase):
    """Contract item 6: --status before and after a run."""

    def test_status_before_any_run(self):
        repo = self.make_repo()
        cfg = self.write_config(
            repo,
            {"suites": {}, "order": [], "rules": [], "ignore": []},
        )
        self.commit_all(repo, "base")
        result = self.run_tool(repo, cfg, "--status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "no runs in this working tree yet")

    def test_status_reports_full_sha_and_last_verdict(self):
        repo = self.make_repo()
        config = {
            "suites": {"passes": {"cmd": [sys.executable, "-c", "pass"]}},
            "order": ["passes"],
            "rules": [{"glob": "src/**", "suites": ["passes"]}],
            "ignore": [],
        }
        cfg = self.write_config(repo, config)
        write(repo, "src/trigger.txt", "1")
        base = self.commit_all(repo, "base")
        write(repo, "src/trigger.txt", "2")
        head = self.commit_all(repo, "trigger")
        run = self.run_tool(repo, cfg, "--range", f"{base}..{head}")
        self.assertEqual(run.returncode, 0, run.stdout)

        status = self.run_tool(repo, cfg, "--status")
        self.assertEqual(status.returncode, 0, status.stderr)
        lines = status.stdout.splitlines()
        self.assertIn(head, lines[0])
        self.assertEqual(lines[-1], f"RESULT OK {head[:12]}")


class MergeMode(ToolTestCase):
    """--merge: on a merge commit — only the suites that both sides touch since the merge base."""

    CONFIG = {
        "suites": {name: {"cmd": [sys.executable, "-c", "print('Ran 1 test in 0.0s')"]}
                   for name in ("alpha", "beta", "gamma")},
        "order": ["alpha", "beta", "gamma"],
        "rules": [{"glob": "a/**", "suites": ["alpha"]}, {"glob": "b/**", "suites": ["beta"]},
                  {"glob": "c/**", "suites": ["gamma"]}],
        "ignore": [],
    }

    def merged_repo(self, first, second):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.CONFIG)
        write(repo, "README", "base")
        self.commit_all(repo, "base")
        git(repo, "branch", "side")
        for path in first:
            write(repo, path, "main")
        self.commit_all(repo, "main side")
        git(repo, "checkout", "-q", "side")
        for path in second:
            write(repo, path, "side")
        self.commit_all(repo, "other side")
        git(repo, "checkout", "-q", "-")
        git(repo, "merge", "-q", "--no-ff", "--no-edit", "side")
        return repo, cfg

    def test_only_suites_touched_by_both_sides_are_planned(self):
        repo, cfg = self.merged_repo(["a/x", "b/x"], ["b/y", "c/y"])
        result = self.run_tool(repo, cfg, "--merge", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.suite_line(result.stdout), ["beta"])

    def test_disjoint_sides_plan_nothing(self):
        repo, cfg = self.merged_repo(["a/x"], ["c/y"])
        result = self.run_tool(repo, cfg, "--merge", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.suite_line(result.stdout), [])

    def test_run_executes_only_the_common_suites(self):
        repo, cfg = self.merged_repo(["a/x", "b/x"], ["a/y", "b/y", "c/y"])
        result = self.run_tool(repo, cfg, "--merge")
        self.assertEqual(result.returncode, 0, result.stderr)
        ran = [line.split()[1] for line in result.stdout.splitlines() if line.startswith("OK ")]
        self.assertEqual(ran, ["alpha", "beta"])
        self.assertTrue(self.has_line(result.stdout, r"^RESULT OK "), result.stdout)

    def test_red_common_suite_stops_the_merge_run(self):
        failing = {"cmd": [sys.executable, "-c", "print('FAIL: test_x (m.Case)'); raise SystemExit(1)"]}
        config = dict(self.CONFIG, suites=dict(self.CONFIG["suites"], alpha=failing))
        repo = self.make_repo()
        cfg = self.write_config(repo, config)
        write(repo, "README", "base")
        self.commit_all(repo, "base")
        git(repo, "branch", "side")
        for path in ("a/x", "b/x"):
            write(repo, path, "main")
        self.commit_all(repo, "main side")
        git(repo, "checkout", "-q", "side")
        for path in ("a/y", "b/y"):
            write(repo, path, "side")
        self.commit_all(repo, "other side")
        git(repo, "checkout", "-q", "-")
        git(repo, "merge", "-q", "--no-ff", "--no-edit", "side")
        result = self.run_tool(repo, cfg, "--merge")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertTrue(self.has_line(result.stdout, r"^FAIL\s+alpha\b"), result.stdout)
        self.assertFalse(self.has_line(result.stdout, r"^(OK|FAIL)\s+beta\b"), result.stdout)
        self.assertIn("stopped at the first red suite: killed — none; not run — beta", result.stdout)

    def test_head_that_is_not_a_merge_is_refused(self):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.CONFIG)
        write(repo, "a/x", "1")
        self.commit_all(repo, "one")
        write(repo, "b/x", "2")
        self.commit_all(repo, "two")
        result = self.run_tool(repo, cfg, "--merge", "--dry-run")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("--merge", result.stderr)


if __name__ == "__main__":
    unittest.main()
