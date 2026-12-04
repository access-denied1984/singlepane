"""The writes a role's card edit needs from the GitHub Issues client: create with labels, assignee, status and
blockers (a card the next planning pass takes at once), edit of title and body, assign and block, over
`fakes/github_server.py`."""
import pytest

from fakes.github_server import Server, issue
from singlepane.adapters.github.issues_transport import GitHubError
from test_github_writes import ISSUES, NATIVE, failure, make, posts


def server_with_labels(*names, **kwargs):
    server = Server(**kwargs)
    server.extra_labels.update(("status/ready", *names))        # a card made by `create` is ready unless told otherwise
    return server


# ---- create with labels, assignee, status, blockers

def test_create_sends_the_labels_and_the_assignee_and_reads_them_back():
    server = server_with_labels("area/ui", "bug")
    number = make(server).create("T", "B", labels=["area/ui", "bug"], assignee="dev")
    assert posts(server)[0][2] == {"title": "T", "body": "B", "labels": ["area/ui", "bug", "status/ready"],
                                   "assignees": ["dev"]}
    record = server.issues[number]
    assert [x["name"] for x in record["labels"]] == ["area/ui", "bug", "status/ready"] and [a["login"] for a in record["assignees"]] == ["dev"]


def test_create_with_a_label_the_repository_lacks_writes_nothing():
    server = server_with_labels("bug")
    error = failure(lambda: make(server).create("T", "B", labels=["bug", "nope"]))
    assert (error.reason, error.write) == ("invalid", "none") and server.sent == []


def test_create_with_a_status_label_in_labels_is_refused():
    server = server_with_labels("status/ready")
    error = failure(lambda: make(server).create("T", "B", labels=["status/ready"]))
    assert (error.reason, error.write) == ("invalid", "none") and server.sent == []


def test_create_with_a_status_puts_the_mapped_label_in_the_same_write():
    server = server_with_labels("status/idea")
    number = make(server).create("T", "B", status="idea")
    assert len(server.sent) == 1 and posts(server)[0][2]["labels"] == ["status/idea"]
    assert [x["name"] for x in server.issues[number]["labels"]] == ["status/idea"]


def test_create_with_an_unknown_status_writes_nothing():
    server = server_with_labels("status/idea")
    error = failure(lambda: make(server).create("T", "B", status="shipped"))
    assert (error.reason, error.write) == ("invalid", "none") and server.sent == []


def test_create_with_blockers_adds_each_dependency_and_reads_it_back():
    server = server_with_labels().add(issue(3), issue(4))
    client = make(server)
    number = client.create("T", "B", blocked_by=[3, 4])
    assert [s[2] for s in server.sent if s[1].endswith("/dependencies/blocked_by")] == [{"issue_id": 1003}, {"issue_id": 1004}]
    assert make(server).blockers(number) == [3, 4]


def test_create_with_a_blocker_that_does_not_exist_writes_nothing():
    server = server_with_labels().add(issue(3))
    error = failure(lambda: make(server).create("T", "B", blocked_by=[3, 99]))
    assert error.reason == "missing" and posts(server) == []


def test_create_whose_blocker_write_fails_is_partial_and_names_the_card():
    server = server_with_labels().add(issue(3))
    original = server.write

    def refuse(method, path, payload):
        if path.endswith("/dependencies/blocked_by"):
            server.sent.append((method, path, payload))
            return 422, {}, b'{"message": "Validation Failed"}'
        return original(method, path, payload)
    server.write = refuse
    error = failure(lambda: make(server).create("T", "B", blocked_by=[3]))
    number = max(server.issues)
    assert error.write == "partial" and f"#{number}" in str(error) and number > 3


# ---- a created card is takeable at once

def test_a_card_made_with_no_readiness_field_is_assigned_to_me_labelled_ready_and_taken():
    server = server_with_labels(me="Me")
    client = make(server)
    number = client.create("T", "B")
    assert posts(server)[0][2] == {"title": "T", "body": "B", "labels": ["status/ready"], "assignees": ["Me"]}
    card = make(server).planning_port(make(server).project).card(number)
    assert (card.takeable, card.why) == (True, None)


def test_the_ready_status_asked_for_by_name_is_the_same_card():
    server = server_with_labels(me="Me")
    number = make(server).create("T", "B", status="ready", assignee="Me")
    assert posts(server)[0][2] == {"title": "T", "body": "B", "labels": ["status/ready"], "assignees": ["Me"]}
    assert make(server).planning_port(make(server).project).card(number).takeable is True


def test_a_native_card_gets_the_dispatch_label_and_the_native_status_with_no_flag():
    server = server_with_labels("ready-for-work", me="Me")
    number = make(server, **NATIVE).create("T", "B")
    assert posts(server)[0][2]["labels"] == ["ready-for-work"] and posts(server)[0][2]["assignees"] == ["Me"]
    assert server.mutated == ["setIssueStatus"] and server.statuses[number] == "Todo"
    fresh = make(server, **NATIVE)
    assert fresh.planning_port(fresh.project).card(number).takeable is True


def test_a_native_card_with_the_ready_status_and_my_login_gets_the_dispatch_label_too():
    server = server_with_labels("ready-for-work", me="Me")
    number = make(server, **NATIVE).create("T", "B", status="ready", assignee="Me")
    assert posts(server)[0][2]["labels"] == ["ready-for-work"]
    fresh = make(server, **NATIVE)
    assert fresh.planning_port(fresh.project).card(number).takeable is True


def test_a_card_under_status_only_readiness_is_not_assigned():
    server = server_with_labels()
    client = make(server, issue_readiness="ready")
    number = client.create("T", "B")
    assert "assignees" not in posts(server)[0][2]
    assert client.planning_port(client.project).card(number).takeable is True


def test_a_card_keeps_the_labels_and_the_assignee_the_caller_names():
    server = server_with_labels("bug")
    number = make(server).create("T", "B", labels=["bug"], assignee="Me")
    assert posts(server)[0][2] == {"title": "T", "body": "B", "labels": ["bug", "status/ready"], "assignees": ["Me"]}
    assert number in server.issues


def test_another_status_makes_no_readiness_field():
    server = server_with_labels("status/idea", me="Me")
    number = make(server).create("T", "B", status="idea")
    assert posts(server)[0][2] == {"title": "T", "body": "B", "labels": ["status/idea"]}
    client = make(server)
    assert client.planning_port(client.project).card(number).why == "not-ready"


def test_create_without_the_status_label_in_the_repository_writes_nothing():
    server = Server()
    error = failure(lambda: make(server).create("T", "B"))
    assert (error.reason, error.write) == ("invalid", "none") and server.sent == []


def test_a_group_is_a_bare_issue():
    server = Server()
    make(server).create_group("T", "B")
    assert posts(server)[0][2] == {"title": "T", "body": "B"}


def test_the_whole_contract_in_one_call_is_taken_by_the_next_planning_pass_and_waits_for_an_open_blocker():
    from singlepane.core import planning
    server = server_with_labels("bug", me="Me").add(issue(3), issue(4, state="closed"))
    client = make(server)
    open_one = client.create("T", "B", labels=["bug"], assignee="Me", status="ready", blocked_by=[3])
    settled = client.create("U", "B", labels=["bug"], assignee="Me", status="ready", blocked_by=[4])
    fresh = make(server)
    port = fresh.planning_port(fresh.project)
    entries = [{"kind": "card", "number": n} for n in (open_one, settled)]
    plan = planning.plan(port, entries)
    assert plan.ready == [settled]
    assert (plan.waiting[open_one].kind, plan.waiting[open_one].cards) == ("external-blocker", (3,))


@pytest.mark.parametrize("settings, labels", [
    ({}, ["status/ready"]),
    (NATIVE, ["ready-for-work"]),
])
def test_a_public_tracker_vets_the_generated_values_before_the_first_request(settings, labels):
    server = server_with_labels("ready-for-work", me="Me")
    client = make(server, tracker_public=True, **settings)
    seen = []
    client.vet = lambda fields: seen.append(fields)
    client.create("T", "B")
    flat = [value for fields in seen for key, value in fields.items() for value in (value if isinstance(value, list) else [value])]
    assert "Me" in flat and all(name in flat for name in labels)


@pytest.mark.parametrize("settings", [{}, NATIVE])
def test_a_generated_value_that_the_vet_refuses_writes_nothing(settings):
    server = server_with_labels("ready-for-work", me="Me")
    client = make(server, tracker_public=True, **settings)

    def vet(fields):
        if "Me" in fields.values() or any("ready" in str(v) for v in fields.values()):
            raise RuntimeError("refused")
    client.vet = vet
    with pytest.raises(RuntimeError):
        client.create("T", "B")
    assert server.sent == []


# ---- edit, assign, block

def test_edit_writes_the_title_and_the_body_together_and_reads_them_back():
    server = Server().add(issue(1))
    make(server).edit(1, "new body", title="new title")
    assert [s[2] for s in server.sent] == [{"body": "new body", "title": "new title"}]
    assert (server.issues[1]["title"], server.issues[1]["body"]) == ("new title", "new body")


def test_edit_of_the_title_alone_keeps_the_body():
    server = Server().add(issue(1, body="kept"))
    make(server).edit(1, title="new title")
    assert (server.issues[1]["title"], server.issues[1]["body"]) == ("new title", "kept")


def test_edit_with_nothing_to_change_is_refused():
    server = Server().add(issue(1))
    error = failure(lambda: make(server).edit(1))
    assert (error.reason, error.write) == ("invalid", "none") and server.sent == []


def test_assign_adds_the_login_and_reads_it_back():
    server = Server().add(issue(1))
    make(server).assign(1, "dev")
    assert [a["login"] for a in server.issues[1]["assignees"]] == ["dev"]
    assert [s[:2] for s in server.sent] == [("POST", f"{ISSUES}/1/assignees")]


def test_assign_with_a_lost_answer_is_read_back_as_applied():
    server = Server().add(issue(1))
    server.lose.add(("POST", f"{ISSUES}/1/assignees"))
    make(server).assign(1, "dev")
    assert [a["login"] for a in server.issues[1]["assignees"]] == ["dev"]


def test_assign_of_a_pull_request_number_writes_nothing():
    from fakes.github_server import pull
    server = Server().add(pull(2))
    assert failure(lambda: make(server).assign(2, "dev")).reason == "missing" and server.sent == []


def test_block_adds_the_dependency_and_reads_it_back():
    server = Server().add(issue(1), issue(2))
    make(server).block(2, 1)           # 2 blocks 1
    assert server.blocked_by[1] == [2]
    assert [s[:3] for s in server.sent] == [("POST", f"{ISSUES}/1/dependencies/blocked_by", {"issue_id": 1002})]


def test_block_that_already_holds_writes_nothing():
    server = Server().add(issue(1), issue(2))
    server.blocked_by[1] = [2]
    make(server).block(2, 1)
    assert server.sent == []


def test_block_with_a_lost_answer_is_read_back_and_reported_partial():
    server = Server().add(issue(1), issue(2))
    server.lose.add(("POST", f"{ISSUES}/1/dependencies/blocked_by"))
    assert failure(lambda: make(server).block(2, 1)).write == "partial"
    assert server.blocked_by[1] == [2] and len(server.sent) == 1


def test_block_refuses_a_card_that_blocks_itself_and_a_missing_card():
    server = Server().add(issue(1))
    assert failure(lambda: make(server).block(1, 1)).reason == "invalid"
    assert failure(lambda: make(server).block(9, 1)).reason == "missing"
    assert server.sent == []


def test_block_is_no_longer_unsupported():
    from singlepane.adapters.github import issues_client
    assert "block" not in issues_client.UNSUPPORTED


@pytest.mark.parametrize("name", ["create", "edit", "close", "assign", "block"])
def test_no_card_write_answers_unsupported(name):
    server = Server().add(issue(1), issue(2))
    server.extra_labels.add("status/ready")
    client = make(server)
    calls = {"create": lambda: client.create("T", "B"), "edit": lambda: client.edit(1, "b"),
             "close": lambda: client.close(1, "not_planned"), "assign": lambda: client.assign(1, "dev"),
             "block": lambda: client.block(2, 1)}
    try:
        calls[name]()
    except GitHubError as error:
        assert error.reason != "unsupported"
