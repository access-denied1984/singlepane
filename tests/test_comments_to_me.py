#!/usr/bin/env python3
"""Comments to the owner -> the corkboard: a mention, a comment on his PR or issue, a reply to his review comment;
not his own, not a bot's, not a review comment on his PR while PR fixes are on (that job answers them); each once;
the first pass only sets the starting point."""
import json
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.adapters.github import comments_to_me  # noqa: E402

ME = "me"


def issue_comment(cid, who, body, on, at="2026-11-19T10:00:00Z"):
    return {"id": cid, "user": {"login": who, "type": "User"}, "body": body, "issue_url": f"api/issues/{on}",
            "html_url": f"https://gh/{on}#c{cid}", "created_at": at}


def review_comment(cid, who, body, on, reply_to=None):
    return {"id": cid, "user": {"login": who, "type": "User"}, "body": body, "pull_request_url": f"api/pulls/{on}",
            "html_url": f"https://gh/{on}#r{cid}", "created_at": "2026-11-19T10:00:00Z", "in_reply_to_id": reply_to}


class GitHub:
    def __init__(self, issues=(), reviews=(), authors=None, review_authors=None):
        self.issues, self.reviews = list(issues), list(reviews)
        self.authors = authors or {}            # issue/PR number -> author login
        self.review_authors = review_authors or {}
        self.since = []

    def issue_comments(self, since):
        self.since.append(since)
        return self.issues

    def review_comments(self, since):
        return self.reviews

    def author_of(self, url):
        return self.authors.get(url.rsplit("/", 1)[1], "other")

    def review_comment_author(self, cid):
        return self.review_authors.get(cid, "other")

    def title_of(self, url):
        return f"PR {url.rsplit('/', 1)[1]}"

    def head_of(self, url):
        return "a" * 40


class Pass(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp()) / "comments.json"
        self.pins = []

    def run_pass(self, gh=None, tracker=(), now="2026-11-19T12:00:00Z", name="acme"):
        return comments_to_me.run(list(tracker), self.state, self.pins.append, now=now, tracker=name)

    def replies(self, gh, pr_fixes=True):
        """What the `comment_reply` entries detect, as the notes they pin."""
        return [comments_to_me.reply_note(r["payload"]) for r in comments_to_me.replies(gh, ME, pr_fixes, "2026-11-19T09:00:00Z")]

    def test_the_first_pass_only_sets_the_starting_point(self):
        self.run_pass(tracker=[self.event("n1")])
        self.assertEqual(self.pins, [])
        self.run_pass(tracker=[self.event("n1")])
        self.assertEqual(self.pins, [])

    def started(self):
        self.run_pass(GitHub(), now="2026-11-19T09:00:00Z")

    def test_a_mention_a_comment_on_his_pr_and_a_reply_to_him_are_pinned_once(self):
        self.started()
        gh = GitHub(issues=[issue_comment(1, "robin", "hi @me, see", on="5"),
                            issue_comment(2, "rkot1", "why merged?", on="486")],
                    reviews=[review_comment(3, "robin", "agreed", on="489", reply_to=30)],
                    authors={"486": ME}, review_authors={30: ME})
        notes = self.replies(gh)
        self.assertEqual([n["key"] for n in notes], ["gh:1", "gh:2", "gh:3"])
        self.assertIn("robin", notes[0]["title"])
        self.assertEqual(notes[1]["link"], "https://gh/486#c2")

    def test_not_his_own_not_a_bot_and_not_about_others(self):
        self.started()
        bot = issue_comment(4, "ci", "@me build", on="5")
        bot["user"]["type"] = "Bot"
        gh = GitHub(issues=[issue_comment(1, ME, "@me note", on="486"), bot,
                            issue_comment(2, "robin", "@meow and @mel", on="5"),
                            issue_comment(3, "robin", "fine", on="7")], authors={"486": ME})
        self.assertEqual(self.replies(gh), [])

    def test_review_comments_on_his_pr_belong_to_pr_fixes_while_it_is_on(self):
        gh = GitHub(reviews=[review_comment(5, "robin", "rename this", on="486")], authors={"486": ME})
        self.assertEqual(self.replies(gh, pr_fixes=True), [])
        self.assertEqual([n["key"] for n in self.replies(gh, pr_fixes=False)], ["gh:5"])

    def test_tracker_comments_and_mentions_are_pinned_once_other_events_are_not(self):
        self.started()
        events = [{"id": "n1", "type": "task_comment_created", "isRead": False,
                   "eventData": {"taskTitle": "Battery estimates"}, "resourceId": "t1"},
                  {"id": "n2", "type": "task_status_changed", "isRead": False, "eventData": {"taskTitle": "X"},
                   "resourceId": "t2"},
                  {"id": "n3", "type": "user_mentioned", "isRead": True, "eventData": {"taskTitle": "Y"},
                   "resourceId": "t3"}]
        self.run_pass(GitHub(), tracker=events)
        self.run_pass(GitHub(), tracker=events)
        self.assertEqual([p["key"] for p in self.pins], ["acme:n1"])
        self.assertIn("Battery estimates", self.pins[0]["title"])
        self.assertEqual(json.loads(self.state.read_text())["seen"], ["acme:n1"])

    def event(self, eid="n1"):
        return {"id": eid, "type": "task_comment_created", "isRead": False, "eventData": {"taskTitle": "T"}}

    def test_the_first_pass_stores_qualified_keys(self):
        self.run_pass(GitHub(), tracker=[self.event("n1")])
        self.assertEqual(json.loads(self.state.read_text())["seen"], ["acme:n1"])

    def test_an_old_state_file_with_plain_ids_pins_nothing_again(self):
        self.started()
        state = json.loads(self.state.read_text())
        self.state.write_text(json.dumps(dict(state, seen=["n1", "n2"])))
        self.run_pass(GitHub(), tracker=[self.event("n1"), self.event("n2")])
        self.assertEqual(self.pins, [])
        self.assertEqual(json.loads(self.state.read_text())["seen"], ["acme:n1", "acme:n2"])

    def test_an_event_already_pinned_under_its_full_key_is_not_pinned_again(self):
        self.started()
        state = json.loads(self.state.read_text())
        self.state.write_text(json.dumps(dict(state, seen=["acme:n1"])))
        self.run_pass(GitHub(), tracker=[self.event("n1")])
        self.assertEqual(self.pins, [])

    def test_an_event_whose_corkboard_entry_exists_under_the_former_full_key_is_not_pinned_twice(self):
        # The state write was interrupted: `seen` is empty, but the corkboard already holds the entry.
        self.started()
        board = {"harness:comment:acmetrack:n1"}
        calls = []

        def corkboard(argv, **kwargs):
            calls.append(argv)
            board.add(argv[argv.index("--dedupe-key") + 1])
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        def pin(note):
            with mock.patch.object(comments_to_me.subprocess, "run", corkboard):
                comments_to_me.corkboard_pin(note)

        before = len(board)
        comments_to_me.run([self.event("n1")], self.state, pin, now="2026-11-19T12:00:00Z", tracker="acmetrack")
        self.assertEqual([c[c.index("--dedupe-key") + 1] for c in calls], ["harness:comment:acmetrack:n1"])
        self.assertEqual(len(board), before)

    def test_a_acmetrack_event_is_pinned_under_the_key_it_always_had(self):
        self.started()
        self.run_pass(GitHub(), tracker=[self.event("n1")], name="acmetrack")
        self.assertEqual([p["key"] for p in self.pins], ["acmetrack:n1"])
        self.assertEqual(json.loads(self.state.read_text())["seen"], ["acmetrack:n1"])

    def test_two_trackers_with_the_same_event_id_are_both_pinned_once(self):
        self.started()
        for name in ("acme", "beta", "acme", "beta"):
            self.run_pass(GitHub(), tracker=[self.event("n1")], name=name)
        self.assertEqual([p["key"] for p in self.pins], ["acme:n1", "beta:n1"])
        self.assertEqual(json.loads(self.state.read_text())["seen"], ["acme:n1", "beta:n1"])


if __name__ == "__main__":
    unittest.main()
