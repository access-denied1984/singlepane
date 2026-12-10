"""The engine's Forgejo code host, reviews and threads (task 6b): `post_review` and `reply`. Reads and writes replay the shapes recorded in
`fixtures/forgejo/reviews_recorded.json` (Forgejo 15.0.10, Gitea 1.22 API, anon/harness-sandbox): a review is `POST /pulls/{n}/reviews` with inline
comments given by `new_position`; Forgejo has no reply endpoint (`POST /pulls/{n}/comments/{id}/replies` is 405, `.../reviews/{id}/comments` makes a
comment that has no path and so belongs to no thread), so a reply is a review of one comment on the same line of the same file, which Forgejo shows in
the same conversation; and it has no way to resolve a comment (`POST .../issues/comments/{id}/resolve` is 404), so `resolve` is not supported.
`StubForgejo` answers like the recorded server, with state, so that a second call can be seen to change nothing.
"""
from vataga import shipped
import json
from pathlib import Path

import pytest

from vataga.engine import settings
from vataga.engine.adapters import forgejo

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "forgejo" / "reviews_recorded.json").read_text())
CALLS = RECORDED["calls"]
REPO = RECORDED["repository"]
API = "https://forgejo.example/api/v1"
PR = 17
HEAD = CALLS[11]["request"]["commit_id"]
REVIEW_ROW, COMMENT_ROW = CALLS[11]["body"], CALLS[12]["body"][0]
ISSUE_COMMENT_ROW = CALLS[10]["body"]
USER = REVIEW_ROW["user"]
PATH = COMMENT_ROW["path"]


class StubForgejo:
    """`fetch(method, url, headers, body)`: the reviews, their comments and the issue comments of one PR, as the recorded server keeps them."""

    def __init__(self, me="anon"):
        self.me, self.reviews, self.comments, self.issue_comments, self.writes, self.seen = me, [], {}, [], [], []
        self.next_id = 100

    def new_id(self):
        self.next_id += 1
        return self.next_id

    def add_review(self, body, comments, login="anon", commit=HEAD):
        review = {**REVIEW_ROW, "id": self.new_id(), "user": {**USER, "login": login}, "body": body, "commit_id": commit, "comments_count": len(comments)}
        self.reviews.append(review)
        self.comments[review["id"]] = [{**COMMENT_ROW, "id": self.new_id(), "body": c["body"], "path": c["path"], "position": c.get("new_position", 0),
                                        "original_position": c.get("old_position", 0), "user": {**USER, "login": login},
                                        "pull_request_review_id": review["id"], "updated_at": f"2026-12-07T08:00:{self.next_id % 60:02d}Z"} for c in comments]
        return review

    def __call__(self, method, url, headers, body):
        path, data = url.removeprefix(API).split("?")[0], json.loads(body) if body else None
        self.seen.append((method, path))
        if method != "GET":
            self.writes.append((method, path, data))
        if (method, path) == ("GET", "/user"):
            return 200, {}, json.dumps({"id": 3, "login": self.me}).encode()
        if (method, path) == ("GET", f"/repos/{REPO}/pulls/{PR}"):
            row = json.loads(json.dumps(CALLS[9]["body"]))
            row["head"]["sha"] = HEAD
            return 200, {}, json.dumps(row).encode()
        base = f"/repos/{REPO}/pulls/{PR}/reviews"
        if (method, path) == ("GET", base):
            return 200, {}, json.dumps(self.reviews).encode()
        if (method, path) == ("POST", base):
            return 200, {}, json.dumps(self.add_review(data["body"], data.get("comments") or [])).encode()
        if method == "GET" and path.startswith(base + "/") and path.endswith("/comments"):
            return 200, {}, json.dumps(self.comments.get(int(path.split("/")[-2]), [])).encode()
        if (method, path) == ("GET", f"/repos/{REPO}/issues/{PR}/comments"):
            return 200, {}, json.dumps(self.issue_comments).encode()
        if (method, path) == ("POST", f"/repos/{REPO}/issues/{PR}/comments"):
            row = {**ISSUE_COMMENT_ROW, "id": self.new_id(), "body": data["body"], "user": {**USER, "login": self.me}}
            self.issue_comments.append(row)
            return 201, {}, json.dumps(row).encode()
        return 404, {}, json.dumps({"message": f"not recorded: {method} {path}"}).encode()


def make(stub=None):
    stub = stub or StubForgejo()
    http = forgejo.Transport(lambda: "t0ken", stub, API, 50)
    return forgejo.ForgejoCodeHost(REPO, http, "merge"), stub


DRAFT = {"event": "COMMENT", "body": "looks fine", "comments": [{"path": "a.py", "line": 3, "body": "why?"}, {"path": "b.py", "line": 1, "body": "nit"}]}
MARKER = "<!-- sp:review:abc -->"


# ---- post_review
def test_post_review_sends_the_head_the_event_the_body_with_its_marker_and_each_comment_by_new_position():
    host, stub = make()
    review = host.post_review(PR, HEAD, DRAFT, MARKER)
    assert review == str(stub.reviews[0]["id"])
    [(method, path, sent)] = stub.writes
    assert (method, path) == ("POST", f"/repos/{REPO}/pulls/{PR}/reviews")
    assert sent == {"commit_id": HEAD, "event": "COMMENT", "body": f"looks fine\n\n{MARKER}",
                    "comments": [{"path": "a.py", "new_position": 3, "body": "why?"}, {"path": "b.py", "new_position": 1, "body": "nit"}]}


def test_the_verdicts_of_the_draft_are_forgejos():
    sent = {}
    for event, expected in (("APPROVE", "APPROVED"), ("REQUEST_CHANGES", "REQUEST_CHANGES"), ("COMMENT", "COMMENT")):
        host, stub = make()
        host.post_review(PR, HEAD, {"event": event, "body": "x"}, MARKER)
        sent[event] = stub.writes[0][2]["event"]
        assert sent[event] == expected


def test_a_review_of_mine_that_holds_the_marker_is_returned_and_nothing_is_posted():
    host, stub = make()
    first = host.post_review(PR, HEAD, DRAFT, MARKER)
    stub.writes.clear()
    assert host.post_review(PR, HEAD, DRAFT, MARKER) == first
    assert stub.writes == [] and len(stub.reviews) == 1


def test_a_marker_in_someone_elses_review_is_not_mine():
    host, stub = make()
    stub.add_review(f"x\n\n{MARKER}", [], login="other")
    assert host.post_review(PR, HEAD, DRAFT, MARKER) != str(stub.reviews[0]["id"])
    assert len(stub.writes) == 1


@pytest.mark.parametrize("draft", [
    {"event": "MERGE", "body": ""},
    {"event": "COMMENT", "body": 3},
    {"event": "COMMENT", "comments": [{"path": "", "line": 1, "body": "x"}]},
    {"event": "COMMENT", "comments": [{"path": "a", "line": 0, "body": "x"}]},
    {"event": "COMMENT", "comments": [{"path": "a", "line": 1}]},
    "not a draft",
])
def test_an_invalid_draft_is_a_value_error_before_any_call(draft):
    host, stub = make()
    with pytest.raises(ValueError):
        host.post_review(PR, HEAD, draft, MARKER)
    assert stub.seen == []


# ---- reply
def threaded():
    """A PR with my review of one comment on `PATH` line 1, and a general comment."""
    host, stub = make()
    stub.add_review("rb", [{"path": PATH, "new_position": 1, "body": "first inline"}])
    stub.issue_comments.append({**ISSUE_COMMENT_ROW, "id": 7, "body": "conversation"})
    thread = [t for t in host.threads(PR) if t.id != "conversation"][0]
    stub.writes.clear()
    return host, stub, thread


def test_a_reply_is_a_one_comment_review_on_the_same_line_of_the_same_file_and_joins_the_thread():
    host, stub, thread = threaded()
    comment = host.reply(PR, thread.id, "fixed", MARKER)
    [(method, path, sent)] = stub.writes
    assert (method, path) == ("POST", f"/repos/{REPO}/pulls/{PR}/reviews")
    assert sent == {"commit_id": HEAD, "event": "COMMENT", "body": "",
                    "comments": [{"path": PATH, "new_position": 1, "body": f"fixed\n\n{MARKER}"}]}
    again = [t for t in host.threads(PR) if t.id == thread.id][0]
    assert [c.body for c in again.comments] == ["first inline", f"fixed\n\n{MARKER}"] and again.comments[-1].id == comment


def test_a_reply_that_is_in_the_thread_already_is_returned_and_nothing_is_posted():
    host, stub, thread = threaded()
    first = host.reply(PR, thread.id, "fixed", MARKER)
    stub.writes.clear()
    assert host.reply(PR, thread.id, "fixed", MARKER) == first
    assert stub.writes == []


def test_a_marker_in_a_comment_of_someone_else_is_not_my_reply():
    host, stub, thread = threaded()
    stub.add_review("", [{"path": PATH, "new_position": 1, "body": f"theirs\n\n{MARKER}"}], login="other")
    mine = host.reply(PR, thread.id, "fixed", MARKER)
    assert len(stub.writes) == 1 and mine != str(stub.comments[stub.reviews[-2]["id"]][0]["id"])


def test_a_reply_on_the_conversation_is_a_general_comment():
    host, stub, _ = threaded()
    comment = host.reply(PR, "conversation", "thanks", MARKER)
    [(method, path, sent)] = stub.writes
    assert (method, path, sent) == ("POST", f"/repos/{REPO}/issues/{PR}/comments", {"body": f"thanks\n\n{MARKER}"})
    assert comment == str(stub.issue_comments[-1]["id"])
    stub.writes.clear()
    assert host.reply(PR, "conversation", "thanks", MARKER) == comment and stub.writes == []


def test_a_reply_to_a_thread_the_pr_does_not_have_is_a_value_error_and_posts_nothing():
    host, stub, _ = threaded()
    with pytest.raises(ValueError):
        host.reply(PR, "99999", "x", MARKER)
    assert stub.writes == []


def test_a_reply_whose_post_may_have_gone_through_is_found_by_its_marker():
    host, stub, thread = threaded()
    real = stub.__call__

    def cut(method, url, headers, body):
        answer = real(method, url, headers, body)
        return (500, {}, b'{"message": "boom"}') if method == "POST" and url.endswith("/reviews") else answer
    host.http.fetch = cut
    posted = host.reply(PR, thread.id, "fixed", MARKER)
    assert posted == [c for c in host.threads(PR) if c.id == thread.id][0].comments[-1].id
    assert len([w for w in stub.writes if w[1].endswith("/reviews")]) == 1


# ---- what the host can do
def test_supports_has_the_reviews_and_not_resolve():
    host, _ = make()
    assert {"post_review", "reply", "threads", "reviews_by"} <= host.supports()
    assert "resolve" not in host.supports() and not hasattr(host, "resolve")


def machine(tmp_path, monkeypatch, workflows, extra=""):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "token").write_text("t0ken\n")
    (tmp_path / "machine.toml").write_text("")
    (tmp_path / "engine.toml").write_text(
        f'[skills]\nadapter = "none"\n[repository_defaults]\nworkflows = {json.dumps(workflows)}\n'
        f'[repositories.demo]\nengine = "new"\ntracker = "forgejo:{REPO}"\ncode_host = "forgejo"\n'
        f'host_url = "https://forgejo.example"\ntoken_file = "{tmp_path / "token"}"\n'
        '[repositories.demo.statuses]\nqueue = "queue"\ntaken = "taken"\ndone = "done"\n' + extra)
    return settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)


@pytest.mark.parametrize("workflow", ["pr review", "pr comments"])
def test_the_workflows_that_post_reviews_and_reply_can_be_enabled_for_forgejo(tmp_path, monkeypatch, workflow):
    machine(tmp_path, monkeypatch, [workflow])


RESOLVING = ('[workflows."pr comments".nodes."reply in threads"]\nnext = "owner yes on resolve"\n'      # an ask and a step that resolve the threads after the replies
             '[workflows."pr comments".nodes."owner yes on resolve"]\nkind = "ask"\noptions = ["yes", "no"]\npasses = ["yes"]\nper = ["threads"]\nnext = "resolve threads"\n'
             '[workflows."pr comments".nodes."resolve threads"]\nkind = "action"\ndo = "resolve threads"\npasses = ["ok"]\nper = ["threads"]\nnext = "done"\n'
             '[workflows."pr comments".edges."owner yes on resolve: owner"]\nfrom = "owner yes on resolve"\nto = "@owner"\n')


def test_a_workflow_that_resolves_threads_is_refused_for_forgejo_naming_both(tmp_path, monkeypatch):
    with pytest.raises(settings.SettingsError) as caught:
        machine(tmp_path, monkeypatch, ["pr comments"], RESOLVING)
    assert "resolve" in str(caught.value) and "pr comments" in str(caught.value) and "forgejo" in str(caught.value)
