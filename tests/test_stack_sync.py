#!/usr/bin/env python3
"""Keeping our PR stacks up to date: a PR whose base moved on gets the base merged in (an ordinary merge, checked,
pushed), lower PRs first; a conflict or a failed check goes to a worker once; an approved PR is left alone unless
GitHub needs it updated (behind the release, or in conflict)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import stack_sync  # noqa: E402


def pr(number, head, base, decision=None, state="BLOCKED", oid=None):
    return {"number": number, "headRefName": head, "baseRefName": base, "reviewDecision": decision,
            "mergeStateStatus": state, "isDraft": False, "title": f"PR {number}", "headRefOid": oid}


class Order(unittest.TestCase):
    def test_lower_prs_come_first(self):
        prs = [pr(3, "c", "b"), pr(1, "a", "release"), pr(2, "b", "a"), pr(9, "z", "release")]
        self.assertEqual([p["number"] for p in stack_sync.bottom_up(prs)], [1, 9, 2, 3])


class Needs(unittest.TestCase):
    def test_up_to_date_needs_nothing(self):
        self.assertFalse(stack_sync.needs(pr(1, "a", "release"), behind=False))

    def test_behind_a_pr_of_ours_and_not_approved_is_synced(self):
        self.assertTrue(stack_sync.needs(pr(2, "b", "a"), behind=True, stacked=True))

    def test_behind_the_release_is_synced_only_when_github_needs_it(self):
        # a release that moved on does not touch every PR of ours: only a conflict or a required update does
        self.assertFalse(stack_sync.needs(pr(1, "a", "release"), behind=True))
        self.assertTrue(stack_sync.needs(pr(1, "a", "release", state="DIRTY"), behind=True))
        self.assertTrue(stack_sync.needs(pr(1, "a", "release", state="BEHIND"), behind=True))

    def test_an_approved_pr_on_a_moved_lower_pr_of_ours_is_synced(self):
        self.assertTrue(stack_sync.needs(pr(1, "a", "b", decision="APPROVED", state="CLEAN"), behind=True, stacked=True))

    def test_an_approved_pr_on_a_moved_release_is_synced_only_when_github_needs_it(self):
        self.assertFalse(stack_sync.needs(pr(1, "a", "release", decision="APPROVED", state="CLEAN"), behind=True))
        self.assertTrue(stack_sync.needs(pr(1, "a", "b", decision="APPROVED", state="BEHIND"), behind=True))
        self.assertTrue(stack_sync.needs(pr(1, "a", "b", decision="APPROVED", state="DIRTY"), behind=True))

    def test_a_draft_is_left_alone(self):
        self.assertFalse(stack_sync.needs(dict(pr(1, "a", "release"), isDraft=True), behind=True))


class Git:
    """A fake of the git work: which merges conflict, which checks fail, what was pushed."""
    def __init__(self, behind=(), conflicts=(), failing=()):
        self.behind, self.conflicts, self.failing = set(behind), set(conflicts), set(failing)
        self.pushed, self.tasks = [], []

    def is_behind(self, p):
        return p["headRefName"] in self.behind

    def merge_and_check(self, p):
        if p["headRefName"] in self.conflicts:
            return "conflict", "x.ts"
        if p["headRefName"] in self.failing:
            return "check", "lint failed"
        return "ok", ""

    def push(self, p):
        self.pushed.append(p["number"])
        # pushing a lower PR moves the base of the PR above it
        for head, base in (("a", "b"),):
            if p["headRefName"] == head:
                self.behind.add(base)

    def start_task(self, p, why, detail):
        self.tasks.append((p["number"], why))


class Run(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp()) / "stack-sync.json"
        self.notes = []

    def run_once(self, prs, git, busy=()):
        return stack_sync.run(prs, git, self.notes.append, self.state, busy=set(busy))

    def test_a_clean_merge_is_pushed_and_the_pr_above_follows_in_the_same_pass(self):
        git = Git(behind={"a"})
        prs = [pr(2, "b", "a"), pr(1, "a", "release", state="DIRTY")]
        self.assertEqual(self.run_once(prs, git), {1: "synced", 2: "synced"})
        self.assertEqual(git.pushed, [1, 2])

    def test_an_approved_upper_pr_follows_a_lower_pr_that_moved(self):
        git = Git(behind={"a", "b"})
        prs = [pr(2, "b", "a", decision="APPROVED", state="CLEAN"), pr(1, "a", "release", state="DIRTY")]
        self.assertEqual(self.run_once(prs, git), {1: "synced", 2: "synced"})
        self.assertEqual(git.pushed, [1, 2])

    def test_an_approved_pr_on_a_moved_release_is_left_alone(self):
        git = Git(behind={"a"})
        self.assertEqual(self.run_once([pr(1, "a", "release", decision="APPROVED", state="CLEAN")], git), {})
        self.assertEqual(git.pushed, [])

    def test_a_conflict_goes_to_a_worker_once(self):
        git = Git(behind={"a"}, conflicts={"a"})
        self.run_once([pr(1, "a", "release", state="DIRTY")], git)
        self.run_once([pr(1, "a", "release", state="DIRTY")], git)
        self.assertEqual((git.pushed, git.tasks), ([], [(1, "conflict")]))

    def test_a_conflict_after_the_head_moved_goes_to_a_worker_again(self):
        # the worker's merge moved the head, then the base moved again before a pass saw the PR not behind
        git = Git(behind={"a"}, conflicts={"a"})
        self.run_once([pr(1, "a", "release", state="DIRTY", oid="h1")], git)
        self.run_once([pr(1, "a", "release", state="DIRTY", oid="h1")], git)
        self.assertEqual(git.tasks, [(1, "conflict")])
        self.run_once([pr(1, "a", "release", state="DIRTY", oid="h2")], git)
        self.assertEqual(git.tasks, [(1, "conflict"), (1, "conflict")])

    def test_a_failed_check_after_the_merge_goes_to_a_worker_and_nothing_is_pushed(self):
        git = Git(behind={"a"}, failing={"a"})
        self.assertEqual(self.run_once([pr(1, "a", "release", state="DIRTY")], git), {1: "task"})
        self.assertEqual((git.pushed, git.tasks), ([], [(1, "check")]))

    def test_a_pass_that_starts_while_another_runs_touches_nothing(self):
        """Two passes share one scratch tree: the second must not merge or push while the first holds it (the
        first's push would send the commit the second left in the tree to the wrong branch)."""
        outer, inner = Git(behind={"a"}), Git(behind={"a"})
        seen = []
        merge = outer.merge_and_check

        def merge_while_another_pass_starts(p):
            seen.append(self.run_once([pr(1, "a", "release", state="DIRTY")], inner))
            return merge(p)
        outer.merge_and_check = merge_while_another_pass_starts
        self.run_once([pr(1, "a", "release", state="DIRTY")], outer)
        self.assertEqual((seen, inner.pushed, outer.pushed), ([{}], [], [1]))

    def test_the_lock_is_free_again_after_a_pass(self):
        git = Git(behind={"a"})
        self.run_once([pr(1, "a", "release", state="DIRTY")], git)
        self.assertEqual(self.run_once([pr(1, "a", "release", state="DIRTY")], Git(behind={"a"})), {1: "synced"})

    def test_a_branch_a_run_works_on_is_skipped(self):
        git = Git(behind={"a"})
        self.assertEqual(self.run_once([pr(1, "a", "release", state="DIRTY")], git, busy={"a"}), {})
        self.assertEqual(git.pushed, [])


def sh(cwd, *args):
    import subprocess
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class RealGitOnARepo(unittest.TestCase):
    """The real merge work against a local origin: a clean merge is checked and pushed as a fast-forward, a
    conflict is aborted and named."""

    def setUp(self):
        from types import SimpleNamespace
        d = Path(tempfile.mkdtemp())
        self.origin, self.repo = d / "origin.git", d / "repo"
        sh(d, "init", "-q", "--bare", "-b", "release", str(self.origin))
        self.repo.mkdir()
        sh(self.repo, "init", "-q", "-b", "release")
        for k, v in (("user.name", "t"), ("user.email", "t@e")):
            sh(self.repo, "config", k, v)
        (self.repo / "a.txt").write_text("1\n")
        sh(self.repo, "add", "a.txt")
        sh(self.repo, "commit", "-q", "-m", "base")
        sh(self.repo, "remote", "add", "origin", str(self.origin))
        sh(self.repo, "push", "-q", "origin", "release")
        sh(self.repo, "checkout", "-q", "-b", "feat")
        (self.repo / "b.txt").write_text("feature\n")
        sh(self.repo, "add", "b.txt")
        sh(self.repo, "commit", "-q", "-m", "feature")
        sh(self.repo, "push", "-q", "origin", "feat")
        sh(self.repo, "checkout", "-q", "release")
        self.project = SimpleNamespace(name="p", repo=str(self.repo), prepare=None, verify="test -f a.txt")
        self.tasks = []
        self.git = stack_sync.RealGit(self.project, lambda pr, why, detail: self.tasks.append(why))
        self.pr = pr(5, "feat", "release")

    def release_gets(self, text):
        (self.repo / "a.txt").write_text(text)
        sh(self.repo, "commit", "-q", "-am", "release moves")
        sh(self.repo, "push", "-q", "origin", "release")

    def test_a_clean_merge_is_checked_and_pushed(self):
        self.assertFalse(self.git.is_behind(self.pr))
        self.release_gets("2\n")
        self.assertTrue(self.git.is_behind(self.pr))
        self.assertEqual(self.git.merge_and_check(self.pr), ("ok", ""))
        self.git.push(self.pr)
        self.assertFalse(self.git.is_behind(self.pr))
        self.assertEqual(sh(self.origin, "show", "feat:a.txt"), "2")

    def run_of_the_branch(self):
        from singlepane.core import kanban_run
        state = kanban_run.state_dir_of(self.repo)
        (state / "kanban").mkdir(parents=True, exist_ok=True)
        (state / "kanban" / "r-1.json").write_text(json.dumps({"id": "r-1", "branch": "feat"}))
        (state / "kanban" / "r-2.json").write_text(json.dumps({"id": "r-2", "branch": "other"}))
        return state

    def recorded(self, state, run):
        return json.loads((state / "kanban" / f"{run}.json").read_text()).get("base_merges")

    def test_a_pushed_base_merge_is_recorded_on_the_runs_of_the_branch(self):
        state = self.run_of_the_branch()
        self.release_gets("2\n")
        base = sh(self.repo, "rev-parse", "release")
        first = sh(self.repo, "rev-parse", "origin/feat")
        self.assertEqual(self.git.merge_and_check(self.pr), ("ok", ""))
        self.git.push(self.pr)
        pushed = sh(self.origin, "rev-parse", "feat")
        [record] = self.recorded(state, "r-1")
        self.assertEqual({k: record[k] for k in ("commit", "parents", "conflicts", "regenerated", "base", "base_head")},
                         {"commit": pushed, "parents": [first, base], "conflicts": False, "regenerated": False,
                          "base": "release", "base_head": base})
        self.assertIsNone(self.recorded(state, "r-2"))

    def test_a_merge_that_is_not_pushed_records_nothing(self):
        state = self.run_of_the_branch()
        self.release_gets("2\n")
        self.git.merge_and_check(self.pr)
        self.assertIsNone(self.recorded(state, "r-1"))

    def test_the_push_sends_the_checked_commit_even_when_the_tree_moved_on(self):
        """Another pass may leave its own commit in the shared tree between the check and the push: `HEAD` would
        then go to this PR's branch (PR #498 reached its base this way)."""
        self.release_gets("2\n")
        self.assertEqual(self.git.merge_and_check(self.pr), ("ok", ""))
        checked = sh(self.git.tree, "rev-parse", "HEAD")
        (self.git.tree / "c.txt").write_text("another pass\n")
        sh(self.git.tree, "add", "c.txt")
        sh(self.git.tree, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "-m", "left by another pass")
        self.git.push(self.pr)
        self.assertEqual(sh(self.origin, "rev-parse", "feat"), checked)

    def test_a_conflict_is_aborted_and_named(self):
        sh(self.repo, "checkout", "-q", "feat")
        (self.repo / "a.txt").write_text("feat side\n")
        sh(self.repo, "commit", "-q", "-am", "feat edits a")
        sh(self.repo, "push", "-q", "origin", "feat")
        sh(self.repo, "checkout", "-q", "release")
        self.release_gets("release side\n")
        self.assertEqual(self.git.merge_and_check(self.pr), ("conflict", "a.txt"))
        self.assertEqual(sh(self.git.tree, "status", "--porcelain"), "")


class RealGitRegenerates(RealGitOnARepo):
    """A conflict only in a generated file is finished by its command; anything else goes to the worker."""

    def setUp(self):
        super().setUp()
        self.project.regenerate_on_conflict = ({"paths": ("pnpm-lock.yaml",), "command": "echo regenerated > pnpm-lock.yaml"},)
        sh(self.repo, "checkout", "-q", "feat")
        (self.repo / "pnpm-lock.yaml").write_text("feat lock\n")
        (self.repo / "src.py").write_text("feat src\n")
        sh(self.repo, "add", "pnpm-lock.yaml", "src.py")
        sh(self.repo, "commit", "-qm", "feat adds lock and source")
        sh(self.repo, "push", "-q", "origin", "feat")
        sh(self.repo, "checkout", "-q", "release")

    def release_adds(self, *names):
        for name in names:
            (self.repo / name).write_text("release side\n")
        sh(self.repo, "add", *names)
        sh(self.repo, "commit", "-qm", "release adds")
        sh(self.repo, "push", "-q", "origin", "release")

    def test_a_lock_only_conflict_is_regenerated_checked_and_pushed(self):
        self.release_adds("pnpm-lock.yaml")
        self.assertEqual(self.git.merge_and_check(self.pr), ("ok", ""))
        self.git.push(self.pr)
        self.assertFalse(self.git.is_behind(self.pr))
        self.assertEqual(sh(self.origin, "show", "feat:pnpm-lock.yaml"), "regenerated")

    def test_a_lock_and_a_source_conflict_goes_to_the_worker(self):
        self.release_adds("pnpm-lock.yaml", "src.py")
        self.assertEqual(self.git.merge_and_check(self.pr), ("conflict", "pnpm-lock.yaml, src.py"))
        self.assertEqual(sh(self.git.tree, "status", "--porcelain"), "")

    def test_a_regenerated_conflict_is_recorded_as_one(self):
        state = self.run_of_the_branch()
        self.release_adds("pnpm-lock.yaml")
        self.git.merge_and_check(self.pr)
        self.git.push(self.pr)
        [record] = self.recorded(state, "r-1")
        self.assertEqual((record["conflicts"], record["regenerated"]), (True, True))

    def test_a_failing_command_goes_to_the_worker(self):
        self.project.regenerate_on_conflict = ({"paths": ("pnpm-lock.yaml",), "command": "exit 1"},)
        self.release_adds("pnpm-lock.yaml")
        self.assertEqual(self.git.merge_and_check(self.pr), ("conflict", "pnpm-lock.yaml"))
        self.assertEqual(sh(self.git.tree, "status", "--porcelain"), "")

    def test_a_failing_check_after_the_regeneration_goes_to_the_worker_and_nothing_is_pushed(self):
        self.project.verify = "false"
        self.release_adds("pnpm-lock.yaml")
        self.assertEqual(self.git.merge_and_check(self.pr)[0], "check")


class Projects(unittest.TestCase):
    def test_only_projects_that_deliver_by_pull_request_have_stacks_to_sync(self):
        from types import SimpleNamespace
        from singlepane import cli
        machine = SimpleNamespace(projects={
            "pr": SimpleNamespace(name="pr", delivery="pr"), "push": SimpleNamespace(name="push", delivery="push"),
            "preview": SimpleNamespace(name="preview", delivery="preview")})
        self.assertEqual([p.name for p in cli.pr_projects(machine)], ["pr"])


if __name__ == "__main__":
    unittest.main()
