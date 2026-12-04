"""Detection of `colleague_review` and `comment_reply` queue entries: the PRs that ask the owner for a review (`select`),
what a new head does to the entry of a PR (`on_head_change`) and the comments written to the owner."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from singlepane import cli
from singlepane.adapters.github import colleague_reviews, comments_to_me
from singlepane.core import queue_rule, queue_sources, queue_store
from singlepane.settings import config, workflow

SHA1, SHA2 = "a" * 40, "b" * 40
ME = "owner"


def pull(number, sha=SHA1, *, author="colleague", reviewers=(), teams=(), draft=False, org="acme", kind="User"):
    """A pull request as `gh api repos/{owner}/{repo}/pulls` lists it."""
    return {"number": number, "title": f"PR {number}", "html_url": f"https://github.com/{org}/r/pull/{number}",
            "draft": draft, "user": {"login": author, "type": kind}, "head": {"sha": sha},
            "base": {"repo": {"owner": {"login": org}}},
            "requested_reviewers": [{"login": name} for name in reviewers],
            "requested_teams": [{"slug": slug} for slug in teams]}


def numbers(found):
    return [item["number"] for item in found]


class TestSelect:
    def test_requested_reviewer_takes_the_prs_that_request_the_owner(self):
        prs = [pull(1, reviewers=[ME]), pull(2, reviewers=["other"]), pull(3)]
        assert numbers(colleague_reviews.selected(prs, ME, "requested_reviewer", set())) == [1]

    def test_the_owner_login_is_compared_without_case(self):
        assert numbers(colleague_reviews.selected([pull(1, reviewers=["Owner"])], ME, "requested_reviewer", set())) == [1]

    def test_any_open_pr_takes_every_pr_of_a_colleague(self):
        prs = [pull(1, reviewers=[ME]), pull(2), pull(3, author=ME), pull(4, author="dependabot[bot]", kind="Bot")]
        assert numbers(colleague_reviews.selected(prs, ME, "any_open_pr", set())) == [1, 2]

    def test_team_takes_the_pr_that_requests_a_team_the_owner_belongs_to(self):
        prs = [pull(1, teams=["core"]), pull(2, teams=["infra"]), pull(3)]
        assert numbers(colleague_reviews.selected(prs, ME, "team", {("acme", "core")})) == [1]

    def test_team_without_membership_takes_nothing(self):
        assert colleague_reviews.selected([pull(1, teams=["core"])], ME, "team", set()) == []

    def test_a_team_of_another_organisation_is_not_the_owners_team(self):
        assert colleague_reviews.selected([pull(1, teams=["core"], org="acme")], ME, "team", {("other", "core")}) == []

    @pytest.mark.parametrize("select", colleague_reviews.SELECTS)
    def test_the_owners_own_pr_and_a_draft_are_never_taken(self, select):
        prs = [pull(1, author=ME, reviewers=[ME], teams=["core"]), pull(2, draft=True, reviewers=[ME], teams=["core"])]
        assert colleague_reviews.selected(prs, ME, select, {("acme", "core")}) == []

    def test_an_unknown_select_is_refused(self):
        with pytest.raises(ValueError):
            colleague_reviews.selected([pull(1)], ME, "everyone", set())

    def test_a_pr_carries_the_full_head_and_what_the_entry_shows(self):
        found = colleague_reviews.selected([pull(5, SHA2, reviewers=[ME])], ME, "requested_reviewer", set())
        assert found == [{"number": 5, "sha": SHA2, "title": "PR 5", "author": "colleague",
                          "url": "https://github.com/acme/r/pull/5"}]


def stored(entries):
    return [{"id": f"colleague_review:p:{n}@{s}", "kind": "colleague_review", "ref": f"{n}@{s}", "project": "p",
             "state": "queued", "payload": {"number": n, "sha": s, "title": f"PR {n}"}} for n, s in entries]


def review_wanted(found, change, queued=()):
    source = queue_sources.ColleagueReviewSource("p", lambda: found, change, queued)
    return [(d.kind, d.ref, d.payload["sha"]) for d in source.detect()]


class TestHeadChange:
    HEAD1 = [{"number": 7, "sha": SHA1, "title": "t", "author": "c", "url": "u"}]
    HEAD2 = [{"number": 7, "sha": SHA2, "title": "t", "author": "c", "url": "u"}]

    def test_one_entry_per_pr_head_keyed_by_the_full_sha(self):
        assert review_wanted(self.HEAD1, "supersede") == [("colleague_review", f"7@{SHA1}", SHA1)]

    def test_supersede_lists_only_the_new_head(self):
        assert review_wanted(self.HEAD2, "supersede", stored([(7, SHA1)])) == [("colleague_review", f"7@{SHA2}", SHA2)]

    def test_keep_lists_the_queued_old_head_and_the_new_one(self):
        got = review_wanted(self.HEAD2, "keep", stored([(7, SHA1)]))
        assert got == [("colleague_review", f"7@{SHA1}", SHA1), ("colleague_review", f"7@{SHA2}", SHA2)]

    def test_keep_drops_the_old_head_of_a_pr_no_longer_selected(self):
        assert review_wanted([], "keep", stored([(7, SHA1)])) == []

    def test_keep_lists_one_entry_when_the_head_did_not_move(self):
        assert review_wanted(self.HEAD1, "keep", stored([(7, SHA1)])) == [("colleague_review", f"7@{SHA1}", SHA1)]

    def test_an_unknown_policy_is_refused(self):
        with pytest.raises(ValueError):
            review_wanted(self.HEAD1, "replace")


def sync_store(tmp_path, wanted, sources=("colleague_review", "comment_reply")):
    store = queue_store.Store(tmp_path / "queue.json")
    settings = queue_rule.Settings(**{**queue_rule.DEFAULTS, "sources": frozenset(sources)})
    queue_rule.sync(store, settings, "p", wanted, now=1.0)
    return store


class TestInTheStore:
    def wanted(self, found, change, store=None):
        queued = [e for e in (store.entries() if store else []) if e["kind"] == "colleague_review" and e["state"] == "queued"]
        detections = queue_sources.ColleagueReviewSource("p", lambda: found, change, queued).detect()
        return [(d.kind, d.ref, d.payload) for d in detections]

    HEAD1 = [{"number": 7, "sha": SHA1, "title": "t", "author": "c", "url": "u"}]
    HEAD2 = [{"number": 7, "sha": SHA2, "title": "t", "author": "c", "url": "u"}]

    def test_two_syncs_of_one_head_leave_one_entry(self, tmp_path):
        store = sync_store(tmp_path, self.wanted(self.HEAD1, "supersede"))
        sync_store(tmp_path, self.wanted(self.HEAD1, "supersede", store))
        assert [e["id"] for e in store.entries()] == [f"colleague_review:p:7@{SHA1}"]

    def test_supersede_replaces_the_queued_entry_by_the_new_head(self, tmp_path):
        store = sync_store(tmp_path, self.wanted(self.HEAD1, "supersede"))
        sync_store(tmp_path, self.wanted(self.HEAD2, "supersede", store))
        assert [e["ref"] for e in store.entries()] == [f"7@{SHA2}"]

    def test_keep_leaves_the_old_entry_and_adds_the_new_one(self, tmp_path):
        store = sync_store(tmp_path, self.wanted(self.HEAD1, "keep"))
        sync_store(tmp_path, self.wanted(self.HEAD2, "keep", store))
        sync_store(tmp_path, self.wanted(self.HEAD2, "keep", store))
        assert [e["ref"] for e in store.entries()] == [f"7@{SHA1}", f"7@{SHA2}"]

    @pytest.mark.parametrize("ref", ["7", "7@abc", f"x@{SHA1}", f"7@{SHA1.upper()}"])
    def test_a_colleague_review_ref_is_a_pr_and_a_full_sha(self, tmp_path, ref):
        with pytest.raises(queue_store.QueueError):
            queue_store.Store(tmp_path / "q.json").add("colleague_review", "p", ref, now=1.0)

    @pytest.mark.parametrize("ref", ["7", "7#", "7#x", "x#1", 7])
    def test_a_comment_reply_ref_is_a_number_and_a_comment_id(self, tmp_path, ref):
        with pytest.raises(queue_store.QueueError):
            queue_store.Store(tmp_path / "q.json").add("comment_reply", "p", ref, now=1.0)


class FakeGh:
    """Comments as `gh api repos/{owner}/{repo}/issues/comments` and `.../pulls/comments` list them."""

    def __init__(self, issue=(), review=(), authors=None):
        self.issue, self.review, self.authors = list(issue), list(review), authors or {}

    def issue_comments(self, since):
        return self.issue

    def review_comments(self, since):
        return self.review

    def author_of(self, url):
        return self.authors[url.rsplit("/", 1)[1]]

    def title_of(self, url):
        return f"#{url.rsplit('/', 1)[1]} title"

    def review_comment_author(self, cid):
        return self.authors[f"c{cid}"]


def comment(cid, body, *, login="colleague", number=3, at="2026-12-01T10:00:00Z", kind="User"):
    return {"id": cid, "body": body, "user": {"login": login, "type": kind}, "created_at": at,
            "html_url": f"https://github.com/acme/r/pull/{number}#c{cid}",
            "issue_url": f"https://api.github.com/repos/acme/r/issues/{number}"}


def review_comment(cid, body, number=3, **more):
    found = comment(cid, body, number=number, **more)
    found["pull_request_url"] = f"https://api.github.com/repos/acme/r/pulls/{number}"
    return found


SINCE = "2026-12-01T00:00:00Z"


class TestCommentReply:
    def replies(self, gh, pr_fixes=False):
        return comments_to_me.replies(gh, ME, pr_fixes, SINCE)

    def test_a_comment_mentioning_the_owner_is_a_reply_to_make(self):
        found = self.replies(FakeGh([comment(11, f"@{ME} please look")], authors={"3": "colleague"}))
        assert [(r["ref"], r["payload"]["author"], r["payload"]["number"]) for r in found] == [("3#11", "colleague", 3)]

    def test_the_owners_own_comment_gives_none(self):
        assert self.replies(FakeGh([comment(11, f"@{ME} note to self", login=ME)], authors={"3": ME})) == []

    def test_a_bots_comment_gives_none(self):
        assert self.replies(FakeGh([comment(11, f"@{ME} ci", login="ci[bot]", kind="Bot")])) == []

    def test_a_comment_not_about_the_owner_gives_none(self):
        assert self.replies(FakeGh([comment(11, "hello")], authors={"3": "colleague"})) == []

    def test_a_comment_on_the_owners_pr_is_a_reply_to_make(self):
        assert [r["ref"] for r in self.replies(FakeGh([comment(12, "why?")], authors={"3": ME}))] == ["3#12"]

    def test_a_review_comment_has_an_id_of_its_own(self):
        found = self.replies(FakeGh(issue=[comment(5, f"@{ME} x")], review=[review_comment(5, f"@{ME} y")],
                                    authors={"3": "colleague"}))
        assert sorted(r["ref"] for r in found) == ["3#5", "3#r5"]

    def test_a_review_comment_on_the_owners_pr_is_left_to_pr_fixes_while_they_are_on(self):
        gh = FakeGh(review=[review_comment(6, "rename it")], authors={"3": ME})
        assert self.replies(gh, pr_fixes=True) == []
        assert [r["ref"] for r in self.replies(gh, pr_fixes=False)] == ["3#r6"]

    def test_an_older_comment_than_the_starting_point_gives_none(self):
        assert self.replies(FakeGh([comment(11, f"@{ME} x", at="2026-11-30T23:59:59Z")], authors={"3": "colleague"})) == []


class TestCommentSource:
    def detect(self, found, queued=()):
        return queue_sources.CommentReplySource("p", lambda: found, queued).detect()

    FOUND = [{"ref": "3#11", "payload": {"number": 3, "author": "colleague", "url": "u", "title": "t", "text": "x"}}]

    def test_a_reply_becomes_a_comment_reply_detection(self):
        got = self.detect(self.FOUND)
        assert [(d.kind, d.project, d.ref) for d in got] == [("comment_reply", "p", "3#11")]

    def test_a_queued_reply_stays_listed_until_something_starts_it(self, tmp_path):
        store = sync_store(tmp_path, [(d.kind, d.ref, d.payload) for d in self.detect(self.FOUND)])
        sync_store(tmp_path, [(d.kind, d.ref, d.payload) for d in self.detect([], store.entries())])
        assert [e["id"] for e in store.entries()] == ["comment_reply:p:3#11"]


def project_of(tmp_path, tables=None):
    return config.Project(name="p", repo=str(tmp_path / "p"), key="P", tracker="acme", delivery="pr",
                          workflow=workflow.build(project=tables or {}, project_name="p"))


class TestSettings:
    def test_the_defaults(self):
        document = workflow.build()
        assert (document.colleague_review.select, document.colleague_review.on_head_change) == ("requested_reviewer", "supersede")

    @pytest.mark.parametrize("select", colleague_reviews.SELECTS)
    @pytest.mark.parametrize("change", colleague_reviews.HEAD_CHANGES)
    def test_every_value_is_accepted(self, select, change):
        document = workflow.build(project={"colleague_review": {"select": select, "on_head_change": change}}, project_name="p")
        assert (document.colleague_review.select, document.colleague_review.on_head_change) == (select, change)

    @pytest.mark.parametrize("key,value", [("select", "everyone"), ("on_head_change", "replace")])
    def test_a_wrong_value_stops_the_load(self, key, value):
        with pytest.raises(workflow.WorkflowError, match=f"colleague_review.{key}"):
            workflow.build(project={"colleague_review": {key: value}}, project_name="p")


class TestWanted:
    """`cli.wanted_work` for a project whose `sources` name the two kinds."""

    def setup_method(self):
        self.prs, self.comments = [], []

    def wanted(self, tmp_path, tables=None, stored=(), sources=("colleague_review", "comment_reply")):
        project = project_of(tmp_path, tables)
        machine = config.Machine({}, {}, None, {"p": project})
        settings = queue_rule.Settings(**{**queue_rule.DEFAULTS, "sources": frozenset(sources)})
        state = tmp_path / "state"
        with patch.object(cli, "state_dir_of", lambda repo: state), \
             patch.object(cli, "pr_projects", lambda machine: [project]), \
             patch.object(cli, "collect_pr_fixes", lambda *a: []), \
             patch.object(colleague_reviews, "gh_me", lambda repo: ME), \
             patch.object(colleague_reviews, "gh_teams", lambda repo: {("acme", "core")}), \
             patch.object(colleague_reviews, "gh_open_prs", lambda repo: self.prs), \
             patch.object(comments_to_me, "GhApi", lambda repo: FakeGh(self.comments, authors={"3": "colleague"})):
            return cli.wanted_work(machine, project, settings, [], tmp_path / "mode.json", {}, lambda text: None,
                                   stored=list(stored))

    def test_the_default_select_lists_the_pr_that_requests_the_owner(self, tmp_path):
        self.prs = [pull(1, reviewers=[ME]), pull(2)]
        assert self.wanted(tmp_path) == [("colleague_review", f"1@{SHA1}", {"number": 1, "sha": SHA1, "title": "PR 1",
                                          "author": "colleague", "url": "https://github.com/acme/r/pull/1"})]

    def test_select_team_follows_the_membership(self, tmp_path):
        self.prs = [pull(1, teams=["core"]), pull(2, teams=["infra"])]
        got = self.wanted(tmp_path, {"colleague_review": {"select": "team"}})
        assert [ref for _, ref, _ in got] == [f"1@{SHA1}"]

    def test_a_kind_the_sources_leave_out_reads_nothing(self, tmp_path):
        self.prs = [pull(1, reviewers=[ME])]
        assert self.wanted(tmp_path, sources=("card",)) == []

    def test_the_first_pass_for_comments_sets_the_starting_point_only(self, tmp_path):
        self.comments = [comment(11, f"@{ME} hi")]
        assert self.wanted(tmp_path) == []
        state = json.loads((tmp_path / "state" / "comment-replies.json").read_text())
        assert "since" in state

    def test_a_comment_after_the_starting_point_is_listed_once(self, tmp_path):
        (tmp_path / "state").mkdir()
        (tmp_path / "state" / "comment-replies.json").write_text(json.dumps({"since": SINCE, "last": []}))
        self.comments = [comment(11, f"@{ME} hi")]
        first = self.wanted(tmp_path)
        assert [ref for _, ref, _ in first] == ["3#11"]
        queued = [{"kind": "comment_reply", "project": "p", "ref": "3#11", "state": "queued", "payload": first[0][2]}]
        again = self.wanted(tmp_path, stored=queued)
        assert [ref for _, ref, _ in again] == ["3#11"]


def test_the_two_kinds_never_start_for_want_of_a_launcher():
    held = cli.UNLAUNCHED_KINDS
    assert {"colleague_review", "comment_reply"} <= set(held)


class TestTick:
    """One tick on a project that takes both kinds: the entry appears once and nothing starts it."""

    def tick(self, tmp_path, change="supersede"):
        from test_queue_tick import Tick
        tick = Tick(tmp_path, {"a": {"sources": ["colleague_review", "comment_reply"]}}, names=("a",))
        tick.machine.projects["a"] = config.Project(**{**tick.projects["a"].__dict__, "delivery": "pr", "workflow": workflow.build(
            project={"queue": {"sources": ["colleague_review", "comment_reply"]}, "colleague_review": {"on_head_change": change}},
            project_name="a")})
        return tick

    def run(self, tick, prs):
        patches = [patch.object(colleague_reviews, "gh_me", lambda repo: ME),
                   patch.object(colleague_reviews, "gh_open_prs", lambda repo: prs),
                   patch.object(cli, "pr_projects", lambda machine: list(machine.projects.values()))]
        for each in patches:
            each.start()
        try:
            return tick.run()
        finally:
            for each in patches:
                each.stop()

    def entries(self, tick):
        return [(e["id"], e["state"]) for e in queue_store.Store(queue_store.path_of(tick.controls_file)).entries()]

    def test_a_pr_requesting_the_owner_is_queued_once_over_two_syncs_and_not_started(self, tmp_path):
        tick, prs = self.tick(tmp_path), [pull(1, reviewers=[ME])]
        assert self.run(tick, prs) == []
        assert self.run(tick, prs) == []
        assert self.entries(tick) == [(f"colleague_review:a:1@{SHA1}", "queued")]

    def test_a_new_head_supersedes_the_queued_entry(self, tmp_path):
        tick = self.tick(tmp_path)
        self.run(tick, [pull(1, SHA1, reviewers=[ME])])
        self.run(tick, [pull(1, SHA2, reviewers=[ME])])
        assert self.entries(tick) == [(f"colleague_review:a:1@{SHA2}", "queued")]

    def test_keep_holds_both_heads(self, tmp_path):
        tick = self.tick(tmp_path, "keep")
        self.run(tick, [pull(1, SHA1, reviewers=[ME])])
        self.run(tick, [pull(1, SHA2, reviewers=[ME])])
        self.run(tick, [pull(1, SHA2, reviewers=[ME])])
        assert [e for e, _ in self.entries(tick)] == [f"colleague_review:a:1@{SHA1}", f"colleague_review:a:1@{SHA2}"]
