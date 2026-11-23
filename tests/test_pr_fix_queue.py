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
    def test_the_question_is_russian_short_and_one_block_per_thread(self):
        from agent_harness import kanban_run
        s = {"title": "feat X", "said": {"T1": "alena: Use a   map here (a.ts:3)", "T2": "alena: " + "word " * 100 + "(b.ts:1)"}}
        text = kanban_run.publish_question(s, [
            {"thread": "T1", "verdict": "disagree", "why": "Slower here.", "comment_ru": "Просит map вместо цикла.",
             "did_ru": "Не согласен: map медленнее."},
            {"thread": "T2", "verdict": "fixed", "why": "x " * 300}])
        self.assertIn("Комментариев: 2", text)
        self.assertIn("━━ 1 из 2 ━━ ❌ не согласен", text)
        self.assertIn("Просит: Просит map вместо цикла.", text)
        self.assertIn("Что сделано: Не согласен: map медленнее.", text)
        second = text.split("━━ 2 из 2")[1]
        self.assertLess(len(second), 500)          # an older assessment is cut, never a wall
        self.assertTrue(second.split("Что сделано:")[1].strip().endswith("…"))

    def test_the_agent_is_told_to_write_the_two_russian_lines(self):
        from agent_harness import kanban_run
        self.assertIn("comment_ru", open(kanban_run.__file__).read())


if __name__ == "__main__":
    unittest.main()
