"""Choosing suites by the diff: rules, renames, the three-dot range."""
import shutil
import unittest
from affected_support import (
    PASS_CMD,
    ScopeTestCase,
    git,
    setUpModule,
    write,
)


IDENTITY_TOKEN = "APPLY_" + "IDENTITY"


def simple_config(rules, ignore=(), names=("alpha", "beta", "gamma")):
    return {
        "suites": {name: {"cmd": PASS_CMD} for name in names},
        "order": list(names),
        "rules": rules,
        "ignore": list(ignore),
    }


class RenameSelection(ScopeTestCase):
    """Contract item 1: a rename selects the suites of both the old and the new path."""

    BODY = "".join(f"line {i}\n" for i in range(30))

    def config(self):
        return simple_config(
            [{"glob": "src/a/**", "suites": ["alpha"]}, {"glob": "src/b/**", "suites": ["beta"]}],
            ignore=["docs/**"],
        )

    def plan_after_rename(self, old, new):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.config())
        write(repo, old, self.BODY)
        base = self.commit_all(repo, "base")
        (repo / new).parent.mkdir(parents=True, exist_ok=True)
        git(repo, "mv", old, new)
        head = self.commit_all(repo, "rename")
        renames = git(repo, "diff", "--name-status", "-M", f"{base}..{head}").stdout
        self.assertTrue(renames.startswith("R"), renames)
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.suite_line(result.stdout)

    def test_rename_between_two_rule_dirs_selects_both_suites(self):
        self.assertEqual(self.plan_after_rename("src/a/f.txt", "src/b/f.txt"), ["alpha", "beta"])

    def test_rename_out_of_a_rule_dir_still_selects_the_old_path_suite(self):
        self.assertEqual(self.plan_after_rename("src/a/f.txt", "elsewhere/f.txt"), ["alpha"])

class DiffMatchesRule(ScopeTestCase):
    """Contract item 2: a rule with diff_matches fires only on a diff with a matching line."""

    def token_config(self, pattern="TOKEN", glob="src/**", despite_ignore=None, ignore=()):
        rule = {"glob": glob, "suites": ["alpha"], "diff_matches": pattern}
        if despite_ignore is not None:
            rule["despite_ignore"] = despite_ignore
        return simple_config([rule], ignore=ignore, names=("alpha",))

    def planned(self, before, after, path="src/f.txt", **config_args):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.token_config(**config_args))
        if before is not None:
            write(repo, path, before)
        else:
            write(repo, "README", "base")
        base = self.commit_all(repo, "base")
        if after is None:
            git(repo, "rm", "-q", path)
        else:
            write(repo, path, after)
        head = self.commit_all(repo, "change")
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.suite_line(result.stdout)

    def test_added_token_line_selects_the_suite(self):
        self.assertEqual(self.planned("one\ntwo\n", "one\ntwo\nx TOKEN\n"), ["alpha"])

    def test_removed_token_line_selects_the_suite(self):
        self.assertEqual(self.planned("one\nx TOKEN\ntwo\n", "one\ntwo\n"), ["alpha"])

    def test_change_on_a_line_without_the_token_does_not_select_the_suite(self):
        self.assertEqual(self.planned("one\nx TOKEN\ntwo\n", "one\nx TOKEN\nthree\n"), [])

    def test_new_file_with_the_token_selects_the_suite(self):
        self.assertEqual(self.planned(None, "x TOKEN\n"), ["alpha"])

    def test_deleted_file_with_the_token_selects_the_suite(self):
        self.assertEqual(self.planned("one\nx TOKEN\n", None), ["alpha"])

    def test_ignored_path_with_the_token_is_seen_with_despite_ignore(self):
        plan = self.planned(None, "x TOKEN\n", path="docs/n.txt", glob="docs/**",
                            despite_ignore=True, ignore=["docs/**"])
        self.assertEqual(plan, ["alpha"])

class DiffMatchesInMergeMode(ScopeTestCase):
    """Contract item 2: in --merge a diff_matches rule sees the diff of each side from the merge base."""

    ROWS = [f"row {i}\n" for i in range(20)]

    def setUp(self):
        super().setUp()
        self.config = simple_config(
            [{"glob": "src/**", "suites": ["alpha"], "diff_matches": "TOKEN"}], names=("alpha",))

    def merged(self, main_files, side_files, base_files=None):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.config)
        write(repo, "README", "base")
        for path, text in (base_files or {}).items():
            write(repo, path, text)
        self.commit_all(repo, "base")
        git(repo, "branch", "side")
        for path, text in main_files.items():
            write(repo, path, text)
        self.commit_all(repo, "main side")
        git(repo, "checkout", "-q", "side")
        for path, text in side_files.items():
            write(repo, path, text)
        self.commit_all(repo, "other side")
        git(repo, "checkout", "-q", "-")
        git(repo, "merge", "-q", "--no-ff", "--no-edit", "side")
        result = self.run_tool(repo, cfg, "--merge", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.suite_line(result.stdout)

    def test_token_on_both_sides_selects_the_suite(self):
        self.assertEqual(self.merged({"src/m.txt": "x TOKEN\n"}, {"src/s.txt": "y TOKEN\n"}), ["alpha"])

    def test_token_on_one_side_only_does_not_select_the_suite(self):
        self.assertEqual(self.merged({"src/m.txt": "x TOKEN\n"}, {"src/s.txt": "y plain\n"}), [])

class ContainerModulesFromOutsidePaths(ScopeTestCase):
    """Contract item 3: container modules for a path outside container/ — by the mention of its name in the tests."""

    def config(self):
        return {
            "suites": {"container": {"cmd": PASS_CMD, "container_modules": True},
                       "alpha": {"cmd": PASS_CMD}},
            "order": ["alpha", "container"],
            "rules": [
                {"glob": "container/**", "suites": ["container"]},
                {"glob": "node/lib/identity-fetch", "suites": ["container"]},
                {"glob": "node/lib/sub/**", "suites": ["container"]},
                {"glob": "other/**", "suites": ["alpha"]},
            ],
            "ignore": [],
        }

    def plan(self, tests, changed):
        repo = self.make_repo()
        cfg = self.write_config(repo, self.config())
        for name, text in tests.items():
            write(repo, f"container/{name}.py", text)
        for path in changed:
            write(repo, path, "1")
        base = self.commit_all(repo, "base")
        for path in changed:
            write(repo, path, "2")
        head = self.commit_all(repo, "change")
        result = self.run_tool(repo, cfg, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_outside_path_maps_to_the_tests_that_mention_its_file_name(self):
        out = self.plan({"test_identity_conf": "X = 'identity-fetch'\n", "test_other": "pass\n"},
                        ["node/lib/identity-fetch"])
        self.assertEqual(self.suite_line(out), ["container"])
        self.assertEqual(self.container_line(out), "test_identity_conf")

    def test_nobody_mentioning_the_path_gives_all_modules(self):
        out = self.plan({"test_a": "pass\n", "test_b": "pass\n"}, ["node/lib/identity-fetch"])
        self.assertEqual(self.container_line(out), "all")

class ThreeDotRange(ScopeTestCase):
    """Contract item 4: A...B takes only the changes from the merge base."""

    def diverged(self):
        repo = self.make_repo()
        cfg = self.write_config(repo, simple_config(
            [{"glob": "src/a/**", "suites": ["alpha"]}, {"glob": "src/b/**", "suites": ["beta"]}],
            names=("alpha", "beta")))
        write(repo, "README", "base")
        self.commit_all(repo, "base")
        main = self.current_branch(repo)
        git(repo, "branch", "other")
        write(repo, "src/a/f.txt", "1")
        self.commit_all(repo, "main side")
        git(repo, "checkout", "-q", "other")
        write(repo, "src/b/f.txt", "1")
        self.commit_all(repo, "other side")
        git(repo, "checkout", "-q", main)
        return repo, cfg

    def test_three_dots_take_only_the_changes_of_the_right_side(self):
        repo, cfg = self.diverged()
        result = self.run_tool(repo, cfg, "--dry-run", "--range", "HEAD...other")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.suite_line(result.stdout), ["beta"])


if __name__ == "__main__":
    unittest.main()
