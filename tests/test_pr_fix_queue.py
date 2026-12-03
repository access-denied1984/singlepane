import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from singlepane.core import controls, kanban_run, pr_fix_queue


def thread(tid, *authors):
    return {"id": tid, "comments": {"nodes": [{"databaseId": i + 1, "author": {"login": a}, "createdAt": "2026-11-23"}
                                              for i, a in enumerate(authors)]}}


class PrFixQueue(unittest.TestCase):
    def pending(self, feedback, seen=None, phases=None):
        phases = phases or {}
        return pr_fix_queue.pending(list(feedback), lambda n: {"threads": feedback[n]}, "me", seen or {}, phases.get)

    def test_an_unanswered_thread_starts_a_run_once(self):
        feedback = {5: [thread("t1", "me", "alena")]}
        start, seen = self.pending(feedback)
        self.assertEqual(start, [5])
        self.assertEqual(self.pending(feedback, seen)[0], [])

    def test_a_thread_whose_last_comment_is_ours_needs_nothing(self):
        self.assertEqual(self.pending({5: [thread("t1", "alena", "me")]})[0], [])

    def test_a_pr_handled_before_is_recorded_and_not_started(self):
        feedback = {5: [thread("t1", "alena")]}
        start, seen = self.pending(feedback, phases={5: "PUBLISHED"})
        self.assertEqual(start, [])
        self.assertEqual(self.pending(feedback, seen, {5: "PUBLISHED"})[0], [])

    def test_a_new_comment_after_a_published_run_starts_a_new_one(self):
        _, seen = self.pending({5: [thread("t1", "alena")]}, phases={5: "PUBLISHED"})
        start, _ = self.pending({5: [thread("t1", "alena", "me", "alena")]}, seen, {5: "PUBLISHED"})
        self.assertEqual(start, [5])

    def test_a_thread_fixed_by_a_commit_stays_handled_after_the_run(self):
        feedback = {5: [thread("t1", "alena"), thread("t2", "alena")]}
        start, seen = self.pending(feedback)
        self.assertEqual(start, [5])
        feedback = {5: [thread("t1", "alena")]}         # t2 got a reply; t1 was fixed by a commit, no reply
        self.assertEqual(self.pending(feedback, seen, {5: "PUBLISHED"})[0], [])

    def test_an_edited_comment_starts_a_new_run(self):
        feedback = {5: [thread("t1", "alena")]}
        _, seen = self.pending(feedback, phases={5: "PUBLISHED"})
        edited = thread("t1", "alena")
        edited["comments"]["nodes"][0]["lastEditedAt"] = "2026-11-24T17:54:01Z"
        start, seen = self.pending({5: [edited]}, seen, {5: "PUBLISHED"})
        self.assertEqual(start, [5])
        self.assertEqual(self.pending({5: [edited]}, seen, {5: "PUBLISHED"})[0], [])   # the same edit: once

    def test_a_thread_nobody_edited_keeps_its_recorded_value(self):
        self.assertEqual(pr_fix_queue.attention({"threads": [thread("t1", "alena")]}, "me"), {"t1": "1"})

    def test_an_active_run_is_left_alone(self):
        start, _ = self.pending({5: [thread("t1", "alena")]}, seen={"5": {}}, phases={5: "RUNNING"})
        self.assertEqual(start, [])

    def test_archive_moves_a_finished_run_aside(self):
        with tempfile.TemporaryDirectory() as tmp:
            kanban = Path(tmp) / "kanban"
            kanban.mkdir()
            (kanban / "nt-pr5.json").write_text("{}")
            (kanban / "nt-pr5.assessment.json").write_text("[]")
            pr_fix_queue.archive(tmp, "nt-pr5", "T1")
            self.assertEqual(sorted(p.name for p in kanban.iterdir()), ["archive"])
            self.assertEqual(sorted(p.name for p in (kanban / "archive").iterdir()),
                             ["T1-nt-pr5.assessment.json", "T1-nt-pr5.json"])


class Restore(unittest.TestCase):
    def test_restore_puts_an_archived_run_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            kanban = Path(tmp) / "kanban"
            kanban.mkdir()
            (kanban / "nt-pr5.json").write_text("{}")
            pr_fix_queue.archive(tmp, "nt-pr5", "T1")
            pr_fix_queue.restore(tmp, "nt-pr5", "T1")
            self.assertTrue((kanban / "nt-pr5.json").exists())


class OldWorktree(unittest.TestCase):
    def test_a_clean_old_worktree_is_removed_and_a_dirty_one_is_not(self):
        import subprocess
        from singlepane.core import kanban_run
        with tempfile.TemporaryDirectory() as tmp:
            repo, wt = Path(tmp) / "repo", Path(tmp) / "wt"
            run = lambda *a, cwd=repo: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)
            repo.mkdir()
            run("init", "-q", "-b", "main")
            run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
            run("worktree", "add", "-q", "-B", "harness/nt-pr5", str(wt))
            (wt / "scratch").write_text("work")
            with self.assertRaises(kanban_run.KanbanError):
                kanban_run.release_old_worktree(repo, wt)
            self.assertTrue(wt.exists())
            (wt / "scratch").unlink()
            kanban_run.release_old_worktree(repo, wt)
            self.assertFalse(wt.exists())
            run("worktree", "add", "-q", "-B", "harness/nt-pr5", str(wt))     # no more exit 128


class MovedBranch(unittest.TestCase):
    def setUp(self):
        import os
        import subprocess
        # the merges the code under test makes commit as someone: the machine's own identity must not matter
        patch = mock.patch.dict(os.environ, {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        patch.start()
        self.addCleanup(patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.run_git = lambda cwd, *a: subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(cwd), *a], check=True, capture_output=True,
            text=True).stdout.strip()
        self.remote, self.mine, self.theirs = root / "remote.git", root / "mine", root / "theirs"
        self.run_git(root, "init", "-q", "--bare", "-b", "feat", str(self.remote))
        for clone in (self.mine, self.theirs):
            self.run_git(root, "clone", "-q", str(self.remote), str(clone))
        (self.mine / "a.txt").write_text("a\n")
        self.run_git(self.mine, "add", "."); self.run_git(self.mine, "commit", "-qm", "a"); self.run_git(self.mine, "push", "-q", "origin", "HEAD:feat")
        self.run_git(self.theirs, "pull", "-q", "origin", "feat")
        self.s = {"branch": "feat", "target": "main"}
        self.project = type("P", (), {"verify": None})()

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_branch_that_moved_is_merged_and_pushed(self):
        from singlepane.core import kanban_run
        (self.theirs / "b.txt").write_text("b\n")
        self.run_git(self.theirs, "add", "."); self.run_git(self.theirs, "commit", "-qm", "b"); self.run_git(self.theirs, "push", "-q", "origin", "HEAD:feat")
        (self.mine / "c.txt").write_text("c\n")
        self.run_git(self.mine, "add", "."); self.run_git(self.mine, "commit", "-qm", "c")
        self.assertIsNone(kanban_run.pull_moved_branch(self.project, self.s, self.mine))
        self.assertEqual(self.run_git(self.remote, "log", "--format=%s", "feat").count("\n"), 3)   # a, b, c, merge

    def test_the_merge_of_the_moved_branch_is_recorded_on_the_run(self):
        from singlepane.core import kanban_run
        (self.theirs / "b.txt").write_text("b\n")
        self.run_git(self.theirs, "add", "."); self.run_git(self.theirs, "commit", "-qm", "b"); self.run_git(self.theirs, "push", "-q", "origin", "HEAD:feat")
        theirs = self.run_git(self.theirs, "rev-parse", "HEAD")
        (self.mine / "c.txt").write_text("c\n")
        self.run_git(self.mine, "add", "."); self.run_git(self.mine, "commit", "-qm", "c")
        mine = self.run_git(self.mine, "rev-parse", "HEAD")
        kanban_run.pull_moved_branch(self.project, self.s, self.mine)
        [record] = self.s["base_merges"]
        self.assertEqual((record["commit"], record["parents"], record["conflicts"], record["regenerated"]),
                         (self.run_git(self.mine, "rev-parse", "HEAD"), [mine, theirs], False, False))
        self.assertEqual(record["base"], "feat")       # the PR's own branch, never its base: it keeps no approval

    def test_a_regenerated_conflict_of_the_moved_branch_is_recorded_as_one(self):
        from singlepane.core import kanban_run
        self.project = type("P", (), {"verify": None, "regenerate_on_conflict": (
            {"paths": ("a.txt",), "command": "echo regenerated > a.txt"},)})()
        (self.theirs / "a.txt").write_text("theirs\n")
        self.run_git(self.theirs, "commit", "-qam", "t"); self.run_git(self.theirs, "push", "-q", "origin", "HEAD:feat")
        (self.mine / "a.txt").write_text("mine\n")
        self.run_git(self.mine, "commit", "-qam", "m")
        kanban_run.pull_moved_branch(self.project, self.s, self.mine)
        self.assertEqual([(r["conflicts"], r["regenerated"]) for r in self.s["base_merges"]], [(True, True)])

    def test_a_conflict_with_the_new_commits_goes_back_to_the_worker(self):
        from singlepane.core import kanban_run
        (self.theirs / "a.txt").write_text("theirs\n")
        self.run_git(self.theirs, "commit", "-qam", "t"); self.run_git(self.theirs, "push", "-q", "origin", "HEAD:feat")
        (self.mine / "a.txt").write_text("mine\n")
        self.run_git(self.mine, "commit", "-qam", "m")
        message = kanban_run.pull_moved_branch(self.project, self.s, self.mine)
        self.assertIn("conflict", message)
        self.assertIn("a.txt", message)
        self.assertEqual(self.run_git(self.mine, "status", "--porcelain"), "")      # the merge was aborted

    def test_a_lock_only_conflict_with_the_new_commits_is_regenerated_and_pushed(self):
        from singlepane.core import kanban_run
        self.project = type("P", (), {"verify": None, "regenerate_on_conflict": (
            {"paths": ("a.txt",), "command": "echo regenerated > a.txt"},)})()
        (self.theirs / "a.txt").write_text("theirs\n")
        self.run_git(self.theirs, "commit", "-qam", "t"); self.run_git(self.theirs, "push", "-q", "origin", "HEAD:feat")
        (self.mine / "a.txt").write_text("mine\n")
        self.run_git(self.mine, "commit", "-qam", "m")
        self.assertIsNone(kanban_run.pull_moved_branch(self.project, self.s, self.mine))
        self.assertEqual(self.run_git(self.remote, "show", "feat:a.txt"), "regenerated")


class FixCountsForTheInterval(unittest.TestCase):
    def test_a_started_fix_sets_the_last_start_of_the_work_mode(self):
        from unittest import mock
        from singlepane import cli
        from singlepane.core import modes
        project = mock.Mock(delivery="pr", key="nt", repo="/r")
        project.name = "p"
        machine = mock.Mock(projects={"p": project})
        with tempfile.TemporaryDirectory() as tmp:
            def collect(project, store):
                store.collect('pr:5', [dict(id='comment:1', subject='pr:5', source='conversation', ref='url',
                                            thread=None, author='reviewer', text='fix', created_at='now')])
                return [5]
            with mock.patch.object(cli, "collect_project_items", side_effect=collect), \
                    mock.patch.object(cli.kanban_run, "fix_pr", return_value={"items": ["comment:1"]}), \
                    mock.patch.object(cli, "state_dir_of", return_value=Path(tmp)), \
                    mock.patch.object(cli, "pick_pair", return_value=("w", "r")), \
                    mock.patch.object(cli, "tracker_for"), \
                    mock.patch.object(modes, "started") as started:
                seen = {}
                cli.feed_pr_fixes(machine, Path(tmp) / "mode.json", seen=seen)
                self.assertEqual(cli.start_pr_fixes(machine, 1, lambda text: None, Path(tmp) / "mode.json", detected=seen), 1)
            self.assertEqual(started.call_count, 1)


class Leftovers(unittest.TestCase):
    def test_a_directory_git_no_longer_knows_is_deleted_not_removed_as_a_worktree(self):
        import subprocess
        from singlepane.core import kanban_run
        with tempfile.TemporaryDirectory() as tmp:
            repo, wt = Path(tmp) / "repo", Path(tmp) / "wt"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            (wt / ".nx").mkdir(parents=True)
            kanban_run.discard_worktree(repo, wt)
            self.assertFalse(wt.exists())
            kanban_run.discard_worktree(repo, wt)          # nothing there: nothing to do


class RunningProcess(unittest.TestCase):
    """An Nx daemon started in the worktree keeps the directory as its cwd and recreates `.nx` while git deletes
    the tree (git exit 255 or 128, 'Directory not empty')."""

    def start_daemon(self, wt):
        import subprocess
        import sys
        code = ("import os, time\n"
                "while True:\n"
                "    os.makedirs('.nx/d', exist_ok=True)\n"
                "    open('.nx/d/daemon.log', 'a').write('x' * 4096)\n"
                "    time.sleep(0.001)\n")
        process = subprocess.Popen([sys.executable, "-c", code], cwd=wt)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        for _ in range(500):
            if (wt / ".nx").exists():
                break
            time.sleep(0.01)
        return process

    def test_a_known_worktree_with_a_running_daemon_is_removed(self):
        import subprocess
        from singlepane.core import kanban_run
        with tempfile.TemporaryDirectory() as tmp:
            repo, wt = Path(tmp) / "repo", Path(tmp) / "wt"
            run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
            repo.mkdir()
            run("init", "-q", "-b", "main")
            run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
            run("worktree", "add", "-q", "-B", "harness/nt-sync5", str(wt))
            process = self.start_daemon(wt)
            kanban_run.discard_worktree(repo, wt)
            self.assertFalse(wt.exists())
            self.assertIsNotNone(process.poll())
            self.assertNotIn(str(wt), subprocess.run(["git", "worktree", "list"], cwd=repo, check=True,
                                                     capture_output=True, text=True).stdout)

    def test_a_directory_git_does_not_know_with_a_running_daemon_is_deleted(self):
        import subprocess
        from singlepane.core import kanban_run
        with tempfile.TemporaryDirectory() as tmp:
            repo, wt = Path(tmp) / "repo", Path(tmp) / "wt"
            repo.mkdir()
            wt.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            process = self.start_daemon(wt)
            kanban_run.discard_worktree(repo, wt)
            self.assertFalse(wt.exists())
            self.assertIsNotNone(process.poll())

    def test_a_process_in_a_sibling_directory_with_the_same_prefix_is_left_alone(self):
        from singlepane.core import kanban_run
        with tempfile.TemporaryDirectory() as tmp:
            import subprocess
            repo, wt, sibling = Path(tmp) / "repo", Path(tmp) / "nt-pr49", Path(tmp) / "nt-pr491"
            repo.mkdir()
            wt.mkdir()
            sibling.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            process = self.start_daemon(sibling)
            try:
                kanban_run.discard_worktree(repo, wt)
                self.assertFalse(wt.exists())
                self.assertIsNone(process.poll())
            finally:
                process.kill()
                process.wait()


class Policy(unittest.TestCase):
    def test_defaults_ask_and_fixes_before_cards_and_both_can_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "controls.json"
            self.assertEqual(controls.load(path)["policy"], {"priority": ["pr_fixes", "cards"], "on_comment": "ask"})
            out = controls.update(path, policy={"priority": ["cards", "pr_fixes"], "on_comment": "fix"})
            self.assertEqual(out["policy"], {"priority": ["cards", "pr_fixes"], "on_comment": "fix"})
            self.assertEqual(controls.load(path)["policy"]["on_comment"], "fix")

    def test_a_bad_policy_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "controls.json"
            for bad in ({"priority": ["cards"]}, {"on_comment": "maybe"}, {"other": 1}):
                with self.assertRaises(controls.ControlsError):
                    controls.update(path, policy=bad)
            self.assertFalse(path.exists())


class OwnerQuestion(unittest.TestCase):
    """The question on the corkboard must make sense to someone who has not read the PR: what it is about, what
    Yes and No do, and for each disputed thread the file, what the reviewer asks and what the agent answers."""
    RUN = {"pr_number": 492, "title": "wip: prepare history query and scope [ACME-1571]", "ref": "ACME-1571",
           "said": {"T1": "alena: Use a   map here (apps/api/src/a.ts:3)", "T2": "alena: " + "word " * 100 + " (b.ts:9)"}}

    def text(self, assessment, run=None):
        from singlepane.core import kanban_run
        return kanban_run.publish_question(run or self.RUN, assessment)

    def test_the_title_names_the_pr_and_the_action(self):
        from singlepane.core import kanban_run
        title = kanban_run.publish_title(self.RUN)
        self.assertIn("PR #492", title)
        self.assertIn("prepare history query and scope", title)
        self.assertNotIn("[ACME-1571]", title)
        self.assertNotIn("\n", title)

    def test_it_says_what_the_pr_is_what_yes_and_no_do_and_who_asked(self):
        text = self.text([{"thread": "T1", "verdict": "disagree", "why": "Slower.", "comment_ru": "заменить цикл на map",
                           "did_ru": "map здесь медленнее, оставил цикл"},
                          {"thread": "T2", "verdict": "fixed", "why": "x"}])
        self.assertNotIn("\n", text)
        self.assertIn("Ревьюер оставил 2 замечания", text)
        self.assertIn("исправил 1", text)
        self.assertIn("Yes", text)
        self.assertIn("No", text)
        self.assertIn("ревьюер проверит снова", text)

    def test_each_disputed_thread_names_its_file_what_is_asked_and_the_answer(self):
        text = self.text([{"thread": "T1", "verdict": "disagree", "why": "Slower.", "comment_ru": "заменить цикл на map",
                           "did_ru": "map здесь медленнее, оставил цикл"}])
        self.assertIn("a.ts", text)
        self.assertIn("заменить цикл на map", text)
        self.assertIn("map здесь медленнее, оставил цикл", text)
        self.assertNotIn("НЕ СОГЛАСЕН:", text)           # no label without its meaning
        self.assertNotIn("просит: «", text)              # the agent's sentence is used as written, not wrapped

    def test_a_thread_for_the_owner_is_marked_as_his_to_decide(self):
        text = self.text([{"thread": "T1", "verdict": "owner", "why": "Which first?", "comment_ru": "что делать первым",
                           "did_ru": "предлагаю сначала A"}])
        self.assertIn("решить тебе", text)

    def test_plain_fixes_are_only_counted_and_nothing_is_cut_mid_word(self):
        text = self.text([{"thread": "T2", "verdict": "fixed", "why": "x " * 300},
                          {"thread": "T3", "verdict": "fixed_differently", "why": "y"}])
        self.assertIn("Спорных замечаний нет", text)
        self.assertNotIn("word word", text)

    def test_an_assessment_without_russian_lines_is_cut_short(self):
        text = self.text([{"thread": "T2", "verdict": "owner", "why": "reason " * 100}])
        self.assertLess(len(text), 700)

    def test_the_paragraph_the_agent_wrote_is_the_question_and_only_the_buttons_are_added(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "q.txt"
            path.write_text("Ревьюер оставил 3 замечания.\nАгент исправил 2, по одному не согласен: оставил цикл.\n")
            text = self.text([{"thread": "T1", "verdict": "disagree", "why": "w"}], dict(self.RUN, question=str(path)))
        self.assertNotIn("\n", text)
        self.assertTrue(text.startswith("Ревьюер оставил 3 замечания. Агент исправил 2"))
        self.assertTrue(text.endswith("No — ничего не отправлять."))
        self.assertNotIn("Замечание 1", text)             # nothing is rebuilt from fragments

    def test_an_empty_or_missing_paragraph_falls_back_to_the_assessment(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "q.txt"
            self.assertIn("Ревьюер оставил 1 замечание", self.text([{"thread": "T1", "verdict": "fixed"}],
                                                                  dict(self.RUN, question=str(path))))
            path.write_text("  \n")
            self.assertIn("Ревьюер оставил 1 замечание", self.text([{"thread": "T1", "verdict": "fixed"}],
                                                                  dict(self.RUN, question=str(path))))

    def test_the_agent_is_told_to_write_lines_a_stranger_can_follow(self):
        from singlepane.core import kanban_run
        from types import SimpleNamespace
        brief = kanban_run.fix_brief(
            SimpleNamespace(verify=None),
            {"number": 9, "title": "t", "baseRefName": "b", "threads": []},
            {"worktree": "/w", "branch": "b", "base_sha": "x", "assessment": "/a.json", "worker": "w", "reviewer": "r",
             "ref": "NT-1", "question": "/q.txt"})
        self.assertIn("never use a bare term", brief)
        self.assertIn("Write the question for the owner to /q.txt", brief)
        self.assertIn("comment_owner", brief)


if __name__ == "__main__":
    unittest.main()


class Conversation(unittest.TestCase):
    """Comments on the PR itself (not on a code line) that came after its head commit are threads to answer."""
    HEAD = "2026-11-24T17:00:00Z"

    def comment(self, cid, login, created, edited=None):
        return {"databaseId": cid, "author": {"login": login}, "body": f"comment {cid}", "createdAt": created,
                "lastEditedAt": edited}

    def threads(self, *comments):
        return kanban_run.conversation_threads(list(comments), self.HEAD, "me")

    def test_a_comment_after_the_head_commit_is_a_thread(self):
        [t] = self.threads(self.comment(77, "alena", "2026-11-24T17:20:40Z"))
        self.assertEqual(t["id"], "conversation:77")
        self.assertEqual(t["path"], "(PR conversation)")
        self.assertEqual(t["comments"]["nodes"][0]["body"], "comment 77")
        self.assertFalse(t["isOutdated"])

    def test_an_old_comment_edited_after_the_head_commit_is_a_thread(self):
        self.assertEqual(len(self.threads(self.comment(5, "alena", "2026-11-20T10:00:00Z", "2026-11-25T11:57:48Z"))), 1)

    def test_old_ours_and_bot_comments_are_not(self):
        self.assertEqual(self.threads(self.comment(1, "alena", "2026-11-20T10:00:00Z"),
                                      self.comment(2, "me", "2026-11-24T18:00:00Z"),
                                      self.comment(3, "github-actions[bot]", "2026-11-24T18:00:00Z")), [])
