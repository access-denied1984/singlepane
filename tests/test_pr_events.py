#!/usr/bin/env python3
"""GitHub as an event source: a changed feed becomes `pr.*` events of the pull requests it concerns (Annex E of issue
#23), read from `gh pr list --state all --search updated:>=<cursor>` plus every PR a live run holds; the events are
appended first and the per-repository cursor moves after them. The answers below have the shape `gh pr list --json`
and the GraphQL `reviewThreads` query return."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.adapters.github import pr_events  # noqa: E402
from singlepane.core import events  # noqa: E402

SLUG = "acme/widgets"
HEAD1, HEAD2 = "a" * 40, "b" * 40


def pr(number, state="OPEN", head=HEAD1, **more):
    return {"number": number, "state": state, "headRefOid": head, "baseRefName": "master", "createdAt": "2026-12-01T10:00:00Z",
            "updatedAt": "2026-12-02T10:00:00Z", "mergedAt": None, "closedAt": None, "mergeCommit": None, **more}


def threads(*rows, more=None, login="me"):
    """One GraphQL page: rows are (resolved, last comment id, last comment author)."""
    nodes = [{"isResolved": done, "comments": {"nodes": [{"databaseId": cid, "author": {"login": who}}]}}
             for done, cid, who in rows]
    page = {"hasNextPage": more is not None, "endCursor": more}
    return {"data": {"viewer": {"login": login}, "repository": {"pullRequest": {"reviewThreads": {"pageInfo": page, "nodes": nodes}}}}}


class Gh:
    """Recorded answers of `gh`: `lists` are the answers of `pr list` in order, `views` of `pr view` by number,
    `pages` of the review-thread query by number and cursor."""
    def __init__(self, lists=(), views=None, pages=None, fail=False):
        self.lists, self.views, self.pages, self.fail, self.calls = list(lists), views or {}, pages or {}, fail, []

    def __call__(self, *args):
        self.calls.append(args)
        if self.fail:
            raise subprocess.CalledProcessError(1, ["gh", *args], stderr="no network")
        if args[:2] == ("pr", "list"):
            return json.dumps(self.lists.pop(0))
        if args[:2] == ("pr", "view"):
            return json.dumps(self.views[int(args[2])])
        if args[:2] == ("api", "graphql"):
            fields = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in args if "=" in a and not a.startswith("query")}
            return json.dumps(self.pages[(int(fields["number"]), fields.get("after"))])
        raise AssertionError(args)

    def lists_made(self):
        return [c for c in self.calls if c[:2] == ("pr", "list")]


class Poll(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.reconciled = []

    def poller(self, gh, limit=100, now="2026-12-02T12:00:00Z"):
        return pr_events.Poller("proj", SLUG, self.state, gh, limit=limit, now=lambda: now,
                                reconcile=lambda: self.reconciled.append(1))

    def seed_cursor(self, value="2026-12-02T09:00:00Z"):
        events.write_atomic(self.state / "events" / pr_events.STATE_FILE, json.dumps({SLUG: {"cursor": value, "heads": {}}}))

    def inbox(self, kind=None):
        return [e for e in events.read(self.state)[0] if kind is None or e["kind"] == kind]

    def cursor(self):
        return events.load_json(self.state / "events" / pr_events.STATE_FILE, {}).get(SLUG, {}).get("cursor")

    def live_run(self, number, phase="RUNNING"):
        (self.state / "kanban").mkdir(parents=True, exist_ok=True)
        (self.state / "kanban" / f"r{number}.json").write_text(json.dumps({"id": f"r{number}", "phase": phase, "pr": {"number": number}}))

    # the initial run
    def test_without_a_cursor_every_open_pr_of_the_owner_is_an_event(self):
        gh = Gh(lists=[[pr(1), pr(2)]], pages={(1, None): threads(), (2, None): threads()})
        self.poller(gh).poll()
        self.assertEqual(sorted(e["subject"] for e in self.inbox("pr.opened")), ["pr:1", "pr:2"])
        listing = gh.lists_made()[0]
        self.assertIn("open", listing)
        self.assertNotIn("--search", listing)
        self.assertEqual(self.cursor(), "2026-12-02T12:00:00Z")

    # merge of a closed PR
    def test_a_pr_merged_since_the_cursor_is_a_merged_event_with_a_deterministic_id(self):
        self.seed_cursor()
        merged = pr(7, "MERGED", mergedAt="2026-12-02T11:00:00Z", mergeCommit={"oid": "c" * 40})
        gh = Gh(lists=[[merged], [merged]])
        self.poller(gh).poll()
        listing = gh.lists_made()[0]
        self.assertEqual(listing[listing.index("--search") + 1], "updated:>=2026-12-02T09:00:00Z")
        self.assertIn("--author", listing)
        self.assertIn("@me", listing)
        self.assertIn("all", listing)
        [found] = self.inbox("pr.merged")
        self.assertEqual((found["subject"], found["data"]["number"], found["data"]["merge_commit"]), ("pr:7", 7, "c" * 40))
        self.seed_cursor()
        self.poller(gh).poll()
        self.assertEqual(len(self.inbox("pr.merged")), 1)

    def test_a_pr_closed_without_a_merge_is_a_closed_event(self):
        self.seed_cursor()
        self.poller(Gh(lists=[[pr(8, "CLOSED", closedAt="2026-12-02T11:00:00Z")]])).poll()
        self.assertEqual([e["subject"] for e in self.inbox("pr.closed")], ["pr:8"])

    def test_a_live_runs_pr_missing_from_the_search_is_read_by_number(self):
        self.seed_cursor()
        self.live_run(9)
        self.live_run(10, phase="SYNCED")
        merged = pr(9, "MERGED", mergedAt="2026-12-01T08:00:00Z", mergeCommit={"oid": "d" * 40})
        gh = Gh(lists=[[]], views={9: merged})
        self.poller(gh).poll()
        self.assertEqual([e["subject"] for e in self.inbox("pr.merged")], ["pr:9"])
        self.assertEqual([c[2] for c in gh.calls if c[:2] == ("pr", "view")], ["9"])

    # a new commit
    def test_a_new_head_is_a_head_moved_event_and_the_same_head_is_not_one_again(self):
        self.seed_cursor()
        gh = Gh(lists=[[pr(3, head=HEAD1)], [pr(3, head=HEAD1)], [pr(3, head=HEAD2)]],
                pages={(3, None): threads()})
        for _ in range(3):
            self.poller(gh).poll()
            self.seed_cursor()
        moved = self.inbox("pr.head_moved")
        self.assertEqual([e["data"]["head"] for e in moved], [HEAD1, HEAD2])
        self.assertEqual(len({e["id"] for e in moved}), 2)

    # a review comment
    def test_unanswered_threads_whose_last_comment_is_not_ours_are_counted(self):
        self.seed_cursor()
        page = threads((False, 11, "reviewer"), (False, 12, "me"), (True, 13, "reviewer"), (False, 14, "other"))
        self.poller(Gh(lists=[[pr(4)]], pages={(4, None): page})).poll()
        [found] = self.inbox("pr.review_activity")
        self.assertEqual((found["data"]["unanswered"], found["data"]["newest_comment"]), (2, 14))

    def test_a_new_comment_at_the_same_head_is_a_new_event(self):
        self.seed_cursor()
        first = threads((False, 11, "reviewer"))
        second = threads((False, 11, "reviewer"), (False, 15, "reviewer"))
        gh = Gh(lists=[[pr(4)], [pr(4)], [pr(4)]], pages={(4, None): first})
        self.poller(gh).poll()
        self.seed_cursor()
        self.poller(gh).poll()
        self.assertEqual(len(self.inbox("pr.review_activity")), 1)
        gh.pages[(4, None)] = second
        self.seed_cursor()
        self.poller(gh).poll()
        found = self.inbox("pr.review_activity")
        self.assertEqual([e["data"]["newest_comment"] for e in found], [11, 15])
        self.assertEqual(len(self.inbox("pr.head_moved")), 1)

    def test_all_threads_answered_is_no_review_event(self):
        self.seed_cursor()
        self.poller(Gh(lists=[[pr(4)]], pages={(4, None): threads((False, 12, "me"), (True, 13, "reviewer"))})).poll()
        self.assertEqual(self.inbox("pr.review_activity"), [])

    def test_review_threads_are_read_page_by_page(self):
        self.seed_cursor()
        pages = {(5, None): threads((False, 21, "reviewer"), more="c1"), (5, "c1"): threads((False, 22, "reviewer"))}
        self.poller(Gh(lists=[[pr(5)]], pages=pages)).poll()
        [found] = self.inbox("pr.review_activity")
        self.assertEqual((found["data"]["unanswered"], found["data"]["newest_comment"]), (2, 22))

    # failures
    def test_a_truncated_page_does_not_move_the_cursor(self):
        self.seed_cursor()
        gh = Gh(lists=[[pr(1), pr(2)]], pages={(1, None): threads(), (2, None): threads()})
        self.assertFalse(self.poller(gh, limit=2).poll())
        self.assertEqual(self.cursor(), "2026-12-02T09:00:00Z")
        self.assertEqual(len(self.inbox("pr.head_moved")), 2)      # what was read is kept: its ids repeat harmlessly
        self.assertEqual(len(self.reconciled), 1)

    def test_an_unreachable_github_does_not_move_the_cursor_and_reconciles_the_live_runs(self):
        self.seed_cursor()
        self.assertFalse(self.poller(Gh(fail=True)).poll())
        self.assertEqual(self.cursor(), "2026-12-02T09:00:00Z")
        self.assertEqual(self.inbox(), [])
        self.assertEqual(len(self.reconciled), 1)

    def test_an_answer_that_is_no_json_is_an_unreachable_github(self):
        self.seed_cursor()
        gh = Gh()
        gh.__class__ = type("Garbled", (Gh,), {"__call__": lambda self, *a: "<html>"})
        self.assertFalse(self.poller(gh).poll())
        self.assertEqual(self.cursor(), "2026-12-02T09:00:00Z")

    def test_a_crash_between_the_events_and_the_cursor_re_reads_with_the_same_ids(self):
        self.seed_cursor()
        gh = Gh(lists=[[pr(6)], [pr(6)]], pages={(6, None): threads((False, 31, "reviewer"))})
        poller = self.poller(gh)
        original = pr_events.events.write_atomic

        def die(path, text):
            raise OSError("killed before the cursor")
        pr_events.events.write_atomic = die
        try:
            with self.assertRaises(OSError):
                poller.poll()
        finally:
            pr_events.events.write_atomic = original
        before = [e["id"] for e in self.inbox()]
        self.assertTrue(before)
        self.assertEqual(self.cursor(), "2026-12-02T09:00:00Z")
        self.assertTrue(self.poller(gh).poll())
        self.assertEqual([e["id"] for e in self.inbox()], before)
        self.assertEqual(self.cursor(), "2026-12-02T12:00:00Z")

    def test_the_events_are_appended_before_the_cursor_moves(self):
        self.seed_cursor()
        order = []
        poller = self.poller(Gh(lists=[[pr(6)]], pages={(6, None): threads()}))
        append, write = pr_events.events.append, pr_events.events.write_atomic
        pr_events.events.append = lambda *a: order.append("event") or append(*a)
        pr_events.events.write_atomic = lambda *a: order.append("cursor") or write(*a)
        try:
            poller.poll()
        finally:
            pr_events.events.append, pr_events.events.write_atomic = append, write
        self.assertEqual(order[-1], "cursor")
        self.assertNotIn("cursor", order[:-1])


if __name__ == "__main__":
    unittest.main()
