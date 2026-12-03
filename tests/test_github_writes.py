"""The write side of the GitHub Issues tracker client: issue create/edit/close, comments, labels and status, with
verified read-back, typed failures and the capability record (docs/github-issues.md), over `fakes/github_server.py`."""
import json

import pytest

from fakes.github_server import Server, issue, pull
from singlepane.adapters.github import issues_client
from singlepane.adapters.github.issues_transport import GitHubError
from singlepane.core import doctor
from singlepane.ports import errors, tracker
from singlepane.settings import config

ISSUES = "/repos/o/r/issues"


def project(**settings):
    base = dict(name="p", repo="/nowhere", key="SP", tracker="github", delivery="preview")
    return config.Project(**{**base, **settings})


def make(server, **settings):
    return issues_client.GitHubIssues(project(**settings), "o/r", lambda: "test-token", server)


def posts(server, suffix=""):
    return [s for s in server.sent if s[0] == "POST" and s[1] == ISSUES + suffix]


def failure(call):
    with pytest.raises(GitHubError) as caught:
        call()
    return caught.value


# ---- create

def ready_server(**kwargs):
    """A repository with the ready status label: a card made by `create` is ready unless told otherwise."""
    server = Server(**kwargs)
    server.extra_labels.add("status/ready")
    return server


def test_create_group_is_a_bare_issue_read_back():
    server = Server()
    number = int(make(server).create_group("A title", "A body"))
    assert posts(server)[0][2] == {"title": "A title", "body": "A body"}      # no assignees, no labels
    record = server.issues[number]
    assert (record["title"], record["body"], record["assignees"], record["state"]) == ("A title", "A body", [], "open")
    assert ("GET", f"https://api.github.com{ISSUES}/{number}") in server.log      # the exact issue read back


def test_create_group_returns_the_number_selector():
    server = Server()
    assert make(server).create_group("Group", "b") == str(max(server.issues))


def test_create_into_an_epic_waits_for_the_graph_card():
    server = Server()
    error = failure(lambda: make(server).create("t", "b", epic="10"))
    assert (error.reason, error.write) == ("unsupported", "none") and server.sent == []


def test_create_with_a_lost_response_reads_the_issue_back_and_never_posts_twice():
    server = ready_server().add(issue(5))
    server.lose.add(("POST", ISSUES))
    number = make(server).create("A title", "A body")
    assert number == max(server.issues) and number > 5 and len(posts(server)) == 1


def test_create_with_a_lost_response_and_no_issue_is_unknown_not_replayed():
    server = ready_server().add(issue(5))
    def drop(method, path, payload):
        server.sent.append((method, path, payload))
        raise OSError("connection dropped")
    server.write = drop
    error = failure(lambda: make(server).create("A title", "A body"))
    assert (error.reason, error.write) == ("transient", "unknown") and len(posts(server)) == 1


def test_create_with_a_lost_response_does_not_take_an_older_identical_issue():
    server = ready_server(me="Me").add(issue(5, "A title", body="A body", user={"login": "Me"}))
    server.write = lambda method, path, payload: (server.sent.append((method, path, payload)),
                                                  (_ for _ in ()).throw(OSError("dropped")))[1]
    assert failure(lambda: make(server).create("A title", "A body")).write == "unknown"


def test_create_with_two_matching_issues_is_unknown():
    server = ready_server().add(issue(5))
    server.lose.add(("POST", ISSUES))
    original = server.write

    def twice(method, path, payload):
        original(method, path, payload)
        return original(method, path, payload)
    server.write = twice
    assert failure(lambda: make(server).create("A title", "A body")).write == "unknown"


def test_create_whose_body_differs_on_read_back_hands_back_nothing():
    server = ready_server()
    original = server.write

    def alter(method, path, payload):
        answer = original(method, path, payload)
        server.issues[server.next_number]["body"] = "changed"
        return answer
    server.write = alter
    error = failure(lambda: make(server).create("A title", "A body"))
    assert error.write == "partial"


def test_create_that_comes_back_assigned_is_partial():
    server = ready_server()
    original = server.write

    def assign(method, path, payload):
        answer = original(method, path, payload)
        server.issues[server.next_number]["assignees"] = [{"login": "someone"}]
        return answer
    server.write = assign
    assert failure(lambda: make(server).create("t", "b")).write == "partial"


# ---- edit, rename, close

def test_edit_and_rename_write_one_field_and_read_it_back():
    server = Server().add(issue(1))
    client = make(server)
    client.edit(1, "new body")
    client.rename(1, "new title")
    assert [s[2] for s in server.sent] == [{"body": "new body"}, {"title": "new title"}]
    assert (server.issues[1]["body"], server.issues[1]["title"]) == ("new body", "new title")


def test_a_lost_edit_is_read_back_as_applied():
    server = Server().add(issue(1))
    server.lose.add(("PATCH", f"{ISSUES}/1"))
    make(server).edit(1, "new body")
    assert server.issues[1]["body"] == "new body" and len(server.sent) == 1


def test_a_lost_edit_that_does_not_read_back_as_applied_stays_unknown():
    server = Server().add(issue(1, body="old"))
    server.write = lambda method, path, payload: (_ for _ in ()).throw(OSError("dropped"))
    error = failure(lambda: make(server).edit(1, "new body"))
    assert (error.reason, error.write) == ("transient", "unknown")


@pytest.mark.parametrize("call", [lambda c: c.edit(5, "b"), lambda c: c.rename(5, "t"), lambda c: c.close(5),
                                  lambda c: c.comment(5, "x"), lambda c: c.label(5, "bug"),
                                  lambda c: c.set_status(5, "working")])
def test_a_pull_request_number_is_refused_before_any_write(call):
    server = Server().add(issue(1), pull(5))
    error = failure(lambda: call(make(server)))
    assert error.write == "none" and server.sent == [] and server.mutated == []


def test_a_status_label_outside_the_status_prefix_is_read_back_as_its_status():
    server = Server().add(issue(1, labels=("bug",)), issue(2, labels=("state:working",)))
    client = make(server, issue_statuses={"working": "state:working"})
    client.set_status(1, "working")
    assert client.status_of(client.read(1)) == "working"


def test_close_is_completed_and_the_kind_is_read_back():
    server = Server().add(issue(1))
    make(server).close(1)
    assert server.sent[0][2] == {"state": "closed", "state_reason": "completed"}
    assert (server.issues[1]["state"], server.issues[1]["state_reason"]) == ("closed", "completed")


def test_close_not_planned():
    server = Server().add(issue(1))
    make(server).close(1, reason="not_planned")
    assert server.issues[1]["state_reason"] == "not_planned"


def test_close_with_another_kind_on_read_back_is_partial():
    server = Server().add(issue(1))
    original = server.write

    def other(method, path, payload):
        answer = original(method, path, payload)
        server.issues[1]["state_reason"] = "duplicate"
        return answer
    server.write = other
    assert failure(lambda: make(server).close(1)).write == "partial"


# ---- comment

def test_comment_returns_the_verified_record():
    server = Server().add(issue(1))
    got = make(server).comment(1, "hello")
    row = server.comments[1][0]
    assert got == {"id": str(row["id"]), "body": "hello", "url": row["html_url"]}


def test_comment_with_a_lost_response_finds_the_new_one_not_an_older_twin():
    server = Server().add(issue(1))
    server.comments[1] = [{"id": 1, "body": "hello", "user": {"login": "Me"}, "html_url": "u"}]
    server.lose.add(("POST", f"{ISSUES}/1/comments"))
    got = make(server).comment(1, "hello")
    assert got["id"] != "1" and len(server.comments[1]) == 2
    assert len([s for s in server.sent if s[1].endswith("/comments")]) == 1


def test_comment_lost_and_not_found_is_unknown_and_not_replayed():
    server = Server().add(issue(1))
    server.write = lambda method, path, payload: (server.sent.append((method, path, payload)),
                                                  (_ for _ in ()).throw(OSError("dropped")))[1]
    error = failure(lambda: make(server).comment(1, "hello"))
    assert error.write == "unknown" and len(server.sent) == 1


# ---- labels and status

def test_label_adds_an_existing_label_and_keeps_the_others():
    server = Server().add(issue(1, labels=("a",)), issue(2, labels=("area/ui",)))
    make(server).label("1", "area/ui")
    assert sorted(l["name"] for l in server.issues[1]["labels"]) == ["a", "area/ui"]


def test_label_that_does_not_exist_is_never_created():
    server = Server().add(issue(1))
    error = failure(lambda: make(server).label("1", "nope"))
    assert (error.reason, error.write) == ("invalid", "none") and server.sent == []


def test_label_refuses_a_status_label():
    server = Server().add(issue(1), issue(2, labels=("status/ready",)))
    error = failure(lambda: make(server).label("1", "status/ready"))
    assert (error.reason, error.write) == ("invalid", "none") and server.sent == []


def test_status_label_swap_keeps_unrelated_labels_and_leaves_one_status():
    server = Server().add(issue(1, labels=("status/ready", "area/ui", "bug")), issue(2, labels=("status/working",)))
    make(server).set_status(1, "working")
    names = sorted(l["name"] for l in server.issues[1]["labels"])
    assert names == ["area/ui", "bug", "status/working"]
    assert [s[0] for s in server.sent] == ["PUT"] and server.mutated == []      # one write, no native call


def test_status_swap_removes_a_status_label_the_mapping_does_not_name():
    server = Server().add(issue(1, labels=("status/legacy", "bug")), issue(2, labels=("state:working",)))
    make(server, issue_statuses={"working": "state:working"}).set_status(1, "working")
    assert sorted(l["name"] for l in server.issues[1]["labels"]) == ["bug", "state:working"]


def test_status_with_the_same_label_writes_nothing():
    server = Server().add(issue(1, labels=("status/ready",)))
    make(server).set_status(1, "ready")
    assert server.sent == []


def test_unknown_status_fails_closed_with_no_write():
    server = Server().add(issue(1, labels=("status/ready",)))
    error = failure(lambda: make(server).set_status(1, "shipped"))
    assert (error.reason, error.write) == ("invalid", "none") and server.sent == []


def test_status_label_missing_in_the_repository_is_refused():
    server = Server().add(issue(1, labels=("status/ready",)))
    error = failure(lambda: make(server).set_status(1, "review"))
    assert (error.reason, error.write) == ("invalid", "none") and server.sent == []


def test_lost_status_swap_is_read_back_as_applied():
    server = Server().add(issue(1, labels=("status/ready",)), issue(2, labels=("status/working",)))
    server.lose.add(("PUT", f"{ISSUES}/1/labels"))
    make(server).set_status(1, "working")
    assert [l["name"] for l in server.issues[1]["labels"]] == ["status/working"]


NATIVE = dict(issue_status_mode="native", issue_statuses={"ready": "Todo", "working": "In Progress", "review": "In Review",
                                                          "done": "Done", "idea": "Backlog"})


def test_native_status_uses_the_mutation_with_the_repository_status_id_and_no_label():
    server = Server().add(issue(1, labels=("ready-for-work", "bug")))
    make(server, **NATIVE).set_status(1, "working")
    assert server.mutated == ["setIssueStatus"] and server.sent == []
    assert server.statuses[1] == "In Progress"
    assert [l["name"] for l in server.issues[1]["labels"]] == ["ready-for-work", "bug"]


def test_native_status_that_the_repository_does_not_have_is_refused_with_no_write():
    server = Server().add(issue(1))
    server.status_names = [(i, n) for i, n in server.status_names if n != "In Review"]
    error = failure(lambda: make(server, **NATIVE).set_status(1, "review"))
    assert (error.reason, error.write) == ("invalid", "none") and server.mutated == []


def test_native_status_with_a_lost_answer_is_read_back():
    server = Server().add(issue(1))
    server.glose.add("setIssueStatus")
    make(server, **NATIVE).set_status(1, "working")
    assert server.statuses[1] == "In Progress" and server.mutated == ["setIssueStatus"]


def test_native_status_with_a_lost_answer_and_an_unchanged_read_back_stays_unknown():
    server = Server().add(issue(1))
    server.statuses[1] = "Todo"
    server.gdrop.add("setIssueStatus")
    error = failure(lambda: make(server, **NATIVE).set_status(1, "working"))
    assert (error.write, error.reason) == ("unknown", "transient")
    assert server.statuses[1] == "Todo" and server.mutated == ["setIssueStatus"]


def test_native_status_accepts_a_configured_status_id():
    server = Server().add(issue(1))
    make(server, **{**NATIVE, "issue_statuses": {**NATIVE["issue_statuses"], "working": "PS_In Progress"}}).set_status(
        1, "working")
    assert server.statuses[1] == "In Progress"


# ---- errors

@pytest.mark.parametrize("status,text,extra,reason,write", [
    (422, "Validation Failed", {}, "invalid", "none"), (403, "API rate limit exceeded", {"X-RateLimit-Remaining": "0"},
                                                       "rate_limited", "none"),
    (401, "Bad credentials", {}, "scope", "none"), (409, "conflict", {}, "conflict", "none"),
    (500, "boom", {}, "transient", "unknown"), (502, "bad gateway", {}, "transient", "unknown")])
def test_write_failures_are_typed_with_their_effect(status, text, extra, reason, write):
    server = Server().add(issue(1, body="old"))
    def answer(method, path, payload):          # only the write fails: the read of the target before it succeeds
        server.sent.append((method, path, payload))
        return status, {k.lower(): v for k, v in extra.items()}, json.dumps({"message": text}).encode()
    server.write = answer
    error = failure(lambda: make(server).edit(1, "new"))
    assert (error.reason, error.write) == (reason, write)       # a 5xx whose read-back also fails stays unknown


def test_a_write_to_a_missing_issue_is_missing_when_the_repository_reads_and_scope_when_it_does_not():
    server = Server()
    assert failure(lambda: make(server).edit(9, "b")).reason == "missing"
    server = Server()
    server.repo_readable = False
    assert failure(lambda: make(server).edit(9, "b")).reason == "scope"


def test_the_port_error_of_a_partial_write_is_a_partial_write_record():
    record = issues_client.port_error(GitHubError("x", 500, "transient", "partial"))
    assert isinstance(record, errors.PartialWrite) and record.write == "partial"
    assert type(issues_client.port_error(GitHubError("x", 404, "missing"))) is errors.PortError


def test_the_token_is_not_in_a_write_error():
    server = Server().add(issue(1))
    server.fail[f"{ISSUES}/1"] = (422, "bad test-token", {})
    assert "test-token" not in str(failure(lambda: make(server).edit(1, "b")))


# ---- the methods that stay unsupported, human assignment

def test_other_protocol_methods_are_unsupported_with_no_request():
    server = Server().add(issue(1))
    client = make(server)
    for call in (lambda: client.claim(1, "e"), lambda: client.release(1, "e"),
                 lambda: client.finish(1, "e"), lambda: client.look(1), lambda: client.batch(1),
                 lambda: client.settle(1, "done", "e"), lambda: client.team_docs(), lambda: client.checkpoint(1)):
        error = failure(call)
        assert (error.reason, error.write) == ("unsupported", "none")
    assert server.log == []


def test_assignment_made_by_a_person_is_read_back_fresh():
    server = Server(me="Me").add(issue(1))
    client = make(server)
    client.open_records()                                  # a cached list from before the assignment
    assert not client.is_mine(1)
    server.issues[1]["assignees"] = [{"login": "me"}]
    assert client.is_mine(1)


# ---- notifications capability and doctor

def test_the_github_client_advertises_no_tracker_notifications():
    client = make(Server())
    assert client.capabilities["notifications"] is False
    assert failure(client.notifications).reason == "unsupported"


def test_notification_events_skip_an_unsupported_input_once_and_never_fail():
    client = make(Server())
    for setting in ("provider", "none"):
        assert tracker.notification_events(project(tracker_notifications=setting), client) == []


def test_a_client_without_a_capability_record_keeps_its_notifications():
    class Plain:
        def notifications(self):
            return [{"id": "1"}]
    assert tracker.notification_events(project(), Plain()) == [{"id": "1"}]
    assert tracker.notification_events(project(tracker_notifications="none"), Plain()) == []


def test_doctor_shows_a_selected_incompatible_capability_and_not_an_unused_method(monkeypatch):
    monkeypatch.setattr(issues_client, "gh_token", lambda repo: "test-token")
    monkeypatch.setattr(issues_client, "repo_slug", lambda repo: "o/r")
    ok, detail = doctor.tracker_capabilities(project())()
    assert not ok and "tracker_notifications" in detail and "notifications" in detail
    assert "claim" not in detail                           # intentionally unused methods are not a failure
    assert doctor.tracker_capabilities(project(tracker_notifications="none"))() == (True, "")


def test_tracker_notifications_setting_is_checked():
    assert project().tracker_notifications == "provider"
    with pytest.raises(config.ConfigError, match="tracker_notifications"):
        config.checked_settings("p", {"tracker_notifications": "all"})
    assert config.checked_settings("p", {"tracker_notifications": "none"})["tracker_notifications"] == "none"


# ---- the public guard

def test_a_public_github_project_can_write_a_status_and_the_text_is_vetted(monkeypatch, tmp_path):
    from singlepane.core import public_guard
    server = Server().add(issue(1, labels=("status/ready",)), issue(2, labels=("status/working",)))
    client = make(server, tracker_public=True)
    seen = []
    guarded = public_guard.Guarded(client, project(tracker_public=True))
    client.vet = lambda fields: seen.append(fields)
    monkeypatch.setattr(public_guard, "check", lambda *a, **k: None)
    guarded.set_status(1, "working")
    assert seen == [{"status": "status/working"}]
