import tempfile
import unittest
from pathlib import Path

from agent_harness import controls, pr_fix_queue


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
        from agent_harness import kanban_run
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
    def test_the_question_is_one_short_paragraph_with_a_line_only_for_what_needs_his_judgement(self):
        from agent_harness import kanban_run
        s = {"title": "feat X", "said": {"T1": "alena: Use a   map here (a.ts:3)", "T2": "alena: " + "word " * 100}}
        text = kanban_run.publish_question(s, [
            {"thread": "T1", "verdict": "disagree", "why": "Slower here.", "comment_ru": "map вместо цикла",
             "did_ru": "map медленнее, не меняю"},
            {"thread": "T2", "verdict": "fixed", "why": "x " * 300},
            {"thread": "T3", "verdict": "fixed_differently", "why": "y"}])
        self.assertNotIn("\n", text)
        self.assertIn("Исправлено 2 из 3, спорных 1", text)
        self.assertIn("▪ НЕ СОГЛАСЕН: просит «map вместо цикла» — map медленнее, не меняю", text)
        self.assertNotIn("word word", text)        # a plain fix is only counted
        self.assertLess(len(text), 260)

    def test_an_assessment_without_russian_lines_is_cut_short(self):
        from agent_harness import kanban_run
        text = kanban_run.publish_question({"said": {"T": "alena: " + "word " * 100}},
                                           [{"thread": "T", "verdict": "owner", "why": "reason " * 100}])
        self.assertLess(len(text), 330)

    def test_the_agent_is_told_to_write_the_two_russian_lines(self):
        from agent_harness import kanban_run
        self.assertIn("comment_ru", open(kanban_run.__file__).read())


if __name__ == "__main__":
    unittest.main()
