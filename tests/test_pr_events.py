#!/usr/bin/env python3
"""GitHub as an event source: a changed feed becomes `pr.*` events of the pull requests it concerns (Annex E of issue
#23), read from `gh pr list --state all --search updated:>=<cursor>` plus every PR a live run holds; the events are
appended first and the per-repository cursor moves after them. The `gh` doubles follow what the real `gh` (2.46.0) was
seen to do in read-only calls: `gh pr list --json` returns keys in alphabetical order with nulls for what does not
exist; `gh api graphql` takes only `-f`/`-F key=value` pairs after `graphql` (a bare `after=...` is refused with
`accepts 1 arg(s), received 2`). Only the files in `tests/fixtures/github` are answers recorded from the real `gh`
(names replaced); a second page, a list longer than the limit and an answer with `errors` cannot be recorded
read-only, so those are simulated by the doubles below."""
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
    """The `gh` CLI as recorded. `lists` are the answers of `pr list` in order, or `corpus` is every PR of the repository and
    `pr list` answers like GitHub does (`updated:>=` filter, `sort:updated-asc`, `--limit`); `views` by number; `pages` of
    the review-thread query by number and cursor."""
    def __init__(self, lists=(), views=None, pages=None, fail=False, corpus=None, unsorted=False):
        self.lists, self.views, self.pages, self.fail, self.calls = list(lists), views or {}, pages or {}, fail, []
        self.corpus, self.unsorted = corpus, unsorted

    def __call__(self, *args):
        self.calls.append(args)
        if self.fail:
            raise subprocess.CalledProcessError(1, ["gh", *args], stderr="no network")
        if args[:2] == ("pr", "list"):
            return json.dumps(self.listed(args) if self.corpus is not None else self.lists.pop(0))
        if args[:2] == ("pr", "view"):
            return json.dumps(self.views[int(args[2])])
        if args[:2] == ("api", "graphql"):
            return json.dumps(self.pages[self.graphql_key(args)])
        raise AssertionError(args)

    @staticmethod
    def graphql_key(args):
        """`gh api graphql` accepts `-f`/`-F key=value` pairs only; anything else it refuses like the real one did."""
        fields, rest = {}, list(args[2:])
        while rest:
            flag = rest.pop(0)
            if flag not in ("-f", "-F") or not rest or "=" not in rest[0]:
                raise subprocess.CalledProcessError(1, ["gh", *args], stderr="accepts 1 arg(s), received 2")
            key, value = rest.pop(0).split("=", 1)
            fields[key] = value
        assert "query" in fields
        return int(fields["number"]), fields.get("after")

    def listed(self, args):
        option = lambda flag: args[args.index(flag) + 1] if flag in args else ""      # noqa: E731
        words = option("--search").split()
        since = next((w[len("updated:>="):] for w in words if w.startswith("updated:>=")), "")
        wanted = option("--state")
        rows = [r for r in self.corpus if (wanted == "all" or r["state"].lower() == wanted) and r["updatedAt"] >= since]
        ascending = "sort:updated-asc" in words and not self.unsorted
        rows.sort(key=lambda r: r["updatedAt"], reverse=not ascending)
        return rows[:int(option("--limit"))]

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
        self.assertEqual(listing[listing.index("--search") + 1], "sort:updated-asc")
        self.assertEqual(self.cursor(), "2026-12-02T12:00:00Z")

    # merge of a closed PR
    def test_a_pr_merged_since_the_cursor_is_a_merged_event_with_a_deterministic_id(self):
        self.seed_cursor()
        merged = pr(7, "MERGED", mergedAt="2026-12-02T11:00:00Z", mergeCommit={"oid": "c" * 40})
        gh = Gh(lists=[[merged], [merged]])
        self.poller(gh).poll()
        listing = gh.lists_made()[0]
        self.assertEqual(listing[listing.index("--search") + 1], "updated:>=2026-12-02T09:00:00Z sort:updated-asc")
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
    def test_a_page_that_may_be_cut_is_read_on_from_its_last_update_and_nothing_is_missed(self):
        self.seed_cursor()
        corpus = [pr(n, updatedAt=f"2026-12-02T10:0{n}:00Z") for n in range(1, 6)]
        gh = Gh(corpus=corpus, pages={(n, None): threads() for n in range(1, 6)})
        self.assertTrue(self.poller(gh, limit=2).poll())
        self.assertEqual(sorted(e["subject"] for e in self.inbox("pr.head_moved")), [f"pr:{n}" for n in range(1, 6)])
        searches = [c[c.index("--search") + 1] for c in gh.lists_made()]
        self.assertEqual(searches[:3], ["updated:>=2026-12-02T09:00:00Z sort:updated-asc",
                                        "updated:>=2026-12-02T10:02:00Z sort:updated-asc",
                                        "updated:>=2026-12-02T10:03:00Z sort:updated-asc"])
        self.assertEqual(self.cursor(), "2026-12-02T12:00:00Z")
        self.assertEqual(self.reconciled, [])

    def test_a_failure_on_a_later_page_keeps_the_stored_cursor_and_the_next_pass_reads_it_again(self):
        self.seed_cursor()
        corpus = [pr(n, updatedAt=f"2026-12-02T10:0{n}:00Z") for n in range(1, 5)]
        gh = Gh(corpus=corpus, pages={(n, None): threads() for n in (1, 2)})      # the threads of PR 3 are not served
        self.assertFalse(self.poller(gh, limit=2).poll())
        self.assertEqual(self.cursor(), "2026-12-02T09:00:00Z")
        self.assertEqual(len(self.reconciled), 1)
        ids = {e["id"] for e in self.inbox("pr.head_moved")}
        gh = Gh(corpus=corpus, pages={(n, None): threads() for n in range(1, 5)})
        self.assertTrue(self.poller(gh, limit=2).poll())
        again = self.inbox("pr.head_moved")
        self.assertEqual(len(again), 4)
        self.assertTrue(ids <= {e["id"] for e in again})

    def test_a_failure_on_a_later_page_of_the_first_pass_does_not_lose_pr_opened(self):
        corpus = [pr(n, updatedAt=f"2026-12-02T10:0{n}:00Z") for n in range(1, 5)]
        gh = Gh(corpus=corpus, pages={(n, None): threads() for n in (1, 2)})
        self.assertFalse(self.poller(gh, limit=2).poll())
        self.assertIsNone(self.cursor())
        gh = Gh(corpus=corpus, pages={(n, None): threads() for n in range(1, 5)})
        self.assertTrue(self.poller(gh, limit=2).poll())
        self.assertEqual(sorted(e["subject"] for e in self.inbox("pr.opened")), [f"pr:{n}" for n in range(1, 5)])

    def test_recorded_answers_of_the_real_gh_become_events(self):
        fixtures = Path(__file__).resolve().parent / "fixtures" / "github"
        listed = json.loads((fixtures / "pr_list.json").read_text())
        merged = json.loads((fixtures / "pr_list_merged.json").read_text())
        none = json.loads((fixtures / "review_threads_none.json").read_text())
        self.seed_cursor("2026-12-02T00:00:00Z")
        gh = Gh(lists=[listed + merged], pages={(n, None): none for n in (41, 42, 43)})
        self.assertTrue(self.poller(gh).poll())
        self.assertEqual(sorted(e["subject"] for e in self.inbox("pr.opened")), ["pr:41", "pr:42", "pr:43"])
        found = self.inbox("pr.merged")
        self.assertEqual([e["subject"] for e in found], ["pr:40"])
        self.assertEqual(found[0]["data"]["merge_commit"], merged[0]["mergeCommit"]["oid"])

    def test_a_whole_page_in_one_second_cannot_be_split_and_does_not_move_the_cursor(self):
        self.seed_cursor("2026-12-02T10:00:00Z")
        corpus = [pr(n, updatedAt="2026-12-02T10:00:00Z") for n in (1, 2)]
        gh = Gh(corpus=corpus, pages={(1, None): threads(), (2, None): threads()})
        self.assertFalse(self.poller(gh, limit=2).poll())
        self.assertEqual(self.cursor(), "2026-12-02T10:00:00Z")
        self.assertEqual(len(self.reconciled), 1)

    def test_a_full_page_that_is_not_in_order_of_update_is_not_trusted(self):
        self.seed_cursor()
        corpus = [pr(n, updatedAt=f"2026-12-02T10:0{n}:00Z") for n in (1, 2, 3)]
        gh = Gh(corpus=corpus, unsorted=True, pages={(n, None): threads() for n in (1, 2, 3)})
        self.assertFalse(self.poller(gh, limit=2).poll())
        self.assertEqual(self.cursor(), "2026-12-02T09:00:00Z")
        self.assertEqual(len(self.reconciled), 1)

    def test_review_threads_are_asked_for_the_next_page_with_a_field_not_a_bare_argument(self):
        self.seed_cursor()
        pages = {(5, None): threads((False, 21, "reviewer"), more="c1"), (5, "c1"): threads()}
        gh = Gh(lists=[[pr(5)]], pages=pages)
        self.poller(gh).poll()
        asked = [c for c in gh.calls if c[:2] == ("api", "graphql")]
        self.assertEqual(asked[1][asked[1].index("-f") :].count("after=c1"), 1)
        self.assertIn("-f", asked[1][asked[1].index("after=c1") - 1])
        with self.assertRaises(subprocess.CalledProcessError):
            Gh.graphql_key(("api", "graphql", "-f", "query=q", "-F", "number=5", "after=c1"))

    def test_a_graphql_answer_with_errors_is_not_trusted(self):
        self.seed_cursor()
        broken = {**threads((False, 11, "reviewer")), "errors": [{"type": "FORBIDDEN", "message": "a part of the answer is withheld"}]}
        self.assertFalse(self.poller(Gh(lists=[[pr(4)]], pages={(4, None): broken})).poll())
        self.assertEqual(self.cursor(), "2026-12-02T09:00:00Z")
        self.assertEqual(len(self.reconciled), 1)

    def test_a_next_page_without_a_cursor_is_incomplete_not_an_endless_read(self):
        self.seed_cursor()
        page = threads((False, 21, "reviewer"), more="")
        self.assertFalse(self.poller(Gh(lists=[[pr(5)]], pages={(5, None): page})).poll())
        self.assertEqual(self.cursor(), "2026-12-02T09:00:00Z")
        self.assertEqual(len(self.reconciled), 1)

    def test_a_next_page_that_repeats_a_cursor_is_incomplete(self):
        self.seed_cursor()
        pages = {(5, None): threads((False, 21, "reviewer"), more="c1"), (5, "c1"): threads((False, 22, "reviewer"), more="c1")}
        self.assertFalse(self.poller(Gh(lists=[[pr(5)]], pages=pages)).poll())
        self.assertEqual(len(self.reconciled), 1)

    def test_a_thread_without_comments_or_a_page_without_nodes_is_incomplete(self):
        for name, page in (("no comments", {"isResolved": False, "comments": {"nodes": []}}), ("no nodes", None)):
            with self.subTest(name):
                self.reconciled.clear()
                self.seed_cursor()
                answer = threads()
                pagelist = answer["data"]["repository"]["pullRequest"]["reviewThreads"]
                if page is None:
                    del pagelist["nodes"]
                else:
                    pagelist["nodes"] = [page]
                self.assertFalse(self.poller(Gh(lists=[[pr(5)]], pages={(5, None): answer})).poll())
                self.assertEqual(self.cursor(), "2026-12-02T09:00:00Z")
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


class PollAll(unittest.TestCase):
    """One pass over the projects: a project whose repository cannot be named is reconciled and the others go on."""

    def machine(self):
        from types import SimpleNamespace
        make = lambda name, delivery="pr": SimpleNamespace(name=name, repo=f"/{name}", delivery=delivery)      # noqa: E731
        return SimpleNamespace(projects={n: make(n, "local" if n == "loc" else "pr") for n in ("a", "b", "loc")})

    def run_pass(self, slug, outages=None):
        from unittest import mock
        polled, reconciled = [], []
        poller = lambda name, slug, state, reconcile: SimpleNamespace_poll(polled, name, slug, reconcile)      # noqa: E731
        with mock.patch("singlepane.adapters.github.watch.repo_slug", side_effect=slug), \
                mock.patch("singlepane.core.kanban_run.state_dir_of", side_effect=lambda repo: Path(repo)), \
                mock.patch("singlepane.core.run_events.enqueue_reconcile",
                           side_effect=lambda projects, state_dir_of, generation=None: reconciled.append(
                               ([p.name for p in projects], generation))):
            done = pr_events.poll_all(self.machine(), make=poller, outages=outages)
        return done, polled, reconciled

    def test_every_repository_is_read_and_a_local_project_is_left_out(self):
        done, polled, reconciled = self.run_pass(lambda repo: "o" + repo)
        self.assertEqual((done, polled, reconciled), (True, [("a", "o/a"), ("b", "o/b")], []))

    def test_a_repository_that_cannot_be_named_is_reconciled_and_the_others_are_read(self):
        def slug(repo):
            if repo == "/a":
                raise subprocess.CalledProcessError(1, ["gh"], stderr="offline")
            return "o" + repo
        done, polled, reconciled = self.run_pass(slug)
        self.assertEqual((done, polled, [names for names, _ in reconciled]), (False, [("b", "o/b")], [["a"]]))

    def test_one_outage_keeps_one_generation_of_reconcile_events_until_a_read_succeeds(self):
        outages, failing = {}, [True]

        def slug(repo):
            if failing[0] and repo == "/a":
                raise subprocess.CalledProcessError(1, ["gh"], stderr="offline")
            return "o" + repo
        first = self.run_pass(slug, outages)[2][0][1]
        second = self.run_pass(slug, outages)[2][0][1]
        self.assertEqual(first, second)
        failing[0] = False
        self.run_pass(slug, outages)
        self.assertEqual(outages, {})


def SimpleNamespace_poll(polled, name, slug, reconcile):
    class One:
        def poll(self):
            polled.append((name, slug))
            return True
    return One()


if __name__ == "__main__":
    unittest.main()
