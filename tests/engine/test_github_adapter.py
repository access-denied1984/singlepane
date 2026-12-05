"""The engine's GitHub adapter: facts of a task and its PR, read afresh; `open_pr` and `merge` check first.

Reads replay `fixtures/github/recorded.json`: answers of real `api.github.com` calls (the commands are listed in the
file's `recorded_by`) for access-denied1984/singlepane: open task #162, closed task #158, PR #170 and its head. The
check runs of that PR are empty (the repository has no CI), so the other outcomes are built here and marked so.
"""
import json
from pathlib import Path

import pytest

from singlepane import cli
from singlepane.adapters.github.issues_transport import Transport
from singlepane.engine import ports, settings
from singlepane.engine.adapters import github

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
    assert facts.task_closed is True
    assert facts.pr == 170 and facts.head == HEAD and facts.base == "master"
    assert facts.checks == "none"           # the recorded head has no check runs and no statuses


def test_facts_of_an_open_task_without_a_branch():
    tracker, host, _ = make()
    facts = ports.read_facts(tracker, host, 162, None)
    assert facts.task.state == "open" and facts.task_closed is False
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


def test_close_is_a_no_op_on_a_closed_task():
    tracker, _, replay = make({("GET", url("/issues/162")): (200, issue(162, [], "closed"))}, STATUSES)
    assert tracker.close(162, "completed") is False and not replay.writes


def test_the_closing_reference_is_githubs_keyword():
    tracker, _, _ = make(statuses=STATUSES)
    assert tracker.closing_reference(162) == "Closes #162"


def test_queue_candidates_are_the_open_tasks_in_the_queue_status():
    tracker, _, _ = make({("GET", url("/issues?state=open&labels=status%2Fready&per_page=100")):
                          (200, [issue(7, ["status/ready"]), {**issue(8, ["status/ready"]), "pull_request": {}}])},
                         STATUSES)
    assert [task.number for task in tracker.queue_candidates()] == [7]


# ---- settings: statuses as data

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(
        f'[repositories.singlepane]\ntracker = "github:{REPO}"\nbase = "master"\n'
        '[repositories.singlepane.statuses]\nqueue = "ready"\ntaken = "working"\ndone = "done"\n')
    return tmp_path / "machine.toml"


def test_statuses_are_read_from_the_repository_settings(home):
    loaded = settings.load("singlepane", home)
    assert github.statuses_of(loaded, "singlepane") == STATUSES


def test_a_status_must_be_a_non_empty_string(home):
    (home.parent / "engine.toml").write_text('[repositories.singlepane.statuses]\nqueue = 3\n')
    with pytest.raises(settings.SettingsError, match="repositories.singlepane.statuses.queue"):
        settings.load("singlepane", home)


def test_the_repository_is_resolved_from_the_tracker_setting(home):
    assert github.slug_of(settings.load("singlepane", home), "singlepane") == REPO


# ---- the command

def test_engine_facts_prints_the_facts_of_a_task(home, monkeypatch, capsys):
    replay = Replay()
    monkeypatch.setattr(github, "fetch_of", lambda: replay)
    monkeypatch.setattr(github, "token_of", lambda path: "t0ken")
    code = cli.run(["--config", str(home), "engine", "facts", "singlepane#158", "--branch", BRANCH])
    out = capsys.readouterr()
    assert code == 0, out.err
    lines = dict(line.split(": ", 1) for line in out.out.splitlines())
    assert lines["pr"] == "170" and lines["head"] == HEAD and lines["checks"] == "none"
    assert lines["task_closed"] == "True" and lines["base"] == "master"
    assert not replay.writes


def test_engine_facts_with_a_bad_reference_is_a_usage_error(home, capsys):
    assert cli.run(["--config", str(home), "engine", "facts", "singlepane"]) == 2
    assert "<repository>#<reference>" in capsys.readouterr().err


# ---- the merge method and the status prefix are settings of the repository

def test_merge_sends_the_configured_merge_method():
    replay = Replay({("GET", url("/pulls/5")): (200, pr_row(5, "d" * 40)),
                     ("PUT", url("/pulls/5/merge")): (200, {"merged": True})})
    github.GitHubCodeHost(REPO, Transport(lambda: "t", replay), "squash").merge(5, "d" * 40)
    assert replay.writes == [("PUT", url("/pulls/5/merge"), {"sha": "d" * 40, "merge_method": "squash"})]


def test_connect_passes_the_settings_merge_method_and_status_prefix(home, tmp_path):
    (home.parent / "engine.toml").write_text(
        f'[repositories.singlepane]\ntracker = "github:{REPO}"\nmerge_method = "rebase"\nstatus_prefix = "st: "\n')
    tracker, host = github.connect(settings.load("singlepane", home), "singlepane")
    assert host.merge_method == "rebase" and tracker.prefix == "st: "


def test_connect_defaults_are_merge_and_status_slash(home):
    tracker, host = github.connect(settings.load("singlepane", home), "singlepane")
    assert host.merge_method == "merge" and tracker.prefix == "status/"


def test_a_merge_method_outside_the_three_is_refused(home):
    (home.parent / "engine.toml").write_text('[repositories.singlepane]\nmerge_method = "fast-forward"\n')
    with pytest.raises(settings.SettingsError, match="repositories.singlepane.merge_method"):
        settings.load("singlepane", home)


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
    from singlepane.ports.tracker import TrackerError

    def no_login(path):
        raise TrackerError("GitHub: no login for `gh`; run `gh auth login`")
    monkeypatch.setattr(github, "token_of", no_login)
    monkeypatch.setattr(github, "fetch_of", lambda: Replay())
    assert cli.run(["--config", str(home), "engine", "facts", "singlepane#158"]) == 1
    assert "no login for `gh`" in capsys.readouterr().err


def test_engine_facts_with_a_missing_token_file_is_a_message_and_exit_1(home, capsys):
    (home.parent / "engine.toml").write_text(
        f'[repositories.singlepane]\ntracker = "github:{REPO}"\ntoken_file = "{home.parent}/nope"\n')
    assert cli.run(["--config", str(home), "engine", "facts", "singlepane#158"]) == 1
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
    assert tracker.epic_tasks(9) == [1, 2]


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
    loaded = settings.load("singlepane", home)
    lifetime = loaded.value("daemon.token_lifetime")
    http = github.transport_of(loaded, "singlepane")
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
