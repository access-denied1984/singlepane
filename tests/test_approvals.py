#!/usr/bin/env python3
"""Approvals: an action set to `ask` waits for the owner's Yes on a corkboard pin (one pin per action and subject);
`auto` goes at once. The pin is read from corkboard's own database, read-only."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import approvals, controls  # noqa: E402


class Gate(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.controls, self.db = d / "controls.json", d / "data.db"
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE pins (id TEXT, dedupe_key TEXT UNIQUE, status TEXT, kind TEXT, answer TEXT)")
        conn.commit()
        conn.close()
        self.pinned = []

    def pin(self, argv):
        self.pinned.append(argv)

    def ask(self, action="open_pr", key="acme-1586@abc"):
        return approvals.gate(self.controls, None, action, key, title="Open the PR of ACME-1586?",
                              question="The check passed at abc.", link="https://t/1586", db=self.db, pin=self.pin)

    def answer(self, key, status, answer):
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO pins VALUES (?, ?, ?, 'yes_no', ?)", ("p1", f"harness:{key}", status, answer))
        conn.commit()
        conn.close()

    def test_response_includes_owner_note_and_draft_link(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("ALTER TABLE pins ADD COLUMN answer_note TEXT")
            conn.execute("ALTER TABLE pins ADD COLUMN answered_at INTEGER")
            conn.execute("ALTER TABLE pins ADD COLUMN link TEXT")
            conn.execute("INSERT INTO pins VALUES ('p', 'harness:split:t_1', 'done', 'yes_no', 'no', 'reason', 15, 'file:///draft')")
        self.assertEqual(approvals.response('harness:split:t_1', db=self.db), ('no', 'reason', 15, 'file:///draft'))

    def test_keyed_question_reopens_unanswered_and_preserves_current_answers(self):
        key = "harness:blocked:t_1"
        approvals.ask(key, "Title", "Question", "file:///draft", db=self.db, pin=self.pin)
        self.assertEqual(self.pinned[-1][-2:], ["--dedupe-key", key])
        self.answer("blocked:t_1", "done", None)
        approvals.ask(key, "Title", "Question", None, db=self.db, pin=self.pin)
        self.assertEqual(len(self.pinned), 2)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE pins SET answer='yes' WHERE dedupe_key=?", (key,))
        self.assertEqual(approvals.answer(key, db=self.db), "yes")
        approvals.ask(key, "Title", "Question", None, db=self.db, pin=self.pin)
        self.assertEqual(len(self.pinned), 2)

    def test_new_block_reopens_answer_but_current_answer_is_preserved(self):
        key = "harness:blocked:t_1"
        with sqlite3.connect(self.db) as conn:
            conn.execute("ALTER TABLE pins ADD COLUMN answer_note TEXT")
            conn.execute("ALTER TABLE pins ADD COLUMN answered_at INTEGER")
            conn.execute("ALTER TABLE pins ADD COLUMN link TEXT")
            conn.execute("INSERT INTO pins VALUES ('p', ?, 'done', 'yes_no', 'yes', NULL, 100, NULL)", (key,))
        approvals.ask(key, "Title", "Question", db=self.db, pin=self.pin, since=99)
        self.assertEqual(self.pinned, [])
        approvals.ask(key, "Title", "Question", db=self.db, pin=self.pin, since=101)
        self.assertEqual(len(self.pinned), 1)

    def test_new_split_draft_reopens_previous_answer(self):
        key = "harness:split:t_1"
        self.answer("split:t_1", "done", "yes")
        approvals.ask(key, "Title", "Question", db=self.db, pin=self.pin, fresh=True)
        self.assertEqual(len(self.pinned), 1)

    def test_project_merge_and_comment_policy(self):
        controls.update(self.controls, project="alpha", approvals={"merge": "auto"}, policy={"on_comment": "fix"})
        for action in ("merge", "publish_fixes"):
            with self.subTest(action=action):
                self.assertEqual(approvals.gate(self.controls, "alpha", action, "subject", title="t", question="q", db=self.db, pin=self.pin), "go")
                self.assertEqual(approvals.gate(self.controls, "beta", action, "subject", title="t", question="q", db=self.db, pin=self.pin), "wait")

    def test_auto_goes_at_once_and_pins_nothing(self):
        self.assertEqual(self.ask(), "go")
        self.assertEqual(self.pinned, [])

    def test_ask_pins_one_yes_no_question_and_waits(self):
        controls.update(self.controls, approvals={"open_pr": "ask"})
        self.assertEqual(self.ask(), "wait")
        argv = self.pinned[0]
        self.assertEqual(argv[:4], ["hermes", "corkboard", "add", "Open the PR of ACME-1586?"])
        self.assertEqual(argv[argv.index("--kind") + 1], "yes_no")
        self.assertEqual(argv[argv.index("--dedupe-key") + 1], "harness:open_pr:acme-1586@abc")
        self.assertEqual(argv[argv.index("--link") + 1], "https://t/1586")

    def test_a_new_question_is_also_sent_to_the_owner_with_the_answer_command(self):
        controls.update(self.controls, approvals={"open_pr": "ask"})
        sent = []
        self.pin = lambda argv: "pinned 89fccdef Open the PR of ACME-1586?"
        approvals.gate(self.controls, None, "open_pr", "acme-1586@abc", title="Open the PR of ACME-1586?",
                       question="The check passed at abc.", link="https://t/1586", db=self.db, pin=self.pin,
                       notify=sent.append)
        self.assertEqual(len(sent), 1)
        for part in ("Open the PR of ACME-1586?", "The check passed at abc.", "https://t/1586",
                     "/corkboard answer 89fccdef yes"):
            self.assertIn(part, sent[0])

    def test_an_open_pin_does_not_notify_again_and_a_failed_pin_does_not_notify(self):
        controls.update(self.controls, approvals={"open_pr": "ask"})
        sent = []
        self.answer("open_pr:acme-1586@abc", "open", None)
        approvals.gate(self.controls, None, "open_pr", "acme-1586@abc", title="t", question="q", db=self.db,
                       pin=lambda argv: "pinned 1 t", notify=sent.append)
        approvals.gate(self.controls, None, "open_pr", "other", title="t", question="q", db=self.db,
                       pin=lambda argv: None, notify=sent.append)
        self.assertEqual(sent, [])

    def test_an_open_pin_is_not_pinned_again(self):
        controls.update(self.controls, approvals={"open_pr": "ask"})
        self.answer("open_pr:acme-1586@abc", "open", None)
        self.assertEqual(self.ask(), "wait")
        self.assertEqual(self.pinned, [])

    def test_yes_goes_and_no_or_dismissed_stops(self):
        controls.update(self.controls, approvals={"open_pr": "ask"})
        for status, answer, verdict in (("done", "yes", "go"), ("done", "no", "stop"), ("dismissed", None, "stop")):
            with self.subTest(answer=answer):
                key = f"k-{status}-{answer}"
                self.answer(f"open_pr:{key}", status, answer)
                self.assertEqual(self.ask(key=key), verdict)

    def test_a_dismissed_question_about_publishing_fixes_is_asked_again_not_taken_as_no(self):
        """Dismiss on a pin declined the whole fix run (PR #487): removing the card from view is not an answer.
        Adding the same dedupe key reopens the pin (observed on the live corkboard)."""
        controls.update(self.controls, approvals={"publish_fixes": "ask"})
        self.answer("publish_fixes:run@abc", "dismissed", None)
        self.assertEqual(self.ask(action="publish_fixes", key="run@abc"), "wait")
        self.assertEqual(len(self.pinned), 1)
        self.assertEqual(self.pinned[0][self.pinned[0].index("--dedupe-key") + 1], "harness:publish_fixes:run@abc")

    def test_a_dismissed_question_of_another_action_still_stops(self):
        controls.update(self.controls, approvals={"merge": "ask"})
        self.answer("merge:7@abc", "dismissed", None)
        self.assertEqual(self.ask(action="merge", key="7@abc"), "stop")
        self.assertEqual(self.pinned, [])

    def test_no_corkboard_database_means_wait_after_pinning(self):
        controls.update(self.controls, approvals={"merge": "ask"})
        self.db = self.db.with_name("missing.db")
        self.assertEqual(self.ask(action="merge"), "wait")
        self.assertEqual(len(self.pinned), 1)


if __name__ == "__main__":
    unittest.main()


def test_a_mode_of_the_workflow_decides_over_the_controls(tmp_path):
    import json
    from singlepane.core import approvals
    controls = tmp_path / "controls.json"
    controls.write_text(json.dumps({"approvals": {"merge": "ask"}}))
    kw = dict(title="t", question="q", db=tmp_path / "none.db", pin=lambda argv: "pinned x")
    assert approvals.gate(controls, "p", "merge", "1@a", mode="auto", **kw) == "go"
    assert approvals.gate(controls, "p", "merge", "1@a", **kw) == "wait"
    controls.write_text(json.dumps({"approvals": {"merge": "auto"}}))
    assert approvals.gate(controls, "p", "merge", "1@b", **kw) == "go"
    assert approvals.gate(controls, "p", "merge", "1@b", mode="ask", **kw) == "wait"
