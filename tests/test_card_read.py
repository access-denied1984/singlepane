"""The port read of one card, per adapter: `found(record) | not_found | unknown(reason)`. `not_found` only after a
successful access check of the container (the repository); every other failure is `unknown`.

GitHub runs over the in-memory server of `fakes/github_server.py`. Forgejo runs over a transport whose `call` answers
as the real one fails: a `TrackerError` carrying the HTTP status (forgejo_transport.exchange raises
`self.failure(..., response.status)` for every non-2xx answer)."""
import hashlib
import tomllib

import pytest

from fakes.github_server import Server, issue, pull
from singlepane.adapters.forgejo.client import Forgejo, WorkflowForgejo
from singlepane.adapters.github import issues_client
from singlepane.ports.tracker import Found, NotFound, TrackerError, Unknown, card_record
from conftest import CONFIG_REPO
from singlepane.settings import config

FIELDS = {"number", "state", "state_reason", "status", "title_sha", "body_sha", "labels", "depends_on", "order",
          "updated"}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def test_the_record_has_exactly_the_snapshot_fields_and_hashes_title_and_body():
    record = card_record(7, "open", "T", "B", labels=["b", "a"], depends_on=[3, 2], updated="u")
    assert set(record) == FIELDS
    assert (record["title_sha"], record["body_sha"]) == (sha("T"), sha("B"))
    assert (record["labels"], record["depends_on"], record["order"]) == (["a", "b"], [2, 3], 7)


def test_mixed_local_and_external_blockers_sort_without_error():
    record = card_record(7, "open", "T", "B", depends_on=[3, "o/other#1", 2, "a/b#9"])
    assert record["depends_on"] == [2, 3, "a/b#9", "o/other#1"]


def test_an_order_the_tracker_has_replaces_the_number():
    assert card_record(7, "open", "T", "B", order=2.5)["order"] == 2.5


# ---- GitHub

def github(server, **settings):
    base = dict(name="p", repo="/nowhere", key="SP", tracker="github", delivery="preview")
    return issues_client.GitHubIssues(config.Project(**{**base, **settings}), "o/r", lambda: "test-token", server)


def test_github_found_gives_the_normalized_record():
    server = Server().add(issue(1, "Blocker"), issue(2, "Card", labels=("status/ready", "area/x"), body="text",
                                                      updated_at="2026-12-01T10:00:00Z"))
    server.blocked_by[2] = [1]
    got = github(server).read_card(2)
    assert isinstance(got, Found)
    assert got.record == {"number": 2, "state": "open", "state_reason": None, "status": "ready",
                          "title_sha": sha("Card"), "body_sha": sha("text"), "labels": ["area/x", "status/ready"],
                          "depends_on": [1], "order": 2, "updated": "2026-12-01T10:00:00Z"}


def test_github_closed_card_keeps_its_state_reason():
    server = Server().add(issue(2, state="closed", reason="not_planned"))
    got = github(server).read_card(2)
    assert (got.record["state"], got.record["state_reason"], got.record["status"]) == ("closed", "not_planned", None)


def test_github_missing_card_with_the_repository_readable_is_not_found():
    assert isinstance(github(Server().add(issue(1))).read_card(9), NotFound)


def test_github_pull_request_number_is_not_a_card():
    assert isinstance(github(Server().add(pull(3))).read_card(3), NotFound)


def test_github_404_with_the_repository_not_readable_is_unknown_not_absent():
    server = Server().add(issue(1))
    server.repo_readable = False
    got = github(server).read_card(9)
    assert isinstance(got, Unknown) and got.reason


def test_github_access_is_checked_afresh_for_each_absence():
    server = Server().add(issue(1))
    client = github(server)
    assert client.reachable()["ok"]                 # the repository read is cached by the client
    server.repo_readable = False                    # and is gone now
    assert isinstance(client.read_card(9), Unknown)


@pytest.mark.parametrize("answer", [(502, "Bad Gateway", {}), (403, "Forbidden", {}),
                                    (403, "API rate limit exceeded", {"Retry-After": "30"})])
def test_github_every_other_failure_is_unknown(answer):
    server = Server().add(issue(1))
    server.fail["/repos/o/r/issues/1"] = answer
    got = github(server).read_card(1)
    assert isinstance(got, Unknown) and got.reason


def test_github_failed_dependency_read_is_unknown_not_an_empty_list():
    server = Server().add(issue(1))
    server.fail["/repos/o/r/issues/1/dependencies/blocked_by"] = (502, "Bad Gateway", {})
    assert isinstance(github(server).read_card(1), Unknown)


# ---- Forgejo

class Scripted:
    """`call(method, path)` answered from `routes`: a value, or an exception to raise."""

    def call(self, method, path, body=None):
        answer = self.routes[(method, path)]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def pages(self, path, query=None):
        return self.call("GET", path)


API = "https://forge.test/api/v1/repos/o/r"


class Answers(Scripted, Forgejo):
    def __init__(self, routes):
        Forgejo.__init__(self, API, "token")
        self.routes = routes


class Flow(Scripted, WorkflowForgejo):
    def __init__(self, routes):
        statuses = tomllib.loads((CONFIG_REPO / "projects" / "acme.toml").read_text())["statuses"]
        WorkflowForgejo.__init__(self, API, "token", None, statuses, "/r")
        self.routes = routes


def forgejo_issue(number=4, **more):
    return {"number": number, "title": "Card", "body": "text", "state": "open", "updated_at": "2026-12-01T10:00:00Z",
            "labels": [{"id": 1, "name": "status/ready"}, {"id": 2, "name": "module/x"}], **more}


def not_found(path="/issues/9"):
    return TrackerError(f"GET {path}: HTTP 404: not found", 404)


def test_forgejo_found_gives_the_normalized_record():
    client = Answers({("GET", "/issues/4"): forgejo_issue(),
                      ("GET", "/issues/4/dependencies"): [{"number": 2}, {"number": 1}]})
    got = client.read_card(4)
    assert got == Found({"number": 4, "state": "open", "state_reason": None, "status": None,
                         "title_sha": sha("Card"), "body_sha": sha("text"), "labels": ["module/x", "status/ready"],
                         "depends_on": [1, 2], "order": 4, "updated": "2026-12-01T10:00:00Z"})


def test_forgejo_closed_card():
    client = Answers({("GET", "/issues/4"): forgejo_issue(state="closed"), ("GET", "/issues/4/dependencies"): []})
    assert client.read_card(4).record["state"] == "closed"


def test_forgejo_404_with_access_ok_is_not_found():
    client = Answers({("GET", "/issues/9"): not_found(), ("GET", ""): {"full_name": "o/r"}})
    assert isinstance(client.read_card(9), NotFound)


def test_forgejo_pull_request_number_is_not_a_card():
    client = Answers({("GET", "/issues/9"): forgejo_issue(9, pull_request={"merged": False}),
                      ("GET", ""): {"full_name": "o/r"}})
    assert isinstance(client.read_card(9), NotFound)


def test_forgejo_404_with_access_failing_is_unknown():
    client = Answers({("GET", "/issues/9"): not_found(), ("GET", ""): TrackerError("GET : HTTP 404", 404)})
    got = client.read_card(9)
    assert isinstance(got, Unknown) and got.reason


@pytest.mark.parametrize("error", [TrackerError("GET /issues/4: HTTP 502", 502), TrackerError("server unreachable"),
                                   TrackerError("GET /issues/4: HTTP 403", 403)])
def test_forgejo_every_other_failure_is_unknown(error):
    got = Answers({("GET", "/issues/4"): error}).read_card(4)
    assert isinstance(got, Unknown) and got.reason


def test_forgejo_failed_dependency_read_is_unknown():
    client = Answers({("GET", "/issues/4"): forgejo_issue(),
                      ("GET", "/issues/4/dependencies"): TrackerError("HTTP 502", 502)})
    assert isinstance(client.read_card(4), Unknown)


def test_workflow_forgejo_status_is_the_card_process_status():
    scope = Flow({}).statuses.form.status_scope
    labels = [{"id": 1, "name": f"{scope}ready"}, {"id": 2, "name": "other"}]
    client = Flow({("GET", "/issues/4"): forgejo_issue(labels=labels), ("GET", "/issues/4/dependencies"): []})
    assert client.read_card(4).record["status"] == "ready"


def test_forgejo_404_of_the_dependencies_with_access_ok_is_unknown_not_absent():
    answers = Answers({("GET", "/issues/4"): forgejo_issue(), ("GET", "/issues/4/dependencies"): not_found("/issues/4/dependencies"),
                       ("GET", ""): {"id": 1}})
    got = answers.read_card(4)
    assert isinstance(got, Unknown) and got.reason


def test_github_blockers_of_two_repositories_read_as_a_found_card():
    server = Server().add(issue(1), issue(2, "Card"))
    server.blocked_by[2] = [1, issue(5, repo="o/other")]
    got = github(server).read_card(2)
    assert isinstance(got, Found) and got.record["depends_on"] == [1, "o/other#5"]


# ---- the order of a card the tracker gives no rank: the project's `queue.order_fallback`

def test_a_card_with_no_rank_is_ordered_by_its_creation_when_the_project_says_so():
    assert card_record(7, "open", "T", "B", created="2026-12-01T10:00:00Z", order_fallback="created")["order"] == \
        "2026-12-01T10:00:00Z"
    assert card_record(7, "open", "T", "B", created="2026-12-01T10:00:00Z")["order"] == 7
    assert card_record(7, "open", "T", "B", order=2.5, created="2026-12-01T10:00:00Z", order_fallback="created")["order"] == 2.5
    assert card_record(7, "open", "T", "B", order_fallback="created")["order"] == 7      # no creation time read: the number


def project_ordered_by_creation(**base):
    from singlepane.settings import workflow
    document = workflow.build(project={"limits": {"queue": {"order_fallback": "created"}}}, project_name="p")
    return config.Project(**{**dict(name="p", repo="/nowhere", key="SP", tracker="github", delivery="preview"), **base},
                          workflow=document)


def test_github_orders_by_creation_when_the_project_says_so():
    server = Server().add(issue(2, "Card", created_at="2026-11-30T09:00:00Z"))
    client = issues_client.GitHubIssues(project_ordered_by_creation(), "o/r", lambda: "test-token", server)
    assert client.read_card(2).record["order"] == "2026-11-30T09:00:00Z"


def test_forgejo_orders_by_creation_when_the_project_says_so():
    class Created(Answers):
        def __init__(self, routes):
            Forgejo.__init__(self, API, "token", order_fallback="created")
            self.routes = routes
    client = Created({("GET", "/issues/4"): forgejo_issue(created_at="2026-11-30T09:00:00Z"),
                      ("GET", "/issues/4/dependencies"): []})
    assert client.read_card(4).record["order"] == "2026-11-30T09:00:00Z"
    assert Answers({("GET", "/issues/4"): forgejo_issue(created_at="2026-11-30T09:00:00Z"),
                    ("GET", "/issues/4/dependencies"): []}).read_card(4).record["order"] == 4
