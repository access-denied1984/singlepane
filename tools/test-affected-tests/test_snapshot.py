"""The tree copy (snapshot) of `tools/test-affected`: signature, environments, placement, logs, cleanup."""
import json
import os
import re
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from affected_support import (
    IGNORES_SIGTERM,
    SnapshotTestCase,
    git,
    setUpModule,
    write,
)


SNAPSHOT_VAR = "SNAPSHOT_CONTRACT_VAR_5e1d"


SNAPSHOT_MISSING_VAR = "SNAPSHOT_CONTRACT_MISSING_VAR_5e1d"


def age_tree(path, hours):
    stamp = time.time() - hours * 3600
    for root, dirs, files in os.walk(path, topdown=False):
        for name in files + dirs:
            os.utime(os.path.join(root, name), (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp))


class SnapshotIsolation(SnapshotTestCase):
    """Contract item 1: a suite runs on the files of the checked commit, not of the working tree."""

    def gated_run(self):
        suite = self.probe(
            "a", read=["src/f"], ready=str(self.sync / "ready"), go=str(self.sync / "go"),
        )
        repo, base, head = self.committed_repo(self.config({"a": suite}))
        proc = self.launch(repo, "--range", f"{base}..{head}")
        self.wait_for(self.sync / "ready")
        path = repo / "src" / "f"
        inode = path.stat().st_ino
        with open(path, "r+", encoding="utf-8") as handle:
            handle.write("rewritten-in-place")
            handle.truncate()
        self.assertEqual(path.stat().st_ino, inode)
        other = self.commit_all(repo, "other content")
        self.assertNotEqual(other, head)
        (self.sync / "go").write_text("go")
        out = self.finish(proc)
        return repo, head, proc, out

    def test_uncommitted_edit_is_invisible_to_the_suite_and_reported(self):
        suite = self.probe("a", read=["src/f", "new.txt"])
        repo, base, head = self.committed_repo(self.config({"a": suite}))
        write(repo, "src/f", "dirty")
        write(repo, "new.txt", "untracked-new")
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stdout)
        first = self.seen("a")["reads"][0]
        self.assertEqual(first["src/f"]["text"], "head")
        self.assertIsNone(first["new.txt"])
        self.assertIn("uncommitted changes", result.stdout)
        status = self.invoke(repo, "--status")
        self.assertIn("uncommitted changes", status.stdout)

class SnapshotSignature(SnapshotTestCase):
    """Contract item 2: the last line is the signature of the commit the suites ran on."""

    def three_commits(self, suite):
        repo, base, mid = self.committed_repo(self.config({"a": suite}))
        write(repo, "src/f", "tip")
        tip = self.commit_all(repo, "tip")
        return repo, base, mid, tip

    def assert_signed(self, repo, result, sha, verdict="OK"):
        self.assertEqual(self.last_line(result.stdout), f"RESULT {verdict} {sha[:12]}")
        status = self.invoke(repo, "--status")
        lines = status.stdout.splitlines()
        self.assertTrue(lines[0].startswith(sha), lines[0])
        self.assertEqual(lines[-1], f"RESULT {verdict} {sha[:12]}")

    def range_before_head(self, separator):
        suite = self.probe("a", read=["src/f"])
        repo, base, mid, tip = self.three_commits(suite)
        result = self.invoke(repo, "--range", f"{base}{separator}{mid}")
        self.assertEqual(result.returncode, 0, result.stdout)
        seen = self.seen("a")
        self.assertEqual(seen["head"], mid)
        self.assertEqual(seen["reads"][0]["src/f"]["text"], "head")
        self.assert_signed(repo, result, mid)
        self.assertNotEqual(mid, tip)

    def test_two_dot_range_runs_on_b_even_when_b_is_not_head(self):
        self.range_before_head("..")

    def test_failing_range_is_signed_fail_with_the_checked_commit(self):
        suite = self.probe("a", exit=1)
        repo, base, mid, _ = self.three_commits(suite)
        result = self.invoke(repo, "--range", f"{base}..{mid}")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assert_signed(repo, result, mid, "FAIL")

    def test_merge_runs_on_the_merge_commit(self):
        suite = self.probe("a", read=["src/m.txt", "src/s.txt"])
        repo = self.make_repo()
        write(repo, "tools/test-affected.json", json.dumps(self.config({"a": suite})))
        write(repo, "src/f", "base")
        self.commit_all(repo, "base")
        git(repo, "branch", "side")
        write(repo, "src/m.txt", "main")
        self.commit_all(repo, "main side")
        git(repo, "checkout", "-q", "side")
        write(repo, "src/s.txt", "side")
        self.commit_all(repo, "other side")
        git(repo, "checkout", "-q", "-")
        git(repo, "merge", "-q", "--no-ff", "--no-edit", "side")
        merge = git(repo, "rev-parse", "HEAD").stdout.strip()
        result = self.invoke(repo, "--merge")
        self.assertEqual(result.returncode, 0, result.stdout)
        seen = self.seen("a")
        self.assertEqual(seen["head"], merge)
        self.assertEqual(seen["reads"][0]["src/m.txt"]["text"], "main")
        self.assertEqual(seen["reads"][0]["src/s.txt"]["text"], "side")
        self.assert_signed(repo, result, merge)

    def test_all_runs_on_head_not_on_the_dirty_tree(self):
        suite = self.probe("a", read=["src/f"])
        repo, _, head = self.committed_repo(self.config({"a": suite}))
        write(repo, "src/f", "dirty")
        result = self.invoke(repo, "--all")
        self.assertEqual(result.returncode, 0, result.stdout)
        seen = self.seen("a")
        self.assertEqual(seen["head"], head)
        self.assertEqual(seen["reads"][0]["src/f"]["text"], "head")
        self.assert_signed(repo, result, head)

    def test_range_without_dots_is_refused_and_nothing_runs(self):
        suite = self.probe("a")
        repo, _, head = self.committed_repo(self.config({"a": suite}))
        result = self.invoke(repo, "--range", head)
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertTrue(self.not_run("a"))
        self.assertNotIn("RESULT", result.stdout)


class SnapshotConfigFromCommit(SnapshotTestCase):
    """Contract item 3: without --config the plan is built by tools/test-affected.json of the checked commit."""

    def test_uncommitted_edit_of_the_config_does_not_change_the_plan(self):
        committed = self.config({"a": self.probe("a")})
        repo, base, head = self.committed_repo(committed)
        edited = self.config({"a": self.probe("a"), "b": self.probe("b")})
        write(repo, "tools/test-affected.json", json.dumps(edited))
        dry = self.invoke(repo, "--dry-run", "--range", f"{base}..{head}")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(self.suite_line(dry.stdout), ["a"])
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.seen("a")["head"], head)
        self.assertTrue(self.not_run("b"))
        self.assertFalse(self.has_line(result.stdout, r"^OK\s+b\b"), result.stdout)

    def test_config_is_taken_from_the_checked_commit_not_from_head(self):
        repo, base, mid = self.committed_repo(self.config({"old": self.probe("old")}))
        write(repo, "tools/test-affected.json", json.dumps(self.config({"new": self.probe("new")})))
        write(repo, "src/f", "tip")
        self.commit_all(repo, "tip with another config")
        result = self.invoke(repo, "--range", f"{base}..{mid}")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.seen("old")["head"], mid)
        self.assertTrue(self.not_run("new"))

class SnapshotPrepare(SnapshotTestCase):
    """Contract item 4: preparation steps run in the copy once and before the first suite that needs them."""

    PREPARE_CODE = (
        "import sys; open(sys.argv[1], 'a').write('x'); "
        "open('made.txt', 'w').write('prepared')"
    )

    def counting_step(self, **extra):
        step = {"cmd": [sys.executable, "-c", self.PREPARE_CODE, str(self.sync / "count.txt")]}
        step.update(extra)
        return step

    def test_step_runs_once_for_two_suites_and_stays_inside_the_copy(self):
        needs = {"prepare": ["p"]}
        suites = {
            "s1": {**self.probe("s1", read=["made.txt"]), **needs},
            "s2": {**self.probe("s2", read=["made.txt"]), **needs},
        }
        repo, base, head = self.committed_repo(self.config(suites, prepare={"p": self.counting_step()}))
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.sync / "count.txt").read_text(), "x")
        for name in ("s1", "s2"):
            self.assertEqual(self.seen(name)["reads"][0]["made.txt"]["text"], "prepared")
        self.assertFalse((repo / "made.txt").exists())
        self.assertEqual(git(repo, "status", "--porcelain").stdout, "")
        self.assertTrue(self.has_line(result.stdout, r"^preparation p: \d+(?:[.,]\d+)? s(?:, peak \d+ MiB)?(?:, cores \d+\.\d)?\s*$"), result.stdout)
        self.assertEqual(self.last_line(result.stdout), f"RESULT OK {head[:12]}")

    def test_failing_step_fails_every_suite_that_needs_it_and_skips_their_commands(self):
        step = {"cmd": [sys.executable, "-c",
                        "import sys; open(sys.argv[1], 'a').write('x'); print('boom-text'); sys.exit(3)",
                        str(self.sync / "count.txt")]}
        suites = {
            "s1": {**self.probe("s1"), "prepare": ["p"]},
            "free": self.probe("free"),
            "s2": {**self.probe("s2"), "prepare": ["p"]},
        }
        repo, base, head = self.committed_repo(self.config(suites, prepare={"p": step}))
        result = self.invoke(repo, "--all")
        self.assertEqual(result.returncode, 1, result.stdout)
        for name in ("s1", "s2"):
            with self.subTest(suite=name):
                line = self.fail_line(result.stdout, name)
                self.assertIn("preparation p", line)
                logs = [Path(m) for m in re.findall(r"(/\S+)", line)]
                self.assertTrue(any(p.is_file() and "boom-text" in p.read_text() for p in logs), line)
                self.assertTrue(self.not_run(name))
        self.assertEqual((self.sync / "count.txt").read_text(), "x")
        self.assertEqual(self.seen("free")["head"], head)
        self.assertEqual(self.last_line(result.stdout), f"RESULT FAIL {head[:12]}")
        self.assertEqual(self.copies_left(repo), [])

class SnapshotUntracked(SnapshotTestCase):
    """Contract item 5: files outside git are copied into the copy with the same path and mode."""

    IGNORE = ".gitignore"

    def untracked_suite(self, paths):
        return {**self.probe("a", read=list(paths)), "untracked": list(paths)}

    def test_files_are_copied_from_the_run_tree_with_their_mode_bits(self):
        paths = ["server/.env", "top.key", "creds/x"]
        modes = {"server/.env": 0o640, "top.key": 0o755, "creds/x": 0o600}
        repo, base, head = self.committed_repo(
            self.config({"a": self.untracked_suite(paths)}), files={self.IGNORE: "\n".join(paths) + "\n"},
        )
        for rel in paths:
            write(repo, rel, f"secret {rel}")
            os.chmod(repo / rel, modes[rel])
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stdout)
        reads = self.seen("a")["reads"][0]
        for rel in paths:
            with self.subTest(path=rel):
                self.assertEqual(reads[rel], {"text": f"secret {rel}", "mode": modes[rel]})

    def linked_setup(self, in_linked):
        paths = ["server/.env"]
        repo, base, head = self.committed_repo(
            self.config({"a": self.untracked_suite(paths)}), files={self.IGNORE: "server/.env\n"},
        )
        write(repo, "server/.env", "from-main")
        os.chmod(repo / "server/.env", 0o640)
        linked = self.add_worktree(repo, head)
        if in_linked:
            write(linked, "server/.env", "from-linked")
            os.chmod(linked / "server/.env", 0o600)
        self.assertEqual((linked / "server/.env").exists(), in_linked)
        return repo, linked, base, head

    def test_file_found_nowhere_fails_the_suite_and_names_the_file(self):
        repo, base, head = self.committed_repo(self.config({"a": self.untracked_suite(["absent-file.key"])}))
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("absent-file.key", self.fail_line(result.stdout, "a"))
        self.assertTrue(self.not_run("a"))
        self.assertEqual(self.last_line(result.stdout), f"RESULT FAIL {head[:12]}")
        self.assertEqual(self.copies_left(repo), [])

    def dotdot_entry_is_refused(self, entry):
        repo, base, head = self.committed_repo(
            self.config({"a": self.untracked_suite([entry])}), files={self.IGNORE: "inside.txt\n"},
        )
        (repo.parent / "outside.txt").write_text("outside")
        write(repo, "inside.txt", "inside")
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.fail_line(result.stdout, "a")
        self.assertTrue(self.not_run("a"))
        self.assertEqual(self.last_line(result.stdout), f"RESULT FAIL {head[:12]}")

class SnapshotNeedsEnv(SnapshotTestCase):
    """Contract item 6: needs_env skips a suite or passes the variable into the copy."""

    def test_unset_variable_skips_the_suite_without_running_it(self):
        self.assertNotIn(SNAPSHOT_MISSING_VAR, os.environ)
        suite = {**self.probe("a"), "needs_env": SNAPSHOT_MISSING_VAR}
        repo, base, head = self.committed_repo(self.config({"a": suite}))
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(
            self.has_line(result.stdout, rf"^SKIP\s+a\s+no\s+{SNAPSHOT_MISSING_VAR}\b"), result.stdout,
        )
        self.assertTrue(self.not_run("a"))
        self.assertEqual(self.last_line(result.stdout), f"RESULT OK {head[:12]}")

    def test_set_variable_is_visible_in_the_copy_and_substituted_in_the_command(self):
        suite = {**self.probe("a", argv=[f"--value={{{SNAPSHOT_VAR}}}"], env=[SNAPSHOT_VAR]),
                 "needs_env": SNAPSHOT_VAR}
        repo, base, head = self.committed_repo(self.config({"a": suite}))
        result = self.invoke(repo, "--range", f"{base}..{head}", env={SNAPSHOT_VAR: "val-42"})
        self.assertEqual(result.returncode, 0, result.stdout)
        seen = self.seen("a")
        self.assertEqual(seen["env"], {SNAPSHOT_VAR: "val-42"})
        self.assertEqual(seen["argv"], ["--value=val-42"])
        self.assertTrue(self.has_line(result.stdout, r"^OK\s+a\b"), result.stdout)


ENV_SCRIPT = r"""
import os, sys
sync, action, ident = sys.argv[1:4]
with open(os.path.join(sync, "env.log"), "a") as handle:
    handle.write("%s %s %s\n" % (action, ident, os.environ.get("ENV_CONTRACT_VAR_3b9f")))
if os.path.exists(os.path.join(sync, action + ".sleep")):
    import time
    time.sleep(60)
exit_file = os.path.join(sync, action + ".exit")
sys.exit(int(open(exit_file).read()) if os.path.exists(exit_file) else 0)
"""


ENV_VAR = "ENV_CONTRACT_VAR_3b9f"


class SnapshotEnvironments(SnapshotTestCase):
    """A suite's env environment: the run brings it up itself, tears it down at the end, removes those of killed runs."""

    def environment(self, scope="run"):
        def cmd(action):
            return [sys.executable, "-c", ENV_SCRIPT, str(self.sync), action, "{%s}" % ENV_VAR]
        return {"db": {"var": ENV_VAR, "id": "env-{ulid}", "scope": scope, "up": cmd("up"), "down": cmd("down")}}

    def env_suite(self, name):
        return {**self.probe(name, argv=["--id={%s}" % ENV_VAR], env=[ENV_VAR]), "env": "db"}

    def events(self):
        path = self.sync / "env.log"
        return [line.split() for line in path.read_text().splitlines()] if path.exists() else []

    def records(self, repo):
        base = repo / ".worktrees" / ".test-affected" / "environments"
        return sorted(path.name for path in base.iterdir() if path.is_dir()) if base.is_dir() else []

    def test_run_scope_raises_one_environment_for_the_run_and_drops_it_at_the_end(self):
        cfg = self.config({"a": self.env_suite("a"), "b": self.env_suite("b"), "plain": self.probe("plain", env=[ENV_VAR])},
                          environments=self.environment("run"))
        repo, base, head = self.committed_repo(cfg)
        result = self.invoke(repo, "--range", f"{base}..{head}", env={ENV_VAR: "env-from-session"})
        self.assertEqual(result.returncode, 0, result.stdout)
        events = self.events()
        self.assertEqual([event[0] for event in events], ["up", "down"], events)
        ident = events[0][1]
        self.assertRegex(ident, r"^env-[0-7][0-9a-hjkmnp-tv-z]{25}$")
        self.assertEqual(events[1][1], ident)
        for name in ("a", "b"):
            seen = self.seen(name)
            self.assertEqual(seen["env"], {ENV_VAR: ident})
            self.assertEqual(seen["argv"], [f"--id={ident}"])
        self.assertEqual(self.seen("plain")["env"], {ENV_VAR: None})
        self.assertTrue(self.has_line(result.stdout, rf"^environment db {ident}: up in "), result.stdout)
        self.assertEqual(self.records(repo), [])

    def test_failed_raise_is_red_with_its_log_and_is_not_recorded(self):
        cfg = self.config({"a": self.env_suite("a")}, environments=self.environment("run"))
        repo, base, head = self.committed_repo(cfg)
        (self.sync / "up.exit").write_text("3")
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 1, result.stdout)
        line = self.fail_line(result.stdout, "a")
        self.assertIn("environment db did not come up: exit 3", line)
        self.assertIn("log ", line)
        self.assertTrue(self.not_run("a"))
        self.assertEqual([event[0] for event in self.events()], ["up", "down"])
        (self.sync / "up.exit").unlink()
        again = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assertTrue(self.has_line(again.stdout, r"^OK\s+a\b"), again.stdout)
        self.assertNotIn("taken from run", again.stdout)

    def test_sigterm_during_a_suite_still_drops_its_environment(self):
        cfg = self.config({"hang": {**self.hang_suite(), "env": "db"}}, environments=self.environment("run"))
        repo, base, head = self.committed_repo(cfg)
        proc = self.launch(repo, "--range", f"{base}..{head}")
        self.wait_for(self.sync / "hang.json")
        proc.send_signal(signal.SIGTERM)
        self.finish(proc)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM)
        self.assertEqual([event[0] for event in self.events()], ["up", "down"], self.events())
        self.assertEqual(self.records(repo), [])

    def sync_reset(self):
        for path in self.sync.iterdir():
            path.unlink()

    def hanging_drop(self, scope):
        cfg = self.config({"a": self.env_suite("a")}, environments=self.environment(scope))
        repo, base, head = self.committed_repo(cfg)
        (self.sync / "down.sleep").touch()
        proc = self.launch(repo, "--range", f"{base}..{head}")
        deadline = time.monotonic() + 30
        while ["down"] != [event[0] for event in self.events()][1:2] and time.monotonic() < deadline:
            time.sleep(0.05)
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        self.finish(proc, timeout=20)
        self.assertLess(time.monotonic() - started, 15, "a hung teardown held the run after SIGTERM")
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM)
        self.assertEqual(len(self.records(repo)), 1)
        (self.sync / "down.sleep").unlink()
        again = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assertTrue(self.has_line(again.stdout, r"^environments of killed runs torn down: env-"), again.stdout)
        self.assertEqual(self.records(repo), [])

    def dead_record(self, repo, ulid, ident):
        record = repo / ".worktrees" / ".test-affected" / "environments" / ulid
        record.mkdir(parents=True)
        down = [sys.executable, "-c", ENV_SCRIPT, str(self.sync), "down", ident]
        (record / "record.json").write_text(json.dumps({"env": "db", "id": ident, "down": down}))
        return record

class SnapshotPlacement(SnapshotTestCase):
    """Contract item 7: the place of the copy, registration, a clean main tree and cleanup."""

    def run_probe(self, from_linked=False, **cfg_extra):
        repo = self.make_repo()
        cfg = self.config({"a": self.probe("a", main=str(repo))}, **cfg_extra)
        write(repo, "tools/test-affected.json", json.dumps(cfg))
        write(repo, "src/f", "base")
        base = self.commit_all(repo, "base")
        write(repo, "src/f", "head")
        head = self.commit_all(repo, "head")
        cwd = self.add_worktree(repo, head) if from_linked else repo
        result = self.invoke(cwd, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stdout)
        return repo, result, self.seen("a")

    def test_main_worktree_is_clean_during_and_after_the_run(self):
        repo, _, seen = self.run_probe()
        self.assertEqual(seen["main_status"], "")
        self.assertEqual(git(repo, "status", "--porcelain").stdout, "")

    def assert_nothing_left(self, repo):
        self.assertEqual(self.copies_left(repo), [])
        self.assertEqual(self.worktree_paths(repo), [str(repo)])
        registered = repo / ".git" / "worktrees"
        self.assertEqual(sorted(p.name for p in registered.iterdir()) if registered.exists() else [], [])

    def test_green_run_leaves_no_copy_and_no_registration(self):
        repo, _, _ = self.run_probe()
        self.assert_nothing_left(repo)

    def test_red_run_leaves_no_copy_and_no_registration(self):
        suite = self.probe("a", exit=1)
        repo, base, head = self.committed_repo(self.config({"a": suite}))
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assert_nothing_left(repo)
        self.assertEqual(git(repo, "status", "--porcelain").stdout, "")

    def hanging_run(self, ignored=()):
        repo, base, head = self.committed_repo(self.config({"hang": self.hang_suite()}))
        proc = self.launch(repo, "--range", f"{base}..{head}", ignored=ignored)
        rec = json.loads(self.wait_for(self.sync / "hang.json"))
        return repo, base, head, proc, rec

    def assert_terminated_cleanly(self, repo, proc, rec, signum):
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.fail("the tool did not end after the signal")
        self.assertEqual(proc.returncode, 128 + signum, proc.out_path.read_text())
        self.assertTrue(self.wait_dead([rec["pid"], rec["child"]]), "the suite's processes stayed alive")
        self.assert_nothing_left(repo)

    def test_sigterm_during_a_suite_kills_its_process_group_and_removes_the_copy(self):
        repo, _, _, proc, rec = self.hanging_run()
        self.assertTrue(Path(rec["cwd"]).is_dir())
        proc.send_signal(signal.SIGTERM)
        self.assert_terminated_cleanly(repo, proc, rec, signal.SIGTERM)

class SnapshotLogs(SnapshotTestCase):
    """Contract item 8: a run's logs are in git-common-dir, cleanup of past ones and of former directories in TMPDIR."""

    def simple_repo(self, exit_code=0):
        repo, base, head = self.committed_repo(self.config({"a": self.probe("a", exit=exit_code)}))
        return repo, base, head

    def test_header_and_status_name_a_log_dir_under_the_common_git_dir(self):
        repo, base, head = self.simple_repo()
        linked = self.add_worktree(repo, head)
        for label, tree in (("main", repo), ("linked", linked)):
            with self.subTest(tree=label):
                result = self.invoke(tree, "--range", f"{base}..{head}")
                self.assertEqual(result.returncode, 0, result.stdout)
                logs = self.logs_path(result.stdout)
                self.assertEqual(logs.parent, self.logs_root(repo))
                self.assertTrue(logs.is_dir())
                self.assertEqual(self.logs_path(self.invoke(tree, "--status").stdout), logs)

    def test_only_the_last_log_dir_of_every_worktree_survives(self):
        repo, base, head = self.simple_repo()
        linked = self.add_worktree(repo, head)
        args = ("--rerun", "--range", f"{base}..{head}")
        outputs = []

        def go(tree):
            result = self.invoke(tree, *args)
            self.assertEqual(result.returncode, 0, result.stdout)
            outputs.append(result.stdout)
            return self.logs_path(result.stdout).name

        first = go(repo)
        self.assertEqual(self.logs_listing(repo), [first])
        second = go(repo)
        self.assertNotEqual(first, second)
        self.assertEqual(self.logs_listing(repo), [second])
        linked_first = go(linked)
        self.assertEqual(self.logs_listing(repo), sorted([second, linked_first]))
        third = go(repo)
        self.assertEqual(self.logs_listing(repo), sorted([third, linked_first]))
        linked_second = go(linked)
        self.assertEqual(self.logs_listing(repo), sorted([third, linked_second]))
        for text in outputs:
            self.assertFalse(self.has_line(text, r"^logs: \d+ directories of former runs not removed"), text)

    def legacy(self, name, hours, files=("run.log",)):
        path = self.tmpdir / name
        path.mkdir()
        for file_name in files:
            (path / file_name).write_text("log")
        age_tree(path, hours)
        return path

    def locked_dir(self, parent, name, age_hours=None):
        path = parent / name
        inner = path / "sub"
        inner.mkdir(parents=True)
        (inner / "x.log").write_text("x")
        if age_hours is not None:
            age_tree(path, age_hours)
        subprocess.run(["unshare", "--map-root-user", "--map-auto", "chown", "-R", "12345:12345", str(inner)],
                       check=True)
        self.addCleanup(subprocess.run, ["unshare", "--map-root-user", "--map-auto", "rm", "-rf", str(path)])
        return path

    def read_only_dir(self, parent, name):
        path = parent / name
        inner = path / "sub"
        inner.mkdir(parents=True)
        (inner / "x.log").write_text("x")
        os.chmod(inner, 0o555)
        os.chmod(path, 0o555)
        return path

    def assert_not_removed_reported(self, repo, result):
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(self.has_line(result.stdout, r"^logs: \d+ directories of former runs not removed"), result.stdout)
        self.assertTrue(self.last_line(result.stdout).startswith("RESULT OK "), result.stdout)
        status = self.invoke(repo, "--status")
        self.assertTrue(self.has_line(status.stdout, r"^logs: \d+ directories of former runs not removed"), status.stdout)

class SnapshotSweepScope(SnapshotTestCase):
    """The cleanup of copies touches only its own detached copies <sha12>-<pid> and does not follow links."""

    def quick(self):
        return self.config({"q": self.probe("q")})

    def test_branch_worktree_named_like_a_copy_is_not_removed(self):
        repo, base, head = self.committed_repo(self.quick())
        snaps = repo / ".worktrees" / ".test-affected"
        snaps.mkdir(parents=True)
        named = snaps / "0123456789ab-424242"
        git(repo, "worktree", "add", "-q", "-b", "named", str(named), base)
        (named / "wip.txt").write_text("uncommitted")
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((named / "wip.txt").read_text(), "uncommitted")

class SnapshotNamedRefusals(SnapshotTestCase):
    """A failure to prepare the copy or start a suite is a named FAIL with RESULT and status, not a traceback."""

    def assert_named_fail(self, repo, head, result, name, needle):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(needle, self.fail_line(result.stdout, name))
        self.assertEqual(self.last_line(result.stdout), f"RESULT FAIL {head[:12]}")
        status = self.invoke(repo, "--status").stdout
        self.assertIn(f"RESULT FAIL {head[:12]}", status)
        self.assertEqual(self.copies_left(repo), [])

    def test_suite_with_a_missing_program_fails_by_name(self):
        repo, base, head = self.committed_repo(self.config({"m": {"cmd": ["no-such-binary-for-test-affected"]}}))
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assert_named_fail(repo, head, result, "m", "did not start")

    def test_unexpected_tool_error_still_writes_a_failing_verdict(self):
        repo, base, head = self.committed_repo(self.config({"bad": {"cmd": 5}}))
        result = self.invoke(repo, "--range", f"{base}..{head}")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(any(line.startswith("FAIL the tool crashed:") for line in result.stdout.splitlines()),
                        result.stdout)
        self.assertEqual(self.last_line(result.stdout), f"RESULT FAIL {head[:12]}")
        self.assertEqual(self.copies_left(repo), [])


class BadRangeIsARefusal(SnapshotTestCase):
    """A wrong end or start of a range — code 2 with the reason named, without a traceback or a run."""

    def test_unknown_start_or_end_is_refused_with_code_2(self):
        repo, base, head = self.committed_repo(self.config({"q": self.probe("q")}))
        for rng in ("nonexistent..HEAD", f"{base}..nonexistent", "nonexistent...HEAD"):
            with self.subTest(rng=rng):
                result = self.invoke(repo, "--range", rng)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn("nonexistent", result.stderr)
                self.assertTrue(self.not_run("q"))


class SnapshotGuards(SnapshotTestCase):
    """Guards of a run in a copy that no other case holds."""

    def test_suite_ignoring_sigterm_is_killed_after_the_grace(self):
        stubborn = {"cmd": [sys.executable, "-c", IGNORES_SIGTERM, str(self.sync / "hang.json")]}
        repo, base, head = self.committed_repo(self.config({"stubborn": stubborn}))
        proc = self.launch(repo, "--range", f"{base}..{head}")
        rec = json.loads(self.wait_for(self.sync / "hang.json"))
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.fail("the tool did not end: a suite deaf to SIGTERM was not finished off")
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM)
        self.assertTrue(self.wait_dead([rec["pid"]]), "a suite deaf to SIGTERM is alive")
        self.assertEqual(self.copies_left(repo), [])

if __name__ == "__main__":
    unittest.main()
