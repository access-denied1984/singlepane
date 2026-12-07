"""The engine's Forgejo code host. Reads and writes replay `fixtures/forgejo/host_recorded.json`: the answers of the real Forgejo API
(15.0.10, Gitea 1.22 API) for anon/harness-sandbox while a script made two PRs, edited and retargeted them, set commit statuses, posted a review,
pushed over the head of one and merged it (refused on the old head, refused with 405 while the server was still checking, then accepted).
The one thing the sandbox cannot make is a resolved review comment (this Forgejo has no API for it): that answer is the recorded one with `resolver` set.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from singlepane.engine import ports, run, settings, trackers
from singlepane.engine.adapters import forgejo
from singlepane.ports.tracker import TrackerError

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "forgejo" / "host_recorded.json").read_text())
N = RECORDED["numbers"]
CALLS = RECORDED["calls"]
API = "https://forgejo.example/api/v1"
REPO = RECORDED["repository"]
(USER, REPO_ROW, MAIN, MISSING, BRANCH_A, LIST_BEFORE, CREATE_A, CREATE_AGAIN, CREATE_B, LIST_OPEN, PR_A_FIRST, EDIT_A, PR_A_EDITED, RETARGET_B, PR_B) = range(15)
STATUS_NONE, STATUS_PENDING, STATUS_SUCCESS, STATUS_FAILURE, STATUS_ERROR, STATUS_WARNING, STATUS_TWO = range(15, 22)
REVIEW_POST, REVIEWS, REVIEW_COMMENTS, _, _, ISSUE_COMMENT_POST, ISSUE_COMMENTS = range(22, 29)
PR_A_MOVED, MERGE_STALE, MERGE_WAIT, MERGE_OK, PR_A_MERGED, MERGE_AGAIN, _, BRANCH_MAIN, COMMIT_MERGE, COMMIT_ROOT, COMMIT_HEAD, LIST_ALL = range(30, 42)
MERGE_OK = 33


def call(index):
    return CALLS[index]


def answer(index, status=None, body=None):
    one = call(index)
    return (status or one["status"], body if body is not None else one["body"], one["headers"])


def url_of(index):
    return call(index)["url"]


class Seq:
    """Answers given one after the other (the last is kept)."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def next(self):
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def plain(url):
    """The url without the page size the transport adds (single reads were recorded without it)."""
    return url.replace("?limit=50&", "?").replace("&limit=50", "").replace("?limit=50", "")


class Replay:
    """`fetch(method, url, headers, body)` over the recorded answers named by their index; `extra` adds `(method, url) -> answer or Seq`."""

    def __init__(self, *indexes, extra=None):
        self.answers = {(call(i)["method"], plain(call(i)["url"])): answer(i) for i in indexes}
        self.answers.update({(method, plain(url)): got for (method, url), got in (extra or {}).items()})
        self.seen, self.writes, self.types = [], [], []

    def __call__(self, method, url, headers, body):
        self.seen.append((method, url))
        self.types.append((method, headers.get("Content-Type")))
        if method != "GET":
            self.writes.append((method, url, json.loads(body) if body else None))
        if (method, plain(url)) not in self.answers:
            return 404, {}, json.dumps({"message": f"not recorded: {method} {url}"}).encode()
        got = self.answers[(method, plain(url))]
        status, payload, reply = got.next() if isinstance(got, Seq) else got
        return status, dict(reply), json.dumps(payload).encode()


def make(*indexes, extra=None, method="merge"):
    replay = Replay(*indexes, extra=extra)
    http = forgejo.Transport(lambda: "t0ken", replay, API, 50)
    host = forgejo.ForgejoCodeHost(REPO, http, method)
    host.pause = lambda seconds: None
    return host, replay


def merge_answers(*codes):
    return Seq(*(answer(i) for i in codes))


# ---- one PR
def test_pr_reads_the_fields_the_engine_uses():
    host, _ = make(PR_B)
    pr = host.pr(N["pr_b"])
    assert (pr.number, pr.state, pr.branch, pr.base, pr.head) == (N["pr_b"], "open", N["branch_b"], N["target"], call(PR_B)["body"]["head"]["sha"])
    assert (pr.title, pr.author, pr.draft, pr.head_repo, pr.merge_commit) == (call(PR_B)["body"]["title"], "anon", False, REPO, "")


def test_a_merged_pr_says_merged_and_its_merge_commit():
    host, _ = make(PR_A_MERGED)
    pr = host.pr(N["pr_a"])
    assert (pr.state, pr.merge_commit) == ("merged", N["merge_commit"])


def test_me_default_branch_and_branch_head():
    host, _ = make(USER, REPO_ROW, MAIN, MISSING)
    assert host.me() == "anon" and host.default_branch() == "main"
    assert host.branch_head("main") == call(MAIN)["body"]["commit"]["id"]
    assert host.branch_head(f"nothere-{N['branch_a'][5:]}") is None


# ---- finding PRs
def test_pr_for_branch_takes_the_open_pr_else_the_merged_one():
    host, _ = make(LIST_ALL)
    assert host.pr_for_branch(N["branch_b"]).number == N["pr_b"]
    merged = host.pr_for_branch(N["branch_a"])
    assert (merged.number, merged.state) == (N["pr_a"], "merged")
    assert host.pr_for_branch("no-such-branch") is None


def test_open_prs_are_the_open_ones_only():
    host, replay = make(LIST_OPEN)
    assert [pr.number for pr in host.open_prs()] == [11, 10, 9, 8]
    assert replay.seen == [("GET", url_of(LIST_OPEN))]


def test_a_pr_list_that_stops_short_is_an_incomplete_read():
    body = call(LIST_OPEN)["body"]
    host, _ = make(extra={("GET", url_of(LIST_OPEN)): (200, body, {"x-total-count": "9"})})
    with pytest.raises(ports.IncompleteRead):
        host.open_prs()


def test_every_request_says_its_body_is_json():
    """Live: Forgejo answers 422 `[Head]: Required` to a PR create whose body is not declared JSON (urllib then sends it as a form)."""
    host, replay = make(LIST_BEFORE, CREATE_A)
    host.open_pr(N["branch_a"], "main", "t", "b")
    assert ("POST", "application/json") in replay.types


def test_open_pr_finds_an_existing_pr_before_it_creates():
    host, replay = make(LIST_ALL)
    pr = host.open_pr(N["branch_b"], "main", "t", "b")
    assert pr.number == N["pr_b"] and replay.writes == []


def test_open_pr_creates_when_the_branch_has_none():
    host, replay = make(LIST_BEFORE, CREATE_A)
    pr = host.open_pr(N["branch_a"], "main", call(CREATE_A)["request"]["title"], "first body")
    assert pr.number == N["pr_a"] and pr.state == "open"
    assert replay.writes == [("POST", url_of(CREATE_A), call(CREATE_A)["request"])]


def test_open_pr_after_a_refused_create_returns_the_pr_that_is_there_now():
    pr_row = call(CREATE_A)["body"]
    lists = Seq(answer(LIST_BEFORE), (200, [pr_row], {"x-total-count": "1"}))
    host, replay = make(CREATE_AGAIN, extra={("GET", url_of(LIST_BEFORE)): lists})
    assert host.open_pr(N["branch_a"], "main", "A", "again").number == N["pr_a"]
    assert [w[0] for w in replay.writes] == ["POST"]


def test_a_merged_pr_of_the_branch_is_not_reopened_by_open_pr():
    host, replay = make(LIST_ALL, extra={("POST", f"{API}/repos/{REPO}/pulls"): answer(CREATE_A)})
    host.open_pr(N["branch_a"], "main", "A", "again")
    assert [w[0] for w in replay.writes] == ["POST"]


# ---- edits
def test_edit_pr_writes_only_a_changed_body():
    host, replay = make(PR_A_FIRST, EDIT_A)
    assert host.edit_pr(N["pr_a"], call(PR_A_FIRST)["body"]["body"]) is False and replay.writes == []
    assert host.edit_pr(N["pr_a"], "edited body") is True
    assert replay.writes == [("PATCH", url_of(EDIT_A), {"body": "edited body"})]


def test_retarget_writes_the_base_only_when_it_differs():
    host, replay = make(PR_B, RETARGET_B)
    assert host.retarget(N["pr_b"], N["target"]) is False and replay.writes == []
    assert host.retarget(N["pr_b"], "main") is True
    assert replay.writes == [("PATCH", url_of(RETARGET_B), {"base": "main"})]


# ---- merge
def test_merge_sends_the_head_and_the_method():
    host, replay = make(PR_A_MOVED, MERGE_OK)
    head = N["head_a2"]
    assert host.merge(N["pr_a"], head) is True
    assert replay.writes == [("POST", url_of(MERGE_OK), {"Do": "merge", "head_commit_id": head})]


@pytest.mark.parametrize("method,do", [("merge", "merge"), ("squash", "squash"), ("rebase", "rebase")])
def test_merge_method_is_the_forgejo_do(method, do):
    host, replay = make(PR_A_MOVED, MERGE_OK, method=method)
    host.merge(N["pr_a"], N["head_a2"])
    assert replay.writes[0][2]["Do"] == do


def test_merge_with_a_head_the_pr_has_moved_from_is_a_stale_head_and_writes_nothing():
    host, replay = make(PR_A_MOVED)
    with pytest.raises(ports.StaleHead):
        host.merge(N["pr_a"], N["head_a"])
    assert replay.writes == []


def test_merge_refused_by_forgejo_for_an_out_of_date_head_is_a_stale_head():
    host, replay = make(PR_A_MOVED, MERGE_STALE)         # the PR read says the head is the asked one, the push came after
    with pytest.raises(ports.StaleHead):
        host.merge(N["pr_a"], N["head_a2"])


def test_merge_asks_again_while_forgejo_is_still_checking_the_pr():
    key = ("POST", url_of(MERGE_OK))
    host, replay = make(PR_A_MOVED, extra={key: merge_answers(MERGE_WAIT, MERGE_WAIT, MERGE_OK)})
    assert host.merge(N["pr_a"], N["head_a2"]) is True
    assert len(replay.writes) == 3


def test_merge_gives_up_after_the_server_keeps_saying_try_again():
    key = ("POST", url_of(MERGE_OK))
    host, replay = make(PR_A_MOVED, extra={key: merge_answers(MERGE_WAIT)})
    with pytest.raises(TrackerError):
        host.merge(N["pr_a"], N["head_a2"])
    assert len(replay.writes) == forgejo.MERGE_TRIES


def test_a_pr_merged_at_the_head_already_is_not_merged_again():
    host, replay = make(PR_A_MERGED)
    assert host.merge(N["pr_a"], N["head_a2"]) is False and replay.writes == []


def test_a_closed_pr_without_a_merge_is_not_merged():
    body = {**call(PR_A_MOVED)["body"], "state": "closed", "merged": False}
    host, replay = make(extra={("GET", url_of(PR_A_MOVED)): (200, body, {})})
    with pytest.raises(TrackerError):
        host.merge(N["pr_a"], N["head_a2"])
    assert replay.writes == []


# ---- checks
@pytest.mark.parametrize("index,expected", [(STATUS_NONE, "none"), (STATUS_PENDING, "pending"), (STATUS_SUCCESS, "passed"), (STATUS_FAILURE, "failed"),
                                            (STATUS_ERROR, "failed"), (STATUS_WARNING, "failed"), (STATUS_TWO, "failed")])
def test_checks_map_forgejo_states_to_the_engines(index, expected):
    host, _ = make(index)
    assert host.checks(call(index)["body"]["sha"] or N["head_a"]) == expected


def test_checks_of_a_commit_status_list_with_one_pending_is_pending():
    body = {**call(STATUS_SUCCESS)["body"], "state": "pending", "total_count": 2}
    host, _ = make(extra={("GET", url_of(STATUS_SUCCESS)): (200, body, {})})
    assert host.checks(N["head_a"]) == "pending"


def test_checks_without_a_state_for_a_counted_status_is_not_trusted():
    body = {**call(STATUS_SUCCESS)["body"], "state": "mystery"}
    host, _ = make(extra={("GET", url_of(STATUS_SUCCESS)): (200, body, {})})
    with pytest.raises(TrackerError):
        host.checks(N["head_a"])


# ---- history
def test_first_parents_leave_out_the_commit_itself_and_end_on_the_old_target():
    host, _ = make(COMMIT_MERGE, COMMIT_ROOT)
    assert host.first_parents(N["merge_commit"], 1) == [N["main_before"]]
    assert host.first_parents(N["merge_commit"], 5) == [N["main_before"]]       # the root has no parent: fewer than asked


def test_the_merge_verification_of_a_run_passes_on_the_first_parents():
    host, _ = make(PR_A_MERGED, COMMIT_MERGE)
    ctx = SimpleNamespace(host=host, engine=SimpleNamespace(repository="demo"),
                          loaded=SimpleNamespace(repository_value=lambda repository, key: "merge"))
    done = run.host_merged(ctx, N["pr_a"], None, N["main_before"], "main", N["head_a2"])
    assert done.result == "ok", done


def test_the_merge_verification_does_not_pass_when_the_target_moved():
    host, _ = make(PR_A_MERGED, COMMIT_MERGE)
    ctx = SimpleNamespace(host=host, engine=SimpleNamespace(repository="demo"),
                          loaded=SimpleNamespace(repository_value=lambda repository, key: "merge"))
    assert run.host_merged(ctx, N["pr_a"], None, N["head_a2"], "main", N["head_a2"]).result == "unchecked"


# ---- threads and reviews
def comments_url():
    return url_of(REVIEW_COMMENTS)


def thread_host(resolved=None):
    rows = call(REVIEW_COMMENTS)["body"]
    if resolved:
        rows = [{**row, "resolver": {"id": 3, "login": "anon"}} if row["id"] in resolved else row for row in rows]
    return make(REVIEWS, ISSUE_COMMENTS, extra={("GET", comments_url()): (200, rows, {})})


def test_threads_group_the_comments_of_one_line_and_add_the_conversation():
    host, _ = thread_host()
    threads = host.threads(N["pr_b"])
    inline = [t for t in threads if t.id != "conversation"]
    assert len(inline) == 1
    assert (inline[0].path, inline[0].line, inline[0].resolved) == (f"b-{N['branch_b'][5:]}.txt", 1, False)
    assert [c.body for c in inline[0].comments] == ["inline one", "inline two same line"]
    assert inline[0].id == str(inline[0].comments[0].id)
    conversation = [t for t in threads if t.id == "conversation"][0]
    assert [c.body for c in conversation.comments] == ["conversation comment"] and conversation.resolved is False


def test_a_resolved_comment_makes_its_thread_resolved():
    first = call(REVIEW_COMMENTS)["body"][0]["id"]
    host, _ = thread_host({first})
    inline = [t for t in host.threads(N["pr_b"]) if t.id != "conversation"][0]
    assert inline.resolved is True
    assert [t for t in host.threads(N["pr_b"]) if not t.resolved and t.id != "conversation"] == []


def test_threads_of_a_pr_with_nothing_are_empty():
    host, _ = make(extra={("GET", url_of(REVIEWS)): (200, [], {}), ("GET", url_of(ISSUE_COMMENTS)): (200, [], {})})
    assert host.threads(N["pr_b"]) == []


def test_a_thread_read_that_fails_is_an_incomplete_read():
    host, _ = make(REVIEWS, ISSUE_COMMENTS)         # the review's comments are not answered
    with pytest.raises(ports.IncompleteRead):
        host.threads(N["pr_b"])


def test_reviews_by_lists_my_reviews_only():
    host, _ = make(REVIEWS)
    mine = host.reviews_by(N["pr_b"], "anon")
    assert mine == [{"id": 2, "commit": call(REVIEWS)["body"][0]["commit_id"], "body": "review body", "state": "COMMENT"}]
    assert host.reviews_by(N["pr_b"], "someone-else") == []


# ---- what the host can do, and the settings check
SIX_A = {"pr_for_branch", "open_pr", "pr", "open_prs", "edit_pr", "retarget", "merge", "checks", "branch_head", "default_branch", "me",
         "first_parents", "threads", "reviews_by"}


def test_supports_lists_the_methods_of_6a_only():
    host, _ = make()
    assert host.supports() == frozenset(SIX_A)
    assert not {"post_review", "reply", "resolve"} & host.supports()


def machine(tmp_path, monkeypatch, workflows):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    (tmp_path / "token").write_text("t0ken\n")
    (tmp_path / "machine.toml").write_text("")
    (tmp_path / "engine.toml").write_text(
        f'[skills]\nadapter = "none"\n[repository_defaults]\nworkflows = {json.dumps(workflows)}\n'
        f'[repositories.demo]\nengine = "new"\ntracker = "forgejo:{REPO}"\ncode_host = "forgejo"\n'
        f'host_url = "https://forgejo.example"\ntoken_file = "{tmp_path / "token"}"\n'
        '[repositories.demo.statuses]\nqueue = "queue"\ntaken = "taken"\ndone = "done"\n')
    return settings.load("demo", tmp_path / "machine.toml")


def test_the_shipped_task_workflow_with_the_thread_wait_passes_the_settings_check(tmp_path, monkeypatch):
    loaded = machine(tmp_path, monkeypatch, ["task"])
    assert loaded.repository_value("demo", "merge_waits_for_threads") is True


def test_a_workflow_that_posts_reviews_is_refused_for_forgejo_naming_both(tmp_path, monkeypatch):
    with pytest.raises(settings.SettingsError) as caught:
        machine(tmp_path, monkeypatch, ["pr review"])
    assert "post_review" in str(caught.value) and "pr review" in str(caught.value) and "forgejo" in str(caught.value)


def test_the_registry_connects_a_forgejo_host(tmp_path, monkeypatch):
    loaded = machine(tmp_path, monkeypatch, ["task"])
    assert "forgejo" in trackers.HOSTS
    host = trackers.connect_host(loaded, "demo")
    assert isinstance(host, forgejo.ForgejoCodeHost) and host.supports() == frozenset(SIX_A)
    tracker, host = trackers.connect(loaded, "demo")
    assert isinstance(host, forgejo.ForgejoCodeHost)
