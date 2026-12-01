#!/usr/bin/env python3
"""A drafted review of a colleague's PR waits for the owner (approvals `post_review`): a Yes posts exactly the draft
at the reviewed head, a No or a dismissed question drops it, a new head drops the stale draft unposted."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.adapters.github import colleague_reviews  # noqa: E402
from agent_harness.core import controls  # noqa: E402

REVIEW = {"event": "REQUEST_CHANGES", "body": "Two blockers.",
          "comments": [{"path": "a.ts", "line": 12, "body": "Null here."}]}


class Pending(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.state = d / "pending.json"
        self.review = d / "489-abc.json"
        self.controls = d / 'controls.json'
        controls.update(self.controls, jobs={'review_colleagues': True})
        self.review.write_text(json.dumps(REVIEW))
        self.posted, self.sent, self.asked = [], [], []

    def add(self):
        colleague_reviews.add(self.state, repo="/repo", pr=489, sha="abc", review_file=self.review,
                              author="rkot1", title="fix: rule writes", summary="request changes, 2 blockers")

    def run_pass(self, verdict, head="abc"):
        def gate(project, action, subject, **kw):
            self.asked.append((action, subject, kw["title"]))
            return verdict
        return colleague_reviews.run(self.state, gate, lambda repo, pr: head,
                                     lambda repo, pr, sha, review: self.posted.append((pr, sha, review)),
                                     self.sent.append, projects={}, controls_path=self.controls)

    def test_unknown_repo_uses_default_controls(self):
        from agent_harness.core import approvals, controls
        self.add()
        path = self.state.with_name('controls.json')
        controls.update(path, project='other', approvals={'post_review': 'auto'})
        colleague_reviews.run(self.state, lambda project, *args, **kw: approvals.gate(
            path, project, *args, db=self.state.with_name('missing.db'), pin=lambda _: None, **kw),
            lambda repo, pr: 'abc', lambda *args: self.posted.append(args), self.sent.append,
            projects={}, controls_path=path)
        self.assertEqual(self.posted, [])
        self.assertEqual(len(colleague_reviews.load(self.state)), 1)

    def test_known_repo_uses_its_project_approval(self):
        from types import SimpleNamespace
        from agent_harness.core import approvals
        self.add()
        controls.update(self.controls, project='a', approvals={'post_review': 'auto'})
        colleague_reviews.run(self.state, lambda project, *args, **kw: approvals.gate(
            self.controls, project, *args, db=self.state.with_name('missing.db'), pin=lambda _: None, **kw),
            lambda *args: 'abc', lambda *args: self.posted.append(args), self.sent.append,
            projects={'a': SimpleNamespace(repo='/repo')}, controls_path=self.controls)
        self.assertEqual(len(self.posted), 1)

    def test_disabled_project_draft_is_dropped_while_enabled_project_is_reviewed(self):
        from agent_harness.core import controls
        from types import SimpleNamespace
        self.add()
        path = self.state.with_name('controls.json')
        controls.update(path, jobs={'review_colleagues': True})
        controls.update(path, project='a', jobs={'review_colleagues': False})
        projects = {'a': SimpleNamespace(repo='/repo')}
        colleague_reviews.run(self.state, lambda *a, **k: 'go', lambda *a: 'abc',
                              lambda *a: self.posted.append(a), self.sent.append,
                              projects=projects, controls_path=path)
        self.assertEqual(self.posted, [])
        self.assertEqual(colleague_reviews.load(self.state), [])

    def test_it_waits_for_the_answer_then_posts_the_draft_at_its_head(self):
        self.add()
        self.run_pass("wait")
        self.assertEqual((self.posted, self.asked[0][:2]), ([], ("post_review", "489@abc")))
        self.assertIn("#489", self.asked[0][2])
        self.run_pass("go")
        self.assertEqual(self.posted, [(489, "abc", REVIEW)])
        self.assertIn("#489", self.sent[-1])
        self.run_pass("go")
        self.assertEqual(len(self.posted), 1)            # posted once, then gone

    def test_a_no_drops_it_unposted(self):
        self.add()
        self.run_pass("stop")
        self.run_pass("go")
        self.assertEqual(self.posted, [])

    def test_a_new_head_drops_the_stale_draft_without_asking(self):
        self.add()
        self.run_pass("go", head="def")
        self.assertEqual((self.posted, self.asked), ([], []))

    def test_a_broken_draft_is_reported_once_and_never_posted(self):
        self.review.write_text("not json")
        self.add()
        self.run_pass("go")
        self.run_pass("go")
        self.assertEqual(self.posted, [])
        self.assertEqual(len(self.sent), 1)


class Refused(Pending):
    def test_a_review_github_refuses_is_reported_once_and_dropped(self):
        self.add()
        def refuse(repo, pr, sha, review):
            raise colleague_reviews.PostError("HTTP 422: line not in the diff")
        colleague_reviews.run(self.state, lambda *a, **k: "go", lambda repo, pr: "abc", refuse, self.sent.append, projects={}, controls_path=self.controls)
        colleague_reviews.run(self.state, lambda *a, **k: "go", lambda repo, pr: "abc", refuse, self.sent.append, projects={}, controls_path=self.controls)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("422", self.sent[0])


class Payload(unittest.TestCase):
    def test_the_review_goes_to_github_at_the_reviewed_commit_on_the_new_side(self):
        body = colleague_reviews.payload("abc", REVIEW)
        self.assertEqual(body["commit_id"], "abc")
        self.assertEqual(body["event"], "REQUEST_CHANGES")
        self.assertEqual(body["comments"], [{"path": "a.ts", "line": 12, "side": "RIGHT", "body": "Null here.\n\n<!-- harness -->"}])

    def test_only_known_verdicts_are_posted(self):
        with self.assertRaises(ValueError):
            colleague_reviews.payload("abc", dict(REVIEW, event="MERGE"))


if __name__ == "__main__":
    unittest.main()
