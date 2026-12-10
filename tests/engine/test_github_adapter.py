"""The engine's GitHub adapter: facts of a task and its PR, read afresh; `open_pr` and `merge` check first.

Reads replay `fixtures/github/recorded.json`: answers of real `api.github.com` calls (the commands are listed in the
file's `recorded_by`) for access-denied1984/vataga: open task #162, closed task #158, PR #170 and its head. The
check runs of that PR are empty (the repository has no CI), so the other outcomes are built here and marked so.
"""
from vataga import shipped
import json
from pathlib import Path

import pytest

from vataga import cli
from vataga.adapters.github.issues_transport import Transport
from vataga.engine import ports, settings
from vataga.engine.adapters import github
from vataga.ports.tracker import TrackerError

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "github" / "recorded.json").read_text())
REPO = RECORDED["repository"]
API = "https://api.github.com"
HEAD = "b86d53176a44cf4a5a50a5de5dc9404844ab12e2"
BRANCH = "feat/sp-158/engine-settings"


class Replay:
    """`fetch(method, url, headers, body)` over the recorded answers; `extra` holds built (synthetic) ones; every
    request is kept in `seen`, a write also in `writes`."""

    def __init__(self, extra=None):
        self.answers = {(c["method"], c["url"]): (c["status"], c["body"]) for c in RECORDED["calls"]}
        self.answers.update(extra or {})
        self.seen, self.writes = [], []

    def __call__(self, method, url, headers, body):
        self.seen.append((method, url))
        if method != "GET":
            self.writes.append((method, url, json.loads(body) if body else None))
        key = (method, url)
        if key not in self.answers:
            return 404, {}, json.dumps({"message": f"not recorded: {method} {url}"}).encode()
        status, payload = self.answers[key]
        if callable(payload):
            status, payload = payload(json.loads(body) if body else None)
        return status, {}, json.dumps(payload).encode()


def make(extra=None, statuses=None):
    replay = Replay(extra)
    http = Transport(lambda: "t0ken", replay)
    return github.GitHubTracker(REPO, http, statuses or {}, "status/"), github.GitHubCodeHost(REPO, http, "merge"), replay


def url(path):
    return f"{API}/repos/{REPO}{path}"


def pulls_url(branch):
    return url(f"/pulls?head={REPO.split('/')[0]}%3A{branch.replace('/', '%2F')}&state=all&per_page=100")


# ---- facts from recorded answers

def test_facts_of_a_closed_task_with_a_merged_pr():
    tracker, host, _ = make()
    facts = ports.read_facts(tracker, host, 158, BRANCH)
    assert facts.task.number == 158 and facts.task.state == "closed"
    assert facts.closed is True
    assert facts.pr == 170 and facts.head == HEAD and facts.base == "master"
    assert facts.checks == "none"           # the recorded head has no check runs and no statuses


def test_facts_of_an_open_task_without_a_branch():
    tracker, host, _ = make()
    facts = ports.read_facts(tracker, host, 162, None)
    assert facts.task.state == "open" and facts.closed is False
    assert facts.pr is None and facts.head is None and facts.checks == "none"
    assert facts.base == "master"           # the repository's default branch


def test_facts_of_a_branch_without_a_pr_is_pr_none():
    tracker, host, _ = make({("GET", url("/branches/feat/sp-160/engine-github-adapter")): (404, {"message": "Branch not found"})})
    facts = ports.read_facts(tracker, host, 162, "feat/sp-160/engine-github-adapter")
    assert facts.pr is None and facts.head is None


def test_blockers_are_the_open_tasks_that_block():
    tracker, _, _ = make()
    assert tracker.blockers(162) == [row["number"] for row in RECORDED["calls"][3]["body"] if row["state"] == "open"]
    assert tracker.blockers(158) == []


def test_a_blocker_in_another_repository_is_an_error_not_a_blocker():
    other = {"number": 5, "state": "open", "repository_url": "https://api.github.com/repos/someone/else"}
    tracker, _, _ = make({("GET", url("/issues/162/dependencies/blocked_by")): (200, [other])})
    with pytest.raises(github.GitHubError, match="another repository"):
        tracker.blockers(162)


def test_a_missing_task_is_an_error_not_a_fact():
    tracker, host, _ = make()
    with pytest.raises(github.GitHubError):
        ports.read_facts(tracker, host, 99999, None)


def test_facts_read_the_pr_afresh_on_every_call():
    tracker, host, replay = make()
    ports.read_facts(tracker, host, 158, BRANCH)
    ports.read_facts(tracker, host, 158, BRANCH)
    assert [m for m, u in replay.seen if u == pulls_url(BRANCH)] == ["GET", "GET"]
    assert not replay.writes


# ---- checks (answers built here, not recorded)

def runs(*pairs):
    return (200, {"total_count": len(pairs), "check_runs": [{"name": f"c{i}", "status": s, "conclusion": c}
                                                            for i, (s, c) in enumerate(pairs)]})


def checks_of(*pairs, state="pending", statuses=0):
    extra = {("GET", url(f"/commits/{HEAD}/check-runs?per_page=100")): runs(*pairs),
             ("GET", url(f"/commits/{HEAD}/status")): (200, {"state": state, "total_count": statuses, "statuses": []})}
    _, host, _ = make(extra)
    return host.checks(HEAD)


def test_checks_all_green_pass():
    assert checks_of(("completed", "success"), ("completed", "skipped")) == "passed"


def test_checks_one_failure_fails_even_when_another_is_running():
    assert checks_of(("completed", "failure"), ("in_progress", None)) == "failed"


def test_checks_a_running_one_is_pending():
    assert checks_of(("completed", "success"), ("queued", None)) == "pending"


def test_checks_a_failed_commit_status_fails():
    assert checks_of(("completed", "success"), state="failure", statuses=1) == "failed"


def test_checks_none_when_nothing_reports():
    assert checks_of() == "none"


# ---- open_pr: find before create

def test_open_pr_twice_makes_one_pr():
    branch = "feat/sp-160/engine-github-adapter"
    created = {"number": 171, "state": "open", "html_url": "u", "head": {"sha": "a" * 40, "ref": branch},
               "base": {"ref": "master"}, "merged": False}
    state = {"made": False}

    def listing(_):
        return 200, ([created] if state["made"] else [])

    def create(body):
        state["made"] = True
        assert body["head"] == branch and body["base"] == "master"
        return 201, created
    _, host, replay = make({("GET", pulls_url(branch)): (200, listing), ("POST", url("/pulls")): (201, create)})
    first = host.open_pr(branch, "master", "title", "body")
    second = host.open_pr(branch, "master", "title", "body")
    assert first.number == second.number == 171
    assert [w for w in replay.writes if w[0] == "POST"].__len__() == 1


def test_open_pr_reuses_an_existing_open_pr_without_writing():
    branch = "feat/sp-160/engine-github-adapter"
    existing = {"number": 9, "state": "open", "html_url": "u", "head": {"sha": "b" * 40, "ref": branch},
                "base": {"ref": "master"}, "merged": False}
    _, host, replay = make({("GET", pulls_url(branch)): (200, [existing])})
    assert host.open_pr(branch, "master", "t", "b").number == 9
    assert not replay.writes


def test_open_pr_after_an_unsure_create_looks_again_before_failing():
    branch = "feat/sp-160/engine-github-adapter"
    made = {"number": 12, "state": "open", "html_url": "u", "head": {"sha": "c" * 40, "ref": branch},
            "base": {"ref": "master"}, "merged": False}
    seen = {"n": 0}

    def listing(_):
        seen["n"] += 1
        return 200, [made] if seen["n"] > 1 else []
    _, host, replay = make({("GET", pulls_url(branch)): (200, listing),
                            ("POST", url("/pulls")): (502, {"message": "Bad Gateway"})})
    assert host.open_pr(branch, "master", "t", "b").number == 12
    assert len(replay.writes) == 1


# ---- merge: the expected head

def pr_row(number, head, state="open", merged=False):
    return {"number": number, "state": state, "html_url": "u", "head": {"sha": head, "ref": BRANCH},
            "base": {"ref": "master"}, "merged": merged}


def test_merge_with_a_stale_head_is_refused_and_writes_nothing():
    _, host, replay = make({("GET", url("/pulls/5")): (200, pr_row(5, "d" * 40))})
    with pytest.raises(ports.StaleHead):
        host.merge(5, "e" * 40)
    assert not replay.writes


def test_merge_sends_the_expected_head():
    merged = {"merged": True, "sha": "f" * 40}
    _, host, replay = make({("GET", url("/pulls/5")): (200, pr_row(5, "d" * 40)),
                            ("PUT", url("/pulls/5/merge")): (200, merged)})
    host.merge(5, "d" * 40)
    assert replay.writes == [("PUT", url("/pulls/5/merge"), {"sha": "d" * 40, "merge_method": "merge"})]


def test_merge_of_a_pr_already_merged_at_that_head_writes_nothing():
    _, host, replay = make({("GET", url("/pulls/5")): (200, pr_row(5, "d" * 40, "closed", True))})
    host.merge(5, "d" * 40)
    assert not replay.writes


def test_merge_when_the_head_moves_between_the_read_and_the_merge_is_refused():
    _, host, _ = make({("GET", url("/pulls/5")): (200, pr_row(5, "d" * 40)),
                       ("PUT", url("/pulls/5/merge")): (409, {"message": "Head branch was modified"})})
    with pytest.raises(ports.StaleHead):
        host.merge(5, "d" * 40)


# ---- set_status and the queue

STATUSES = {"queue": "ready", "taken": "working", "done": "done"}


def issue(number, labels, state="open"):
    row = dict(RECORDED["calls"][2]["body"])
    return {**row, "number": number, "state": state, "labels": [{"name": name} for name in labels]}


def test_set_status_is_a_no_op_when_already_set():
    tracker, _, replay = make({("GET", url("/issues/162")): (200, issue(162, ["status/working"]))}, STATUSES)
    tracker.set_status(162, "taken")
    assert not replay.writes


def test_set_status_replaces_the_other_status_label():
    tracker, _, replay = make({("GET", url("/issues/162")): (200, issue(162, ["status/ready", "bug"])),
                               ("DELETE", url("/issues/162/labels/status%2Fready")): (200, []),
                               ("POST", url("/issues/162/labels")): (200, [])}, STATUSES)
    tracker.set_status(162, "taken")
    assert replay.writes == [("DELETE", url("/issues/162/labels/status%2Fready"), None),
                             ("POST", url("/issues/162/labels"), {"labels": ["status/working"]})]


def test_set_status_with_an_event_the_settings_do_not_map_is_an_error_naming_it():
    tracker, _, replay = make(statuses=STATUSES)
    with pytest.raises(github.GitHubError, match="no status for the event 'review'"):
        tracker.set_status(162, "review")
    assert not replay.writes


def test_close_closes_an_open_task_with_the_reason_and_says_so():
    tracker, _, replay = make({("GET", url("/issues/162")): (200, issue(162, [])),
                               ("PATCH", url("/issues/162")): (200, issue(162, [], "closed"))}, STATUSES)
    assert tracker.close(162, "completed") is True
    assert replay.writes == [("PATCH", url("/issues/162"), {"state": "closed", "state_reason": "completed"})]


def test_close_refuses_a_reason_outside_the_trackers_set_before_any_request():
    tracker, _, replay = make({("GET", url("/issues/162")): (200, issue(162, []))}, STATUSES)
    with pytest.raises(TrackerError, match="split into #1"):
        tracker.close(162, "split into #1, #2")
    assert not replay.seen


def test_close_is_a_no_op_on_a_closed_task():
    tracker, _, replay = make({("GET", url("/issues/162")): (200, issue(162, [], "closed"))}, STATUSES)
    assert tracker.close(162, "completed") is False and not replay.writes


def test_the_closing_reference_is_githubs_keyword():
    tracker, _, _ = make(statuses=STATUSES)
    assert tracker.closing_reference(162) == "Closes #162"


def test_the_queue_is_the_open_tasks_in_the_queue_status_as_task_entries():
    tracker, _, _ = make({("GET", url("/issues?state=open&labels=status%2Fready&per_page=100")):
                          (200, [issue(7, ["status/ready"]), {**issue(8, ["status/ready"]), "pull_request": {}}]),
                          ("GET", url("/issues/7/sub_issues?per_page=100")): (200, [])},
                         STATUSES)
    assert [(entry.kind, entry.task.number) for entry in tracker.queue()] == [("task", 7)]


def summarised(number, total):
    row = issue(number, ["status/ready"])
    return {**row, "sub_issues_summary": {"total": total, "completed": 0, "percent_completed": 0}}


LIST = ("GET", url("/issues?state=open&labels=status%2Fready&per_page=100"))


def test_github_queue_no_epic_tasks_per_row():
    tracker, _, replay = make({LIST: (200, [summarised(7, 0), summarised(8, 2)])}, STATUSES)
    entries = tracker.queue()
    assert [(entry.kind, (entry.task or entry.epic).number if entry.task else entry.epic.id) for entry in entries] == [("task", 7), ("epic", "8")]
    assert [call for call in replay.seen if "sub_issues" in call[1]] == []
    assert len([call for call in replay.seen if call[1].split("?")[0].endswith("/issues")]) == 1


def test_github_queue_falls_back_without_summary():
    plain = issue(7, ["status/ready"])
    del plain["sub_issues_summary"]
    tracker, _, replay = make({LIST: (200, [plain]), ("GET", url("/issues/7/sub_issues?per_page=100")): (200, [issue(1, [])])}, STATUSES)
    assert [entry.kind for entry in tracker.queue()] == ["epic"]
    assert ("GET", url("/issues/7/sub_issues?per_page=100")) in replay.seen


# ---- settings: statuses as data

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(
        f'[repositories.vataga]\ntracker = "github:{REPO}"\nbase = "master"\n'
        '[repositories.vataga.statuses]\nqueue = "ready"\ntaken = "working"\ndone = "done"\n')
    return tmp_path / "machine.toml"


def test_statuses_are_read_from_the_repository_settings(home):
    loaded = settings.load("vataga", home, shipped=shipped.DIR)
    assert github.statuses_of(loaded, "vataga") == STATUSES


def test_a_status_must_be_a_non_empty_string(home):
    (home.parent / "engine.toml").write_text('[repositories.vataga.statuses]\nqueue = 3\n')
    with pytest.raises(settings.SettingsError, match="repositories.vataga.statuses.queue"):
        settings.load("vataga", home, shipped=shipped.DIR)


def test_the_repository_is_resolved_from_the_tracker_setting(home):
    assert github.slug_of(settings.load("vataga", home, shipped=shipped.DIR), "vataga") == REPO


# ---- the command

def test_engine_facts_prints_the_facts_of_a_task(home, monkeypatch, capsys):
    replay = Replay()
    monkeypatch.setattr(github, "fetch_of", lambda: replay)
    monkeypatch.setattr(github, "token_of", lambda path: "t0ken")
    code = cli.run(["--config", str(home), "engine", "facts", "vataga#158", "--branch", BRANCH])
    out = capsys.readouterr()
    assert code == 0, out.err
    lines = dict(line.split(": ", 1) for line in out.out.splitlines())
    assert lines["pr"] == "170" and lines["head"] == HEAD and lines["checks"] == "none"
    assert lines["closed"] == "True" and lines["base"] == "master"
    assert not replay.writes


def test_engine_facts_with_a_bad_reference_is_a_usage_error(home, capsys):
    assert cli.run(["--config", str(home), "engine", "facts", "vataga"]) == 2
    assert "<repository>#<reference>" in capsys.readouterr().err


# ---- the merge method and the status prefix are settings of the repository

def test_merge_sends_the_configured_merge_method():
    replay = Replay({("GET", url("/pulls/5")): (200, pr_row(5, "d" * 40)),
                     ("PUT", url("/pulls/5/merge")): (200, {"merged": True})})
    github.GitHubCodeHost(REPO, Transport(lambda: "t", replay), "squash").merge(5, "d" * 40)
    assert replay.writes == [("PUT", url("/pulls/5/merge"), {"sha": "d" * 40, "merge_method": "squash"})]


def test_connect_passes_the_settings_merge_method_and_status_prefix(home, tmp_path):
    (home.parent / "engine.toml").write_text(
        f'[repositories.vataga]\ntracker = "github:{REPO}"\nmerge_method = "rebase"\nstatus_prefix = "st: "\n')
    tracker, host = github.connect(settings.load("vataga", home, shipped=shipped.DIR), "vataga")
    assert host.merge_method == "rebase" and tracker.prefix == "st: "


def test_connect_defaults_are_merge_and_status_slash(home):
    tracker, host = github.connect(settings.load("vataga", home, shipped=shipped.DIR), "vataga")
    assert host.merge_method == "merge" and tracker.prefix == "status/"


def test_a_merge_method_outside_the_three_is_refused(home):
    (home.parent / "engine.toml").write_text('[repositories.vataga]\nmerge_method = "fast-forward"\n')
    with pytest.raises(settings.SettingsError, match="repositories.vataga.merge_method"):
        settings.load("vataga", home, shipped=shipped.DIR)


def test_set_status_and_task_use_the_configured_prefix():
    replay = Replay({("GET", url("/issues/162")): (200, issue(162, ["st: ready"])),
                     ("DELETE", url("/issues/162/labels/st%3A%20ready")): (200, []),
                     ("POST", url("/issues/162/labels")): (200, [])})
    tracker = github.GitHubTracker(REPO, Transport(lambda: "t", replay), STATUSES, "st: ")
    assert tracker.task(162).status == "ready"
    tracker.set_status(162, "taken")
    assert replay.writes[-1] == ("POST", url("/issues/162/labels"), {"labels": ["st: working"]})


# ---- the command's failures are messages

def test_engine_facts_without_a_gh_login_is_a_message_and_exit_1(home, monkeypatch, capsys):
    from vataga.ports.tracker import TrackerError

    def no_login(path):
        raise TrackerError("GitHub: no login for `gh`; run `gh auth login`")
    monkeypatch.setattr(github, "token_of", no_login)
    monkeypatch.setattr(github, "fetch_of", lambda: Replay())
    assert cli.run(["--config", str(home), "engine", "facts", "vataga#158"]) == 1
    assert "no login for `gh`" in capsys.readouterr().err


def test_engine_facts_with_a_missing_token_file_is_a_message_and_exit_1(home, capsys):
    (home.parent / "engine.toml").write_text(
        f'[repositories.vataga]\ntracker = "github:{REPO}"\ntoken_file = "{home.parent}/nope"\n')
    assert cli.run(["--config", str(home), "engine", "facts", "vataga#158"]) == 1
    assert "nope" in capsys.readouterr().err


def test_a_task_carries_its_text_for_the_role_that_works_on_it():
    row = {"number": 5, "title": "calc: add power", "state": "open", "labels": [], "body": "with tests", "html_url": "u"}
    assert github.task_of(row, 5, "status/").body == "with tests"
    assert github.task_of({**row, "body": None}, 5, "status/").body == ""


# ---- stacking, epics, splitting

def pull(number, base):
    return {**pr_row(number, HEAD), "base": {"ref": base}}


def test_retarget_moves_the_pr_to_the_new_base_and_writes_nothing_when_it_is_there():
    _, host, replay = make({("GET", url("/pulls/170")): (200, pull(170, "feat/sp-1/x")),
                            ("PATCH", url("/pulls/170")): (200, pull(170, "master"))})
    assert host.retarget(170, "master") is True
    assert replay.writes == [("PATCH", url("/pulls/170"), {"base": "master"})]
    _, host, replay = make({("GET", url("/pulls/170")): (200, pull(170, "master"))})
    assert host.retarget(170, "master") is False and not replay.writes


def test_epic_tasks_are_the_sub_issues():
    tracker, _, _ = make({("GET", url("/issues/9/sub_issues?per_page=100")): (200, [issue(1, []), issue(2, [])])})
    assert tracker.epic_tasks("9") == [1, 2]


def test_split_creates_the_missing_sub_issues_and_not_those_already_there():
    created = {"id": 555, "number": 31}
    tracker, _, replay = make({("GET", url("/issues/9/sub_issues?per_page=100")): (200, [{**issue(30, []), "title": "part one"}]),
                               ("POST", url("/issues")): (201, created),
                               ("POST", url("/issues/9/sub_issues")): (201, {})})
    assert tracker.split(9, [{"title": "part one", "body": ""}, {"title": "part two", "body": "b"}]) == [30, 31]
    assert replay.writes == [("POST", url("/issues"), {"title": "part two", "body": "b"}),
                             ("POST", url("/issues/9/sub_issues"), {"sub_issue_id": 555})]


# ---- the login token is asked for once for a while, not by every request (`gh auth token` is a process each time)

def test_the_login_token_is_asked_once_within_its_lifetime(home, monkeypatch):
    asked, now = [], [100.0]
    monkeypatch.setattr(github, "token_of", lambda path: asked.append(path) or "t0ken")
    monkeypatch.setattr(github, "clock", lambda: now[0])
    loaded = settings.load("vataga", home, shipped=shipped.DIR)
    lifetime = loaded.value("daemon.token_lifetime")
    http = github.transport_of(loaded, "vataga")
    assert [http.token() for _ in range(5)] == ["t0ken"] * 5
    assert len(asked) == 1
    now[0] += lifetime - 1
    http.token()
    assert len(asked) == 1
    now[0] += 2                                     # the lifetime is over: the login is asked again
    http.token()
    assert len(asked) == 2


def test_edit_pr_patches_the_body_and_writes_nothing_when_the_text_is_there():
    row = {"number": 5, "state": "open", "body": "old", "html_url": "u", "head": {"sha": "a" * 40, "ref": BRANCH},
           "base": {"ref": "master"}, "merged": False}
    _, host, replay = make({("GET", url("/pulls/5")): (200, row), ("PATCH", url("/pulls/5")): (200, row)})
    assert host.edit_pr(5, "new") is True
    assert replay.writes == [("PATCH", url("/pulls/5"), {"body": "new"})]
    assert host.edit_pr(5, "old") is False and len(replay.writes) == 1


# ---- comment threads: recorded in access-denied1984/harness-sandbox, PR #21 (see the fixtures' README in the PR)

FIXTURES = Path(__file__).parent / "fixtures" / "github"
SANDBOX = "access-denied1984/harness-sandbox"
GRAPHQL = (API + "/graphql")


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def sandbox(graphql, extra=None):
    """A host on the sandbox repository; `graphql(variables)` answers each GraphQL call, the REST ones are recorded."""
    answers = {("GET", f"{API}/repos/{SANDBOX}/issues/21/comments?per_page=100"): (200, fixture("issue_comments")),
               ("POST", GRAPHQL): (200, lambda body: graphql(body["variables"]))}
    answers.update(extra or {})
    replay = Replay(answers)
    return github.GitHubCodeHost(SANDBOX, Transport(lambda: "t0ken", replay), "merge"), replay


def recorded_graphql(variables):
    if "thread" in variables:
        return 200, fixture("thread_comments_p2")
    return 200, fixture("review_threads_p2" if variables["after"] else "review_threads_p1")


def test_threads_over_two_pages_of_threads_and_two_of_comments_come_back_oldest_first(monkeypatch):
    monkeypatch.setattr(github, "THREADS_PAGE", 1)
    monkeypatch.setattr(github, "COMMENTS_PAGE", 1)
    host, replay = sandbox(recorded_graphql)
    threads = host.threads(21)
    assert [t.id for t in threads] == ["PRRT_kwDOV0xIv87AHO09", "PRRT_kwDOV0xIv87AHO16", "conversation"]
    first, second, general = threads
    assert [c.body for c in first.comments] == ["first thread", "reply in first thread"]
    assert [int(c.id) for c in first.comments] == sorted(int(c.id) for c in first.comments)
    assert (first.path, first.line, first.resolved) == ("probe_229.py", 2, False)
    assert second.resolved is True and [c.body for c in second.comments] == ["second thread (to resolve)"]
    assert general.path is None and general.line is None and [c.body for c in general.comments] == ["conversation comment"]
    assert len([1 for m, u in replay.seen if u == GRAPHQL]) == 3      # two thread pages and one comment page


def reply_page(*comments, more=False):
    return {"data": {"repository": {"pullRequest": {"reviewThreads": {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [{"id": "T1", "isResolved": False, "path": "a.py", "line": 3,
                   "comments": {"pageInfo": {"hasNextPage": more, "endCursor": "c1" if more else None}, "nodes": list(comments)}}]}}}}}


def node(id, login, kind="User", updated="2026-01-01T00:00:00Z", body="b"):
    return {"databaseId": id, "author": {"login": login, "__typename": kind}, "body": body, "updatedAt": updated}


def test_a_bot_is_flagged_by_its_type_or_by_its_login():
    rows = [{"id": 5, "user": {"login": "ci[bot]", "type": "Bot"}, "body": "x", "updated_at": "u"},
            {"id": 3, "user": {"login": "dependabot[bot]", "type": "User"}, "body": "y", "updated_at": "u"},
            {"id": 4, "user": {"login": "kirill", "type": "User"}, "body": "z", "updated_at": "u"}]
    host, _ = sandbox(lambda v: (200, reply_page(node(9, "bot-app", "Bot"), node(10, "kirill"))),
                      {("GET", f"{API}/repos/{SANDBOX}/issues/21/comments?per_page=100"): (200, rows)})
    first, general = host.threads(21)
    assert [c.bot for c in first.comments] == [True, False]
    assert [(c.id, c.bot) for c in general.comments] == [("3", True), ("4", False), ("5", True)]


def test_comments_with_a_deleted_author_are_kept_under_ghost():
    host, _ = sandbox(lambda v: (200, reply_page({**node(9, "x"), "author": None})),
                      {("GET", f"{API}/repos/{SANDBOX}/issues/21/comments?per_page=100"): (200, [])})
    (thread,) = host.threads(21)
    assert thread.comments[0].author == "ghost" and thread.comments[0].bot is False


def test_a_pr_without_conversation_has_no_conversation_thread():
    host, _ = sandbox(lambda v: (200, reply_page(node(9, "x"))),
                      {("GET", f"{API}/repos/{SANDBOX}/issues/21/comments?per_page=100"): (200, [])})
    assert [t.id for t in host.threads(21)] == ["T1"]


def test_a_failed_second_page_of_threads_is_incomplete_not_a_short_list(monkeypatch):
    monkeypatch.setattr(github, "THREADS_PAGE", 1)

    def answer(variables):
        return (200, fixture("review_threads_p1")) if not variables["after"] else (502, {"message": "Bad Gateway"})
    host, _ = sandbox(answer)
    with pytest.raises(ports.IncompleteRead):
        host.threads(21)


def test_a_failed_comment_page_is_incomplete(monkeypatch):
    monkeypatch.setattr(github, "COMMENTS_PAGE", 1)
    host, _ = sandbox(lambda v: (502, {"message": "x"}) if "thread" in v else (200, fixture("review_threads_p1")))
    with pytest.raises(ports.IncompleteRead):
        host.threads(21)


def test_a_failed_conversation_read_is_incomplete():
    host, _ = sandbox(lambda v: (200, reply_page(node(9, "x"))),
                      {("GET", f"{API}/repos/{SANDBOX}/issues/21/comments?per_page=100"): (500, {"message": "x"})})
    with pytest.raises(ports.IncompleteRead):
        host.threads(21)


def test_graphql_errors_and_a_missing_pr_are_incomplete():
    host, _ = sandbox(lambda v: (200, {"errors": [{"message": "boom"}], "data": None}))
    with pytest.raises(ports.IncompleteRead):
        host.threads(21)
    gone = {"data": {"repository": {"pullRequest": None}}}
    host, _ = sandbox(lambda v: (200, gone))
    with pytest.raises(ports.IncompleteRead):
        host.threads(21)


def test_a_next_page_without_a_new_cursor_is_incomplete_not_a_loop():
    page = reply_page(node(9, "x"), more=True)
    page["data"]["repository"]["pullRequest"]["reviewThreads"]["pageInfo"] = {"hasNextPage": True, "endCursor": None}
    host, _ = sandbox(lambda v: (200, page))
    with pytest.raises(ports.IncompleteRead):
        host.threads(21)


def test_open_prs_follow_the_link_header_and_carry_the_new_fields():
    first = json.loads(json.dumps(fixture("pull")))
    second = {**first, "number": 99, "title": "other", "requested_reviewers": [{"login": "rev"}, {"login": "two"}],
              "head": {**first["head"], "repo": None}, "draft": True}
    link = f'<{API}/repositories/1/pulls?state=open&per_page=100&page=2>; rel="next"'
    pages = {f"{API}/repos/{SANDBOX}/pulls?state=open&per_page=100": [first],
             f"{API}/repositories/1/pulls?state=open&per_page=100&page=2": [second]}

    def fetch(method, url, headers, body):
        rows = pages[url]
        return 200, ({"link": link} if len(pages) and rows is pages[next(iter(pages))] else {}), json.dumps(rows).encode()
    host = github.GitHubCodeHost(SANDBOX, Transport(lambda: "t", fetch), "merge")
    prs = host.open_prs()
    assert [p.number for p in prs] == [21, 99]
    assert prs[0].title == first["title"] and prs[0].author == "access-denied1984"
    assert prs[0].head_repo == SANDBOX and prs[0].updated == first["updated_at"] and prs[0].draft is False
    assert prs[1].requested == ("rev", "two") and prs[1].head_repo == "" and prs[1].draft is True


def test_pr_reads_the_recorded_pull():
    host, replay = sandbox(None, {("GET", f"{API}/repos/{SANDBOX}/pulls/21"): (200, fixture("pull"))})
    pr = host.pr(21)
    assert (pr.number, pr.state, pr.branch, pr.base) == (21, "open", "sp-229/threads-probe", "main")
    assert pr.head == fixture("pull")["head"]["sha"] and pr.requested == ()


def test_me_reads_the_login():
    host, _ = sandbox(None, {("GET", f"{API}/user"): (200, fixture("user"))})
    assert host.me() == "access-denied1984"


def test_me_without_a_login_is_an_error():
    host, _ = sandbox(None, {("GET", f"{API}/user"): (200, {})})
    with pytest.raises(github.GitHubError):
        host.me()


# ---- reviews and mentions

ME = "access-denied1984"
HEAD21 = "1dd13025be37784f43863e4a518b9298f800481b"
MARKER = "<!-- vataga access-denied1984/harness-sandbox#review-21 pr reviewer 1 0 -->"
MY_REVIEWS = [6203682986, 6203683129, 6203683245, 6203822032, 6203979021]   # recorded in the sandbox, PR #21


def synthetic(name, key="rows"):
    """Rows built by hand from a GitHub docs page (named in the file's `source`), not recorded: see the fixture."""
    data = fixture(name)
    assert data["synthetic"] and data["source"].startswith("https://docs.github.com/")
    return data[key]
DRAFT = {"event": "COMMENT", "body": "looks odd", "comments": [{"path": "README.md", "line": 3, "body": "why"}]}


def serving(routes):
    """A transport over `routes`: url -> (status, rows, next url or None); every request is kept in `seen`."""
    seen = []

    def fetch(method, url, headers, body):
        seen.append((method, url, json.loads(body) if body else None))
        status, payload, more = routes.get(url, (404, {"message": "not routed"}, None))
        return status, ({"link": f'<{more}>; rel="next"'} if more else {}), json.dumps(payload).encode()
    return Transport(lambda: "t", fetch), seen


def review_host(routes):
    routes = {f"{API}/user": (200, fixture("user"), None), **routes}
    http, seen = serving(routes)
    return github.GitHubCodeHost(SANDBOX, http, "merge"), seen


REVIEWS_URL = f"{API}/repos/{SANDBOX}/pulls/21/reviews"


def test_reviews_by_reads_two_pages_and_keeps_only_mine():
    rows = fixture("reviews") + synthetic("review_other")      # the other user's review is built from the docs
    host, _ = review_host({f"{REVIEWS_URL}?per_page=100": (200, rows[:2], f"{API}/page2"), f"{API}/page2": (200, rows[2:], None)})
    found = host.reviews_by(21, ME)
    assert [r["id"] for r in found] == MY_REVIEWS
    assert found[-1] == {"id": 6203979021, "commit": HEAD21, "body": rows[4]["body"], "state": "COMMENTED"}


@pytest.mark.parametrize("draft", [{**DRAFT, "comments": [{"path": "a", "line": 0, "body": "x"}]},
                                   {**DRAFT, "event": "MERGE"}, {**DRAFT, "comments": [{"path": "a", "line": True, "body": "x"}]},
                                   {**DRAFT, "body": 5}, {"body": "x"}])
def test_post_review_with_an_invalid_draft_is_a_value_error_and_calls_nothing(draft):
    host, seen = review_host({})
    with pytest.raises(ValueError):
        host.post_review(21, HEAD21, draft, MARKER)
    assert seen == []


def test_post_review_returns_my_review_that_holds_the_marker_without_posting():
    host, seen = review_host({f"{REVIEWS_URL}?per_page=100": (200, fixture("reviews"), None)})
    assert host.post_review(21, HEAD21, DRAFT, MARKER) == "6203979021"
    assert [m for m, _, _ in seen if m != "GET"] == []


def test_post_review_with_the_same_body_but_another_marker_posts():
    other = "<!-- vataga access-denied1984/harness-sandbox#review-21 pr reviewer 2 0 -->"
    host, seen = review_host({f"{REVIEWS_URL}?per_page=100": (200, fixture("reviews"), None),
                              REVIEWS_URL: (200, fixture("review_post"), None)})
    assert host.post_review(21, HEAD21, {**DRAFT, "body": "first look"}, other) == "6203981300"
    posts = [(u, b) for m, u, b in seen if m == "POST"]
    assert posts == [(REVIEWS_URL, {"commit_id": HEAD21, "event": "COMMENT", "body": f"first look\n\n{other}",
                                    "comments": [{"path": "README.md", "line": 3, "side": "RIGHT", "body": "why"}]})]


def test_a_marker_in_someone_elses_review_is_not_mine():
    rows = [{**r, "user": {"login": "colleague", "type": "User"}} for r in fixture("reviews")]
    host, seen = review_host({f"{REVIEWS_URL}?per_page=100": (200, rows, None), REVIEWS_URL: (200, fixture("review_post"), None)})
    assert host.post_review(21, HEAD21, DRAFT, MARKER) == "6203981300"


def mention_tracker(issue_rows, pull_rows, extra=None):
    routes = {f"{API}/repos/{SANDBOX}/issues/comments?since=S&per_page=100": (200, issue_rows, None),
              f"{API}/repos/{SANDBOX}/pulls/comments?since=S&per_page=100": (200, pull_rows, None), **(extra or {})}
    http, seen = serving(routes)
    return github.GitHubTracker(SANDBOX, http, {}, "status/"), seen


ISSUE_ROWS, PULL_ROWS = synthetic("mentions_other", "issue_rows"), synthetic("mentions_other", "pull_rows")


def test_mentions_match_me_not_meow_and_leave_out_mine_and_bots():
    tracker, _ = mention_tracker(fixture("issue_comments_since") + ISSUE_ROWS, fixture("pull_comments_since") + PULL_ROWS)
    found = tracker.mentions(ME, "S")
    assert [(m.id, m.where, m.number, m.author) for m in found] == [
        ("issue-5001", "issue", 21, "colleague"), ("issue-5006", "issue", 21, "colleague"), ("review-6001", "review", 21, "colleague")]
    assert found[0].body.startswith("@access-denied1984") and found[0].updated == "2026-12-05T15:10:00Z"
    assert found[0].url.endswith("#issuecomment-5001") and found[2].url.endswith("#discussion_r6001")


def test_my_own_comment_is_not_a_mention_whatever_the_case_of_my_login():
    mine = [{**ISSUE_ROWS[0], "id": 8, "user": {"login": ME.upper(), "type": "User"}}]
    tracker, _ = mention_tracker(mine, [])
    assert tracker.mentions(ME, "S") == []


def test_mention_ids_of_the_two_lists_never_collide():
    same = [{**ISSUE_ROWS[0], "id": 9}]
    pulls = [{**PULL_ROWS[0], "id": 9}]
    tracker, _ = mention_tracker(same, pulls)
    assert sorted(m.id for m in tracker.mentions(ME, "S")) == ["issue-9", "review-9"]


def test_mentions_without_a_since_ask_for_no_date():
    http, seen = serving({f"{API}/repos/{SANDBOX}/issues/comments?per_page=100": (200, [], None),
                          f"{API}/repos/{SANDBOX}/pulls/comments?per_page=100": (200, [], None)})
    assert github.GitHubTracker(SANDBOX, http, {}, "status/").mentions(ME, "") == []


def test_mentions_follow_the_link_header():
    rows = ISSUE_ROWS
    base = f"{API}/repos/{SANDBOX}/issues/comments?since=S&per_page=100"
    tracker, _ = mention_tracker(rows[:1], [], {base: (200, rows[:1], f"{API}/p2"), f"{API}/p2": (200, rows[1:], None)})
    assert [m.id for m in tracker.mentions(ME, "S")] == ["issue-5001", "issue-5006"]


def test_mention_reads_one_comment_of_either_kind():
    tracker, seen = mention_tracker([], [], {f"{API}/repos/{SANDBOX}/issues/comments/5001": (200, ISSUE_ROWS[0], None),
                                             f"{API}/repos/{SANDBOX}/pulls/comments/6001": (200, PULL_ROWS[0], None)})
    assert tracker.mention("issue-5001").id == "issue-5001"
    assert tracker.mention("review-6001").where == "review"


def test_a_deleted_mention_is_none_and_a_failed_read_is_an_error():
    url = f"{API}/repos/{SANDBOX}/issues/comments/5"
    tracker, _ = mention_tracker([], [], {url: (404, fixture("comment_404"), None)})
    assert tracker.mention("issue-5") is None
    tracker, _ = mention_tracker([], [], {url: (500, {"message": "boom"}, None)})
    with pytest.raises(github.GitHubError):
        tracker.mention("issue-5")


def test_a_mention_id_that_is_neither_kind_is_a_value_error():
    tracker, seen = mention_tracker([], [])
    with pytest.raises(ValueError):
        tracker.mention("pr-5")
    assert seen == []


def test_the_fork_pr_names_its_own_repository_and_lists_the_requested_reviewers():
    rows = fixture("pulls") + synthetic("pull_fork")
    prs = {p.number: p for p in map(github.pr_of, rows)}
    assert prs[77].head_repo == "forker/harness-sandbox" != SANDBOX
    assert prs[21].head_repo == SANDBOX
    assert prs[77].requested == ("rev-one", "rev-two")


# ---- replies and resolving (recorded in the sandbox, PR #21: reply_review, reply_conversation, resolve)

from vataga.engine import guard      # noqa: E402

REPLY_MARKER = "<!-- vataga o/r#pr-21 reply in threads 1 T -->"
FIRST_THREAD, SECOND_THREAD = "PRRT_kwDOV0xIv87AHO09", "PRRT_kwDOV0xIv87AHO16"
FIRST_COMMENT = 4811483217
ME_USER = {("GET", f"{API}/user"): (200, fixture("user"))}
REVIEW_REPLY = ("POST", f"{API}/repos/{SANDBOX}/pulls/21/comments/{FIRST_COMMENT}/replies")
CONVERSATION_REPLY = ("POST", f"{API}/repos/{SANDBOX}/issues/21/comments")
COMMENTS = ("GET", f"{API}/repos/{SANDBOX}/issues/21/comments?per_page=100")


def posts(replay):
    return [(m, u, b) for m, u, b in replay.writes if u != GRAPHQL]


def mutations(replay):
    return [b for m, u, b in replay.writes if u == GRAPHQL and "resolveReviewThread" in b["query"]]


def test_a_reply_in_a_review_thread_goes_to_the_replies_of_its_first_comment_and_returns_the_new_id():
    host, replay = sandbox(recorded_graphql, {**ME_USER, REVIEW_REPLY: (201, fixture("reply_review"))})
    assert host.reply(21, FIRST_THREAD, "done", REPLY_MARKER) == str(fixture("reply_review")["id"])
    ((method, url, body),) = posts(replay)
    assert (method, url) == REVIEW_REPLY and body["body"] == f"done\n\n{REPLY_MARKER}"


def test_a_reply_in_the_conversation_is_a_comment_of_the_pr():
    host, replay = sandbox(recorded_graphql, {**ME_USER, CONVERSATION_REPLY: (201, fixture("reply_conversation"))})
    assert host.reply(21, "conversation", "done", REPLY_MARKER) == str(fixture("reply_conversation")["id"])
    ((method, url, body),) = posts(replay)
    assert (method, url) == CONVERSATION_REPLY and body["body"].endswith(REPLY_MARKER)


def conversation_with(body, login="access-denied1984"):
    rows = fixture("issue_comments") + [{**fixture("issue_comments")[0], "id": 9000000000, "body": body, "user": {"login": login, "type": "User"}}]
    return {COMMENTS: (200, rows)}


def test_my_comment_holding_the_marker_is_returned_without_a_post():
    host, replay = sandbox(recorded_graphql, {**ME_USER, **conversation_with(f"done\n\n{REPLY_MARKER}")})
    assert host.reply(21, "conversation", "done", REPLY_MARKER) == "9000000000"
    assert posts(replay) == []


def test_my_comment_with_the_same_text_but_no_marker_is_not_a_reply_already_posted():
    host, replay = sandbox(recorded_graphql, {**ME_USER, **conversation_with("done"), CONVERSATION_REPLY: (201, fixture("reply_conversation"))})
    assert host.reply(21, "conversation", "done", REPLY_MARKER) == str(fixture("reply_conversation")["id"])
    assert len(posts(replay)) == 1


def test_someone_elses_comment_holding_the_marker_does_not_count():
    host, replay = sandbox(recorded_graphql, {**ME_USER, **conversation_with(f"x {REPLY_MARKER}", "other"),
                                              CONVERSATION_REPLY: (201, fixture("reply_conversation"))})
    host.reply(21, "conversation", "done", REPLY_MARKER)
    assert len(posts(replay)) == 1


def test_a_reply_whose_post_failed_unsure_is_found_by_its_marker_instead_of_posted_twice():
    state = {"n": 0}

    def comments(_):
        state["n"] += 1
        return 200, (fixture("issue_comments") if state["n"] == 1 else conversation_with(f"done\n\n{REPLY_MARKER}")[COMMENTS][1])
    host, replay = sandbox(recorded_graphql, {**ME_USER, COMMENTS: (200, comments), CONVERSATION_REPLY: (502, {"message": "x"})})
    assert host.reply(21, "conversation", "done", REPLY_MARKER) == "9000000000"
    assert len(posts(replay)) == 1


def test_a_reply_to_a_thread_the_pr_does_not_have_is_refused_before_any_post():
    host, replay = sandbox(recorded_graphql, ME_USER)
    with pytest.raises(ValueError, match="PRRT_nope"):
        host.reply(21, "PRRT_nope", "done", REPLY_MARKER)
    assert posts(replay) == []


def test_resolve_calls_the_mutation_and_says_so():
    def graphql(v):
        return (200, fixture("resolve")) if "threadId" in v else recorded_graphql(v)
    host, replay = sandbox(graphql)
    assert host.resolve(21, FIRST_THREAD) is True
    assert [m["variables"]["threadId"] for m in mutations(replay)] == [FIRST_THREAD]


def test_resolve_on_a_resolved_thread_is_false_and_makes_no_call():
    host, replay = sandbox(recorded_graphql)
    assert host.resolve(21, SECOND_THREAD) is False
    assert mutations(replay) == []


def test_the_conversation_cannot_be_resolved_and_an_unknown_thread_is_refused():
    host, replay = sandbox(recorded_graphql)
    for thread in ("conversation", "PRRT_nope"):
        with pytest.raises(ValueError):
            host.resolve(21, thread)
    assert mutations(replay) == []


def test_the_guard_refuses_a_reply_with_a_forbidden_word_and_makes_no_call():
    host, replay = sandbox(recorded_graphql, {**ME_USER, REVIEW_REPLY: (201, fixture("reply_review"))})
    wrapped = guard.Host(host, guard.Guard(lambda: ["quuxbert"]))
    with pytest.raises(guard.Forbidden):
        wrapped.reply(21, FIRST_THREAD, "fixed the Quuxbert case", REPLY_MARKER)
    assert replay.seen == []
    assert wrapped.reply(21, FIRST_THREAD, "fixed", REPLY_MARKER)          # a clean text goes through


# ---- the epic of a task: GraphQL `issue.parent`, recorded in access-denied1984/harness-sandbox (#23 under epic #22, plain #24)

def sandbox_tracker(answer):
    replay = Replay({("POST", GRAPHQL): (200, lambda body: (200, answer(body["variables"])))})
    return github.GitHubTracker(SANDBOX, Transport(lambda: "t0ken", replay), {}, "status/"), replay


def recorded_parent(variables):
    recorded = fixture("issue_parent")
    return {recorded[key]["number"]: recorded[key]["answer"] for key in ("sub_task", "plain")}[variables["number"]]


def test_epic_of_a_sub_task_is_its_parents_number():
    tracker, replay = sandbox_tracker(recorded_parent)
    assert tracker.epic_of(23) == "22"


def test_epic_of_a_plain_task_is_none():
    tracker, _ = sandbox_tracker(recorded_parent)
    assert tracker.epic_of(24) is None


def test_epic_of_asks_the_repository_of_the_tracker():
    seen = []
    tracker, _ = sandbox_tracker(lambda variables: seen.append(variables) or recorded_parent(variables))
    tracker.epic_of(23)
    assert seen == [{"owner": "access-denied1984", "name": "harness-sandbox", "number": 23}]


def test_epic_of_a_failed_read_is_a_tracker_error():
    from vataga.ports.tracker import TrackerError
    tracker, _ = sandbox_tracker(lambda variables: {"data": None, "errors": [{"type": "NOT_FOUND"}]})
    with pytest.raises(TrackerError):
        tracker.epic_of(23)
    tracker, _ = sandbox_tracker(lambda variables: {"data": {"repository": {"issue": None}}})
    with pytest.raises(TrackerError):
        tracker.epic_of(23)


# ---- first_parents and the merge commit of a merged PR: PRs 25 (merge), 26 (squash), 27 (rebase of two commits), recorded in the sandbox

def merge_cases():
    return fixture("merge_commits")["cases"]


def commit_routes(case):
    return {("GET", f"{API}/repos/{SANDBOX}/commits/{sha}"): (200, row) for sha, row in case["commit_rows"].items()}


@pytest.mark.parametrize("kind,count", [("merge", 1), ("squash", 1), ("rebase", 2)])
def test_first_parents_walks_the_first_parents_back_from_a_merge_commit_to_the_old_target(kind, count):
    case = merge_cases()[kind]
    host, replay = sandbox(None, commit_routes(case))
    found = host.first_parents(case["merge_commit_sha"], count)
    assert len(found) == count and found[-1] == case["old"]
    assert len(replay.seen) == count        # one read per step, never more


def test_first_parents_stops_when_a_commit_has_no_parent():
    root = {"sha": "r1", "parents": []}
    host, _ = sandbox(None, {("GET", f"{API}/repos/{SANDBOX}/commits/r1"): (200, root)})
    assert host.first_parents("r1", 3) == []


def test_a_merged_pr_carries_its_merge_commit_and_its_commit_count():
    case = merge_cases()["rebase"]
    host, _ = sandbox(None, {("GET", f"{API}/repos/{SANDBOX}/pulls/27"): (200, {**fixture("pull"), **case["pr_row"]})})
    pr = host.pr(27)
    assert pr.state == "merged" and pr.merge_commit == case["merge_commit_sha"] and pr.commits == 2


def test_task_labels_and_created():
    row = {"number": 5, "title": "t", "state": "open", "html_url": "u", "created_at": "2026-11-01T10:00:00Z",
           "labels": [{"name": "status/ready"}, {"name": "bug"}]}
    task = github.task_of(row, 5, "status/")
    assert task.labels == ("status/ready", "bug") and task.created == "2026-11-01T10:00:00Z"
    bare = github.task_of({"number": 5, "state": "open", "labels": []}, 5, "status/")
    assert bare.labels == () and bare.created == ""


def test_task_of_reads_the_summaries():
    rows = {row["number"]: row for row in fixture("rows_with_summaries") if "pull_request" not in row}
    blocked = {**rows[45], "issue_dependencies_summary": {**rows[45]["issue_dependencies_summary"], "blocked_by": 1}}
    task = github.task_of(blocked, 45, "status/")
    assert (task.open_blockers, task.blockers_total, task.subtasks) == (1, 1, 0)
    assert github.task_of(rows[37], 37, "status/").subtasks == 3


def test_task_of_without_summaries_gives_none():
    row = {k: v for k, v in fixture("rows_with_summaries")[-1].items() if k not in ("issue_dependencies_summary", "sub_issues_summary", "pull_request")}
    task = github.task_of(row, row["number"], "status/")
    assert (task.open_blockers, task.blockers_total, task.subtasks) == (None, None, None)


# ---- epic_members (answer of GET /issues/37/sub_issues, recorded on the sandbox repository)


def test_github_epic_members_one_request():
    members = fixture("sub_issues_of_37")
    tracker, _, replay = make({("GET", url("/issues/37/sub_issues?per_page=100")): (200, members)})
    tasks = tracker.epic_members("37")
    assert [(t.number, t.state) for t in tasks] == [(38, "closed"), (39, "closed"), (40, "closed")]
    assert [(t.open_blockers, t.blockers_total, t.subtasks) for t in tasks] == [(0, 0, 0)] * 3
    assert replay.seen == [("GET", url("/issues/37/sub_issues?per_page=100"))]


def test_github_epic_members_of_no_epic():
    tracker, _, _ = make({("GET", url("/issues/7/sub_issues?per_page=100")): (200, [])})
    assert tracker.epic_members("7") == []


def test_github_epic_members_failed_read_is_an_error():
    tracker, _, _ = make({("GET", url("/issues/7/sub_issues?per_page=100")): (500, {})})
    with pytest.raises(github.GitHubError):
        tracker.epic_members("7")


# ---- the order of tasks: add_blocker and blocking (the answers are built from the shape of the recorded `blocked_by` rows)

def stateful_blocked_by(held):
    """The `blocked_by` list of #162 that a POST adds the issue of its body to; `posts` keeps what was posted."""
    posts = []
    row = RECORDED["calls"][3]["body"][0]

    def post(body):
        posts.append(body)
        held.append(dict(row, id=body["issue_id"], number=body["issue_id"] - 1000))
        return 201, row
    return posts, {("GET", url("/issues/162/dependencies/blocked_by")): (200, lambda body: (200, held)),
                   ("POST", url("/issues/162/dependencies/blocked_by")): (201, post),
                   ("GET", url("/issues/161")): (200, {"id": 1161, "number": 161, "state": "open"})}


def test_github_add_blocker_posts_and_reads_back():
    held = []
    posts, extra = stateful_blocked_by(held)
    tracker, _, replay = make(extra)
    assert tracker.add_blocker(162, 161) is True
    assert posts == [{"issue_id": 1161}] and [row["number"] for row in held] == [161]
    assert [w[:2] for w in replay.writes] == [("POST", url("/issues/162/dependencies/blocked_by"))]


def test_github_add_blocker_existing_is_false():
    tracker, _, replay = make()
    assert tracker.add_blocker(162, 158) is False       # #158 is on the recorded list (closed: the edge still exists)
    assert replay.writes == []


def test_github_add_blocker_that_is_not_there_afterwards_is_an_error():
    _, extra = stateful_blocked_by([])
    extra[("POST", url("/issues/162/dependencies/blocked_by"))] = (201, {})      # accepted, nothing kept
    tracker, _, _ = make(extra)
    with pytest.raises(github.GitHubError, match="not there"):
        tracker.add_blocker(162, 161)


def test_github_blocking():
    rows = [{"number": 170, "state": "open", "repository_url": f"{API}/repos/{REPO}"}, {"number": 171, "state": "closed"}]
    tracker, _, _ = make({("GET", url("/issues/162/dependencies/blocking?per_page=100")): (200, rows)})
    assert tracker.blocking(162) == [170]


def test_epic_of_task_keeps_the_labels():
    task = github.task_of(issue(9, ["qa", "status/ready"]), 9, "status/")
    assert github.epic_of_task(task).labels == ("qa", "status/ready")


# ---- find_marked: recorded in access-denied1984/harness-sandbox (fixtures/github/issues_by_creator.json)

LISTED = json.loads((FIXTURES / "issues_by_creator.json").read_text())
LIST_URL = f"{API}/repos/{SANDBOX}/issues?creator={LISTED['calls'][0]['url'].split('creator=')[1]}"
FIRST, SECOND = (c["url"] for c in LISTED["calls"])


def marked_tracker(routes):
    """A tracker whose fetch answers `routes` (url -> (status, body, link header or None)); `/user` is the recorded one."""
    seen = []

    def fetch(method, url, headers, body):
        seen.append(url)
        status, payload, link = routes.get(url, (404, {"message": f"not recorded: {url}"}, None)) if url != f"{API}/user" else (200, fixture("user"), None)
        return status, ({"link": link} if link else {}), json.dumps(payload).encode()

    return github.GitHubTracker(SANDBOX, Transport(lambda: "t0ken", fetch), {}, "status/"), seen


def listed_routes():
    first, second = LISTED["calls"]
    return {first["url"]: (200, first["body"], first["headers"]["link"]), second["url"]: (200, second["body"], None)}


def test_find_marked_matches_body():
    tracker, seen = marked_tracker(listed_routes())
    assert tracker.find_marked(LISTED["marker"]) == [LISTED["marker_issue"]]
    assert FIRST in seen and "creator=access-denied1984&state=all&per_page=100" in FIRST


def test_find_marked_skips_pull_requests():
    pull = next(row for row in LISTED["calls"][1]["body"] if "pull_request" in row)
    routes = listed_routes()
    routes[SECOND] = (200, [{**pull, "body": f"holds {LISTED['marker']}"}], None)
    tracker, _ = marked_tracker(routes)
    assert tracker.find_marked(LISTED["marker"]) == [LISTED["marker_issue"]]


def test_all_pages_read():
    routes = listed_routes()
    other = next(row for row in LISTED["calls"][1]["body"] if "pull_request" not in row)
    routes[SECOND] = (200, [{**other, "body": f"also {LISTED['marker']}"}], None)
    tracker, seen = marked_tracker(routes)
    assert tracker.find_marked(LISTED["marker"]) == [LISTED["marker_issue"], other["number"]] and SECOND in seen


def test_failed_page_raises():
    from vataga.ports.tracker import TrackerError
    routes = listed_routes()
    routes[SECOND] = (502, {"message": "Bad Gateway"}, None)
    tracker, _ = marked_tracker(routes)
    with pytest.raises(TrackerError):
        tracker.find_marked(LISTED["marker"])


# ---- create_task and attach: recorded in access-denied1984/harness-sandbox (fixtures/github/create_attach.json)

ATTACH = json.loads((FIXTURES / "create_attach.json").read_text())
PARENT, CHILD, TWIN = (ATTACH["numbers"][key] for key in ("parent", "child", "twin"))


def recorded(method, tail, nth=0):
    """The `nth` recorded answer of `method` on `tail`, as `(status, body)`."""
    found = [c for c in ATTACH["calls"] if c["method"] == method and c["url"] == f"{API}/repos/{SANDBOX}{tail}"]
    return found[nth]["status"], found[nth]["body"]


def attaching(listed=0, post=(PARENT, 0)):
    """A tracker over the recording: the parent's sub-issues are its `listed`-th read, `POST sub_issues` its `post`."""
    parent, nth = post
    replay = Replay({("GET", f"{API}/repos/{SANDBOX}/issues/{CHILD}"): recorded("GET", f"/issues/{CHILD}"),
                     ("GET", f"{API}/repos/{SANDBOX}/issues/{parent}/sub_issues?per_page=100"): recorded("GET", f"/issues/{PARENT}/sub_issues?per_page=100", listed),
                     ("POST", f"{API}/repos/{SANDBOX}/issues/{parent}/sub_issues"): recorded("POST", f"/issues/{parent}/sub_issues", nth)})
    return github.GitHubTracker(SANDBOX, Transport(lambda: "t0ken", replay), {}, "status/"), replay


def test_create_task_same_title_makes_new():
    """The parent already has an attached sub-task of this title: `create_task` still posts, and its number is the new one."""
    status, twin = recorded("POST", "/issues", 2)
    replay = Replay({("POST", f"{API}/repos/{SANDBOX}/issues"): (status, twin),
                     ("GET", f"{API}/repos/{SANDBOX}/issues/{PARENT}/sub_issues?per_page=100"): recorded("GET", f"/issues/{PARENT}/sub_issues?per_page=100", 1)})
    tracker = github.GitHubTracker(SANDBOX, Transport(lambda: "t0ken", replay), {}, "status/")
    assert tracker.create_task(twin["title"], twin["body"]) == TWIN != CHILD
    assert replay.writes == [("POST", f"{API}/repos/{SANDBOX}/issues", {"title": twin["title"], "body": twin["body"]})]


def test_create_task_sends_the_labels():
    status, twin = recorded("POST", "/issues", 2)
    replay = Replay({("POST", f"{API}/repos/{SANDBOX}/issues"): (status, twin)})
    tracker = github.GitHubTracker(SANDBOX, Transport(lambda: "t0ken", replay), {}, "status/")
    tracker.create_task("a", "b", ("bug",))
    assert replay.writes == [("POST", f"{API}/repos/{SANDBOX}/issues", {"title": "a", "body": "b", "labels": ["bug"]})]


def test_create_task_failure_raises():
    tracker = github.GitHubTracker(SANDBOX, Transport(lambda: "t0ken", Replay()), {}, "status/")
    with pytest.raises(TrackerError):
        tracker.create_task("a", "b")


def test_attach_existing():
    tracker, replay = attaching()
    assert tracker.attach(PARENT, CHILD) is True
    child_id = recorded("GET", f"/issues/{CHILD}")[1]["id"]
    assert replay.writes == [("POST", f"{API}/repos/{SANDBOX}/issues/{PARENT}/sub_issues", {"sub_issue_id": child_id})]


def test_attach_twice_false():
    tracker, replay = attaching(listed=1)
    assert tracker.attach(PARENT, CHILD) is False
    assert replay.writes == []


def test_attach_failure_raises():
    """GitHub's recorded refusal: the child has another parent."""
    tracker, _ = attaching(post=(TWIN, 0))
    with pytest.raises(TrackerError, match="only have one parent"):
        tracker.attach(TWIN, CHILD)


# ---- the calls of the source `tracker label`: recorded in access-denied1984/harness-sandbox (fixtures/github/labelled.json)

LABELLED = json.loads((FIXTURES / "labelled.json").read_text())
FOUND = LABELLED["issues"]["labelled"]


def labelled_call(name):
    """The answer the real GitHub gave to the call `name` of the recording."""
    return next(call for call in LABELLED["calls"] if call["name"] == name)


def labelled_tracker(*names, extra=None):
    routes = {(call["method"], call["url"]): (call["status"], call["body"]) for call in map(labelled_call, names)}
    replay = Replay({**routes, **(extra or {})})
    return github.GitHubTracker(SANDBOX, Transport(lambda: "t0ken", replay), {}, "status/"), replay


def test_open_labelled_lists_the_open_issues_with_the_label():
    tracker, replay = labelled_tracker("open_labelled")
    found = tracker.open_labelled(LABELLED["label"])
    assert [(task.number, task.state) for task in found] == [(FOUND, "open")] and LABELLED["label"] in found[0].labels
    assert replay.seen == [("GET", labelled_call("open_labelled")["url"])] and "state=open" in replay.seen[0][1] and f"labels={LABELLED['label']}" in replay.seen[0][1]


def test_open_labelled_leaves_out_a_pull_request():
    call = labelled_call("open_labelled")
    pull = {**call["body"][0], "number": 999, "pull_request": {"url": "x"}}
    tracker, _ = labelled_tracker(extra={("GET", call["url"]): (200, [pull, *call["body"]])})
    assert [task.number for task in tracker.open_labelled(LABELLED["label"])] == [FOUND]


def test_comment_posts_the_text_and_returns_the_id_it_reads_back():
    tracker, replay = labelled_tracker("comment")
    call = labelled_call("comment")
    assert tracker.comment(FOUND, call["text"]) == call["body"]["id"]
    assert replay.writes == [("POST", call["url"], {"body": call["text"]})]


def test_a_comment_the_answer_does_not_hold_is_an_error():
    call = labelled_call("comment")
    tracker, _ = labelled_tracker(extra={("POST", call["url"]): (201, {**call["body"], "body": "other"})})
    with pytest.raises(TrackerError, match="not there"):
        tracker.comment(FOUND, call["text"])


def test_close_with_a_reason_is_read_back():
    tracker, replay = labelled_tracker("read", "close")
    assert tracker.close(FOUND, labelled_call("close")["reason"]) is True
    assert replay.writes == [("PATCH", labelled_call("close")["url"], {"state": "closed", "state_reason": labelled_call("close")["reason"]})]


def test_a_close_the_answer_does_not_show_is_an_error():
    call = labelled_call("close")
    tracker, _ = labelled_tracker("read", extra={("PATCH", call["url"]): (200, {**call["body"], "state": "open"})})
    with pytest.raises(TrackerError, match="not closed"):
        tracker.close(FOUND, call["reason"])


def test_the_closed_issue_is_read_back_as_closed_and_no_longer_listed():
    tracker, replay = labelled_tracker("read after close")
    assert tracker.task(FOUND).state == "closed"
    assert tracker.close(FOUND, "completed") is False and replay.writes == []
