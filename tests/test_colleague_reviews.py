#!/usr/bin/env python3
"""A drafted review of a colleague's PR waits for the owner (approvals `post_review`): a Yes posts exactly the draft
at the reviewed head, a No or a dismissed question drops it, a new head drops the stale draft unposted."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.adapters.github import colleague_reviews  # noqa: E402
from singlepane.core import controls  # noqa: E402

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
        from singlepane.core import approvals, controls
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
        from singlepane.core import approvals
        self.add()
        controls.update(self.controls, project='a', approvals={'post_review': 'auto'})
        colleague_reviews.run(self.state, lambda project, *args, **kw: approvals.gate(
            self.controls, project, *args, db=self.state.with_name('missing.db'), pin=lambda _: None, **kw),
            lambda *args: 'abc', lambda *args: self.posted.append(args), self.sent.append,
            projects={'a': SimpleNamespace(repo='/repo')}, controls_path=self.controls)
        self.assertEqual(len(self.posted), 1)

    def test_a_draft_of_a_project_switched_off_waits_unasked_and_is_asked_when_it_is_on_again(self):
        from singlepane.core import controls
        from types import SimpleNamespace
        self.add()
        path = self.state.with_name('controls.json')
        controls.update(path, jobs={'review_colleagues': True})
        controls.update(path, project='a', jobs={'review_colleagues': False})
        projects = {'a': SimpleNamespace(repo='/repo')}

        def run_pass(verdict):
            colleague_reviews.run(self.state, lambda *a, **k: self.asked.append(a) or verdict, lambda *a: 'abc',
                                  lambda *a: self.posted.append(a), self.sent.append,
                                  projects=projects, controls_path=path)
        run_pass('go')
        self.assertEqual((self.posted, self.asked), ([], []))
        self.assertEqual(len(colleague_reviews.load(self.state)), 1)         # kept, not dropped
        self.assertTrue(colleague_reviews.live_draft(self.state, '/repo', 489, 'abc'))
        controls.update(path, project='a', jobs={'review_colleagues': True})
        run_pass('go')
        self.assertEqual(len(self.posted), 1)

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


class History(unittest.TestCase):
    """Every registered draft stays inspectable in the history after it leaves the pending queue."""

    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.dir = d
        self.state = d / "pending.json"
        self.history = d / "history.json"
        self.controls = d / "controls.json"
        controls.update(self.controls, jobs={"review_colleagues": True})
        self.posted, self.sent = [], []

    def draft(self, name="r1.json", review=REVIEW):
        path = self.dir / name
        path.write_text(json.dumps(review))
        return path

    def add(self, repo="/repo-a", pr=7, sha="abc", name="r1.json", origin=None):
        return colleague_reviews.add(self.state, repo=repo, pr=pr, sha=sha, review_file=self.draft(name), author="x",
                                     title="t", summary="s", origin=origin)

    def run_pass(self, verdict="go", head="abc", post=None, confirm=None):
        return colleague_reviews.run(self.state, lambda *a, **k: verdict, lambda repo, pr: head,
                                     post or (lambda *a: self.posted.append(a)), self.sent.append, projects={},
                                     controls_path=self.controls, confirm=confirm)

    def records(self):
        return colleague_reviews.load(self.history)

    def test_registration_records_identity_and_the_trusted_origin(self):
        attempt = self.add(origin={"session_id": "S1"})
        [record] = self.records()
        self.assertEqual((record["repo"], record["pr"], record["sha"], record["attempt"], record["origin"], record["state"]),
                         (str(Path("/repo-a").resolve()), 7, "abc", attempt, {"session_id": "S1"}, "pending"))

    def test_a_missing_origin_stays_missing(self):
        self.add()
        self.assertIsNone(self.records()[0]["origin"])

    def test_origin_comes_only_from_the_launcher_environment(self):
        self.assertEqual(colleague_reviews.origin_from_env({"HERMES_SESSION_ID": "S9"}), {"session_id": "S9"})
        self.assertIsNone(colleague_reviews.origin_from_env({}))
        self.assertIsNone(colleague_reviews.origin_from_env({"HERMES_SESSION_ID": " "}))

    def test_registering_the_same_attempt_twice_changes_nothing(self):
        first = self.add(origin={"session_id": "S1"})
        second = self.add(origin={"session_id": "S2"})
        self.assertEqual(first, second)
        self.assertEqual((len(self.records()), len(colleague_reviews.load(self.state))), (1, 1))
        self.assertEqual(self.records()[0]["origin"], {"session_id": "S1"})

    def test_a_finished_attempt_is_not_queued_again_by_a_repeated_registration(self):
        self.add()
        self.run_pass("go")
        self.add()
        self.run_pass("go")
        self.assertEqual((len(self.posted), colleague_reviews.load(self.state)), (1, []))

    def test_two_attempts_on_the_same_head_both_stay_and_the_newer_one_is_posted(self):
        first = self.add(name="r1.json", origin={"session_id": "S1"})
        second = self.add(name="r2.json", origin={"session_id": "S2"})
        self.assertNotEqual(first, second)
        by_attempt = {r["attempt"]: r for r in self.records()}
        self.assertEqual((by_attempt[first]["state"], by_attempt[first]["origin"]), ("superseded", {"session_id": "S1"}))
        self.assertEqual((by_attempt[second]["state"], by_attempt[second]["origin"]), ("pending", {"session_id": "S2"}))
        self.run_pass("go")
        self.assertEqual(len(self.posted), 1)

    def test_same_pr_number_in_two_repositories_does_not_interfere(self):
        self.add(repo="/repo-a")
        self.add(repo="/repo-b", name="r2.json")
        self.assertEqual(len(colleague_reviews.load(self.state)), 2)
        self.assertEqual({r["state"] for r in self.records()}, {"pending"})
        self.run_pass("stop")
        self.assertEqual({r["state"] for r in self.records()}, {"declined"})

    def test_a_newer_head_supersedes_only_its_own_repository(self):
        self.add(repo="/repo-a", sha="old")
        self.add(repo="/repo-b", sha="old", name="r2.json")
        self.add(repo="/repo-a", sha="new", name="r3.json")
        states = {(Path(r["repo"]).name, r["sha"]): r["state"] for r in self.records()}
        self.assertEqual(states, {("repo-a", "old"): "superseded", ("repo-b", "old"): "pending",
                                  ("repo-a", "new"): "pending"})

    def test_stale_head_is_kept_with_the_head_it_met(self):
        self.add()
        self.run_pass("go", head="def")
        [record] = self.records()
        self.assertEqual((record["state"], record["found_head"], self.posted), ("stale_head", "def", []))

    def test_a_stale_draft_is_reported_once_with_pr_author_stored_and_found_head(self):
        self.add()
        self.run_pass("go", head="def")
        self.run_pass("go", head="def")
        self.assertEqual(len(self.sent), 1)
        for part in ("#7", "x", "abc", "def"):
            self.assertIn(part, self.sent[0])
        self.assertEqual(self.records()[0]["state"], "stale_head")

    def test_a_declined_review_is_kept(self):
        self.add()
        self.run_pass("stop")
        self.assertEqual(self.records()[0]["state"], "declined")

    def test_an_unreadable_draft_is_kept_as_such(self):
        self.add()
        (self.dir / "r1.json").write_text("nope")
        self.run_pass("go")
        self.assertEqual(self.records()[0]["state"], "unreadable")

    def test_a_refused_post_is_kept_with_the_error(self):
        self.add()

        def refuse(*a):
            raise colleague_reviews.PostError("HTTP 422")
        self.run_pass("go", post=refuse)
        [record] = self.records()
        self.assertEqual((record["state"], record["error"]), ("refused", "HTTP 422"))

    def test_an_accepted_post_is_not_a_confirmed_review(self):
        self.add()
        self.run_pass("go", post=lambda *a: {"id": 55, "state": "PENDING"})
        [record] = self.records()
        self.assertEqual((record["state"], record["review_id"], record["confirmed"]), ("accepted", 55, False))

    def test_a_remote_confirmation_marks_the_review_confirmed_without_posting_again(self):
        self.add()
        asked = []

        def confirm(repo, pr, sha, review_id):
            asked.append((pr, sha, review_id))
            return True
        self.run_pass("go", post=lambda *a: self.posted.append(a) or {"id": 55}, confirm=confirm)
        self.run_pass("go", post=lambda *a: self.posted.append(a) or {"id": 56}, confirm=confirm)
        [record] = self.records()
        self.assertEqual((record["state"], record["confirmed"], len(self.posted), asked), ("accepted", True, 1, [(7, "abc", 55)]))

    def test_an_unconfirmed_review_is_checked_again_but_never_reposted(self):
        self.add()
        answers = iter([False, True])
        self.run_pass("go", post=lambda *a: self.posted.append(a) or {"id": 55}, confirm=lambda *a: next(answers))
        self.assertFalse(self.records()[0]["confirmed"])
        self.run_pass("go", confirm=lambda *a: next(answers))
        self.assertEqual((self.records()[0]["confirmed"], len(self.posted)), (True, 1))

    def test_exactly_one_authorised_post_with_an_injected_double(self):
        self.add()
        self.run_pass("wait")
        self.assertEqual(self.posted, [])
        self.run_pass("go")
        self.run_pass("go")
        self.assertEqual(self.posted, [("/repo-a", 7, "abc", REVIEW)])


class Payload(unittest.TestCase):
    def test_the_review_goes_to_github_at_the_reviewed_commit_on_the_new_side(self):
        body = colleague_reviews.payload("abc", REVIEW)
        self.assertEqual(body["commit_id"], "abc")
        self.assertEqual(body["event"], "REQUEST_CHANGES")
        self.assertEqual(body["comments"], [{"path": "a.ts", "line": 12, "side": "RIGHT", "body": "Null here.\n\n<!-- harness -->"}])

    def test_only_known_verdicts_are_posted(self):
        with self.assertRaises(ValueError):
            colleague_reviews.payload("abc", dict(REVIEW, event="MERGE"))


class ReviewDraftCommand(unittest.TestCase):
    """`singlepane review-draft` registers only a full 40-character SHA equal to the PR's current head."""
    FULL, OTHER = "a" * 40, "b" * 40

    def setUp(self):
        import shutil
        from unittest import mock
        from singlepane import cli
        self.cli = cli
        self.dir = Path(tempfile.mkdtemp(prefix="review-draft-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.machine = self.dir / "machine.toml"
        self.machine.write_text('[pools.c]\nclient = "claude"\n[projects.acme]\nrepo = "/nowhere"\nkey = "ACME"\n')
        self.pending = self.dir / "pending.json"
        self.review = self.dir / "r.json"
        self.review.write_text(json.dumps(REVIEW))
        for patch in (mock.patch.object(cli, "REVIEW_DRAFTS", self.pending),
                      mock.patch.object(colleague_reviews, "gh_head", lambda repo, pr: self.FULL),
                      mock.patch.object(cli.subprocess, "Popen")):
            patch.start()
            self.addCleanup(patch.stop)

    def register(self, sha):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
            code = self.cli.main(["--config", str(self.machine), "review-draft", "--repo", "/repo", "--pr", "7",
                                  "--sha", sha, "--review", str(self.review), "--author", "x", "--title", "t",
                                  "--summary", "s"])
        return code, err.getvalue()

    def test_a_short_sha_is_refused_and_nothing_is_stored(self):
        code, said = self.register(self.FULL[:7])
        self.assertNotEqual(code, 0)
        self.assertIn("40", said)
        self.assertEqual(colleague_reviews.load(self.pending), [])

    def test_a_full_sha_that_is_not_the_head_is_refused(self):
        code, said = self.register(self.OTHER)
        self.assertNotEqual(code, 0)
        self.assertIn(self.FULL, said)
        self.assertEqual(colleague_reviews.load(self.pending), [])

    def test_a_full_sha_equal_to_the_head_is_stored(self):
        self.assertEqual(self.register(self.FULL)[0], 0)
        self.assertEqual([i["sha"] for i in colleague_reviews.load(self.pending)], [self.FULL])

    def test_a_head_that_cannot_be_read_refuses_too(self):
        import subprocess
        from unittest import mock
        with mock.patch.object(colleague_reviews, "gh_head", side_effect=subprocess.CalledProcessError(1, "gh")):
            code, _ = self.register(self.FULL)
        self.assertNotEqual(code, 0)
        self.assertEqual(colleague_reviews.load(self.pending), [])


if __name__ == "__main__":
    unittest.main()
