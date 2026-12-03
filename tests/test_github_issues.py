"""The GitHub Issues tracker client and its planning port: the reads (the writes: test_github_writes.py), over the
in-memory server of `fakes/github_server.py` (shapes read from the real API)."""
import dataclasses
import json

import pytest

from fakes.github_server import API, Server, issue, item, pull
from singlepane.adapters.github import issues_client
from singlepane.adapters.github.issues_transport import GitHubError
from singlepane.core import planning
from singlepane.core.planning import Access, Blocker, Card, Member
from singlepane.ports import tracker
from singlepane.settings import config

READY = "status/ready"


def project(**settings):
    base = dict(name="p", repo="/nowhere", key="SP", tracker="github", delivery="preview", skip_labels=("area/ui",))
    return config.Project(**{**base, **settings})


def make(server, **settings):
    client = issues_client.GitHubIssues(project(**settings), "o/r", lambda: "test-token", server)
    return client, client.planning_port(client.project)


def ready(number, **more):
    return issue(number, labels=more.pop("labels", (READY,)), assignees=more.pop("assignees", ("me",)), **more)


# ---- registration and settings

def test_github_is_a_builtin_tracker(monkeypatch):
    assert tracker.BUILTIN["github"] == "singlepane.adapters.github.issues_client"
    monkeypatch.setattr(issues_client, "gh_token", lambda repo: "test-token")
    monkeypatch.setattr(issues_client, "repo_slug", lambda repo: "o/r")
    built = tracker.build(project())
    assert isinstance(built, issues_client.GitHubIssues) and built.repo == "o/r"


def test_project_defaults_of_the_new_settings():
    p = project()
    assert (p.issue_readiness, p.issue_status_mode, p.not_planned_settles, p.issue_graph_page_size,
            p.issue_ready_label) == ("assigned_ready", "labels", False, 100, "ready-for-work")


@pytest.mark.parametrize("setting", [{"issue_readiness": "any"}, {"issue_status_mode": "board"},
                                     {"issue_graph_page_size": 0}, {"issue_graph_page_size": 101},
                                     {"issue_graph_page_size": "5"}, {"not_planned_settles": "yes"},
                                     {"issue_statuses": {"ready": ""}}, {"issue_statuses": {"later": "x"}},
                                     {"issue_ready_label": ""}])
def test_invalid_issue_settings_are_refused(setting):
    with pytest.raises(config.ConfigError, match="project p"):
        config.checked_settings("p", setting)


def test_valid_issue_settings_pass():
    spec = {"issue_readiness": "ready", "issue_status_mode": "native", "issue_graph_page_size": 100,
            "not_planned_settles": True, "issue_statuses": {"ready": "Todo"}, "issue_ready_label": "go"}
    assert config.checked_settings("p", spec)["issue_readiness"] == "ready"


# ---- the tracker client

def test_issue_record_has_what_make_run_reads():
    server = Server().add(ready(5, body=None))
    client, _ = make(server)
    record = client.issue(5)
    assert (record["number"], record["title"], record["state"], record["body"], record["html_url"]) == \
           (5, "Card 5", "open", "", "https://github.com/o/r/issues/5")
    assert {"id", "node_id", "state_reason", "labels", "assignees"} <= set(record)
    assert client.url(5) == "https://github.com/o/r/issues/5"


def test_a_pull_request_with_the_number_is_not_an_issue():
    server = Server().add(pull(7))
    client, port = make(server)
    with pytest.raises(GitHubError) as caught:
        client.issue(7)
    assert caught.value.reason == "missing"
    with pytest.raises(planning.PortError, match="no card #7"):
        port.card(7)
    with pytest.raises(GitHubError):
        client.url(7)


@pytest.mark.parametrize("marker", [{"url": "u"}, {}, None], ids=["object", "empty", "null"])
def test_the_presence_of_the_pull_request_key_excludes_a_payload(marker):
    server = Server(me="me").add(ready(1), ready(7, pull_request=marker), ready(8))
    client, port = make(server)
    with pytest.raises(GitHubError) as caught:
        client.issue(7)
    assert caught.value.reason == "missing"
    assert sorted(client.open_records()) == [1, 8]
    assert [r["number"] for r in port.open_cards()] == [1, 8]


def test_a_payload_of_another_number_is_not_the_issue_asked_for():
    server = Server().add(ready(1), ready(2))
    original = server.route
    server.route = lambda path, query: original(path.replace("/issues/3", "/issues/2"), query)
    client, _ = make(server)
    with pytest.raises(GitHubError):
        client.record(3)


def test_missing_issue_is_missing_only_when_the_repository_is_readable():
    server = Server()
    client, _ = make(server)
    with pytest.raises(GitHubError) as caught:
        client.issue(9)
    assert caught.value.reason == "missing" and isinstance(caught.value, tracker.TrackerError)
    server = Server()
    server.repo_readable = False
    client, _ = make(server)
    with pytest.raises(GitHubError) as caught:
        client.issue(9)
    assert caught.value.reason == "scope"


def test_reachable_me_and_is_mine_ignore_case():
    server = Server(me="Me").add(ready(1, assignees=("ME",)), ready(2, assignees=("other",)))
    client, _ = make(server)
    assert client.reachable() == {"ok": True, "repository": {"id": 4242, "full_name": "o/r"}}
    assert client.me() == {"login": "Me"}
    assert client.is_mine(1) and not client.is_mine(2)


def test_a_method_without_a_write_makes_no_request():
    server = Server().add(ready(1))
    client, _ = make(server)
    for call in (lambda: client.block(1, 2), lambda: client.claim(1, "e"), lambda: client.finish(1, "e"),
                 lambda: client.settle(1, "done", "e")):
        with pytest.raises(GitHubError) as caught:
            call()
        assert caught.value.reason == "unsupported" and caught.value.write == "none"
    assert server.log == []


def test_notifications_are_unsupported_not_empty():
    client, _ = make(Server())
    with pytest.raises(GitHubError) as caught:
        client.notifications()
    assert caught.value.reason == "unsupported"


def test_labels_and_columns_and_tagged_and_labelled():
    server = Server().add(ready(1, labels=(READY, "area/ui")), ready(2, state="closed", labels=("area/ui",)),
                          pull(3, labels=("area/ui",)))
    client, _ = make(server)
    assert client.labels() == [{"name": "area/ui"}, {"name": READY}]
    assert client.tagged("area/ui") == [1] and client.labelled(["area/ui"]) == [1]
    assert {"name": "ready", "slug": READY} in client.columns()


def test_status_of_a_card():
    server = Server().add(ready(1), issue(2), issue(3, labels=(READY, "status/idea")), issue(4, labels=("status/odd",)))
    client, _ = make(server)
    assert [client.status(n) for n in (1, 2, 3, 4)] == ["ready", None, None, None]


# ---- pagination

def test_open_cards_follow_every_page_and_skip_pull_requests():
    server = Server(page=2).add(*(ready(n) for n in range(1, 6)), pull(6), ready(7, state="closed"))
    client, port = make(server, issue_graph_page_size=2)
    rows = port.open_cards()
    assert [r["number"] for r in rows] == [1, 2, 3, 4, 5]
    assert rows[0] == {"number": 1, "title": "Card 1", "status": "ready"}
    assert sum("page=" in url for _, url in server.log) >= 3


def test_a_server_that_repeats_a_page_is_refused():
    server = Server(page=2).add(*(ready(n) for n in range(1, 6)))
    original = server.route

    def stuck(path, query):
        if path == "/repos/o/r/issues":
            query = dict(query, page=1)
        return original(path, query)
    server.route = stuck
    _, port = make(server, issue_graph_page_size=2)
    with pytest.raises(GitHubError, match="page"):
        port.open_cards()


def test_a_next_link_to_another_host_is_refused():
    server = Server(page=1).add(ready(1), ready(2))
    original = server.reply

    def foreign(data, extra=None):
        extra = {k: v.replace(API, "https://evil.example") for k, v in (extra or {}).items()}
        return original(data, extra)
    server.reply = foreign
    _, port = make(server, issue_graph_page_size=1)
    with pytest.raises(GitHubError):
        port.open_cards()


# ---- takeable

CASES = [
    ("takeable", ready(1), Card(1, True, None, (), frozenset(), "Card 1")),
    ("closed", ready(1, state="closed", reason="completed"), Card(1, False, "closed", (), frozenset(), "Card 1")),
    ("no status", issue(1, assignees=("me",)), Card(1, False, "not-ready", (), frozenset(), "Card 1")),
    ("not ready", ready(1, labels=("status/idea",)), Card(1, False, "not-ready", (), frozenset(), "Card 1")),
    ("unknown status", ready(1, labels=("status/odd",)), Card(1, False, "not-ready", (), frozenset(), "Card 1")),
    ("duplicate status", ready(1, labels=(READY, READY.replace("ready", "idea"))),
     Card(1, False, "not-ready", (), frozenset(), "Card 1")),
    ("unassigned report", ready(1, assignees=()), Card(1, False, "not-ready", (), frozenset(), "Card 1")),
    ("held by another", ready(1, assignees=("other",)), Card(1, False, "owned", (), frozenset(), "Card 1")),
    ("shared", ready(1, assignees=("me", "other")), Card(1, False, "owned", (), frozenset(), "Card 1")),
    ("empty body", ready(1, body="  "), Card(1, False, "invalid-form", (), frozenset(), "Card 1")),
    ("null body", ready(1, body=None), Card(1, False, "invalid-form", (), frozenset(), "Card 1")),
    ("tags", ready(1, labels=(READY, "area/ui", "other")),
     Card(1, True, None, (), frozenset({"area/ui"}), "Card 1")),
]


@pytest.mark.parametrize("name,record,expected", CASES, ids=[c[0] for c in CASES])
def test_card_readiness(name, record, expected):
    _, port = make(Server(me="me").add(record))
    assert port.card(1) == expected


def test_closed_record_outside_the_open_list_is_read_by_number():
    server = Server(me="me").add(ready(1, state="closed", reason="completed"))
    _, port = make(server)
    assert port.card(1).why == "closed"


def test_readiness_ready_takes_an_unassigned_issue_but_not_one_held_by_another():
    server = Server(me="me").add(ready(1, assignees=()), ready(2, assignees=("other",)))
    _, port = make(server, issue_readiness="ready")
    assert port.card(1).takeable and port.card(2).why == "owned"


def native(server, **more):
    return make(server, issue_status_mode="native", issue_statuses={"ready": "Todo", **more})


def test_native_mode_needs_the_dispatch_label_and_the_issue_status():
    server = Server(me="me").add(issue(1, labels=("ready-for-work",), assignees=("me",)),
                                 issue(2, assignees=("me",)),                           # assigned, Todo, no label
                                 issue(3, labels=("ready-for-work",), assignees=("me",)),   # Backlog
                                 issue(4, labels=("ready-for-work",), assignees=("me",)))   # no status
    server.statuses = {1: "Todo", 2: "Todo", 3: "Backlog"}
    _, port = native(server)
    assert [port.card(n).takeable for n in (1, 2, 3, 4)] == [True, False, False, False]
    assert port.card(2).why == "not-ready"


def test_native_status_is_the_issue_status_not_the_project_item():
    server = Server(me="me").add(issue(1, labels=("ready-for-work",), assignees=("me",)),
                                 issue(2, labels=("ready-for-work",), assignees=("me",)))
    server.statuses = {1: "Backlog", 2: "Todo"}
    server.status_items = {1: [item("PVT_1", "Todo")]}          # the Project says Todo, the issue says Backlog; 2 has no item
    _, port = native(server)
    assert [port.card(n).takeable for n in (1, 2)] == [False, True]
    assert port.open_cards()[0]["status"] is None and port.open_cards()[1]["status"] == "ready"
    assert not any("projectItems" in str(entry) for entry in server.log)


def test_native_status_is_matched_by_name_or_id():
    server = Server(me="me").add(issue(1, labels=("ready-for-work",), assignees=("me",)))
    server.statuses = {1: "Todo"}
    _, port = native(server, working="PS_Todo")
    assert port.card(1).why == "not-ready"      # the id of Todo is configured as `working`
    _, port = make(server, issue_status_mode="native", issue_statuses={"ready": "PS_Todo"})
    assert port.card(1).takeable


def test_native_mode_without_a_ready_name_is_refused_and_needs_no_project():
    make(Server(), issue_status_mode="native", issue_statuses={"ready": "Todo"})
    with pytest.raises(GitHubError, match="ready"):
        make(Server(), issue_status_mode="native")


@pytest.mark.parametrize("names", [{"idea": "status/ready"}, {"idea": "Todo", "ready": "Todo"},
                                   {"idea": "Ready", "ready": "ready"}])
def test_a_status_name_for_two_meanings_is_refused(names):
    with pytest.raises(config.ConfigError, match="project p"):
        config.checked_settings("p", {"issue_statuses": names})
    with pytest.raises(GitHubError) as caught:
        make(Server(), issue_statuses=names)
    assert caught.value.reason == "invalid"


# ---- blockers

def test_blockers_settle_by_verified_closure_only():
    server = Server(me="me").add(
        ready(1), ready(2, state="closed", reason="completed"), ready(3), ready(4, state="closed", reason="not_planned"),
        ready(5, state="closed", reason=None))
    server.blocked_by[1] = [2, 3, 4, 5]
    _, port = make(server)
    got = {b.number: b.settled for b in port.card(1).blockers}
    assert got == {2: True, 3: False, 4: False, 5: True}


def outside(number, **more):
    return issue(number, repo="elsewhere/x", **more)


@pytest.mark.parametrize("blocker", [outside(5), outside(5, state="closed", reason="completed"),
                                     pull(5), pull(5, pull_request=None), pull(5, pull_request={}),
                                     {k: v for k, v in issue(5).items() if k != "repository_url"}],
                         ids=["outside open", "outside closed", "pull request", "pr null", "pr empty", "no repository"])
def test_a_blocker_that_is_no_issue_of_this_repository_holds_the_card_by_name(blocker):
    server = Server(me="me").add(ready(1), pull(5))      # a local pull request with the same number
    server.blocked_by[1] = [blocker]
    _, port = make(server)
    card = port.card(1)
    assert (card.takeable, card.why, card.blockers) == (False, "external-blocker", ())


def test_a_failed_open_list_read_leaves_no_partial_cache():
    broken = {**issue(2), "title": None}
    server = Server(me="me").add(ready(1), broken)
    client, port = make(server)
    for _ in range(2):
        with pytest.raises(GitHubError):
            client.open_records()
    assert client._open is None
    with pytest.raises(GitHubError):
        port.open_cards()


def test_partial_graph_rows_are_a_failed_read_not_an_empty_list():
    for broken in ({}, {"number": 3}, {"number": "3", "state": "open"}, {**issue(3), "state": "weird"}, "x", None):
        server = Server(me="me").add(ready(1))
        server.blocked_by[1] = [broken]
        client, port = make(server)
        with pytest.raises(GitHubError) as caught:
            port.card(1)
        assert caught.value.reason == "transient"
        with pytest.raises(GitHubError):
            client.blockers(1)


def test_not_planned_settles_by_setting():
    server = Server(me="me").add(ready(1), ready(4, state="closed", reason="not_planned"),
                                 ready(5, state="closed", reason="duplicate"))
    server.blocked_by[1] = [4, 5]
    _, port = make(server, not_planned_settles=True)
    assert [b.settled for b in port.card(1).blockers] == [True, True]


def test_a_blocker_read_that_fails_is_not_a_takeable_card():
    server = Server(me="me").add(ready(1))
    server.fail["/repos/o/r/issues/1/dependencies/blocked_by"] = (502, "Bad Gateway", {})
    _, port = make(server)
    with pytest.raises(GitHubError) as caught:
        port.card(1)
    assert caught.value.reason == "transient"


def test_blockers_and_relations():
    server = Server().add(ready(1), ready(2), ready(3, state="closed", reason="completed"))
    server.blocked_by[1] = [2]
    server.blocked_by[2] = [3]
    client, _ = make(server)
    assert client.blockers(1) == [2]
    assert client.relations() == [{"blocker": 2, "blocked": 1}]     # open cards only; 3 is closed


# ---- epics

def epic_server():
    server = Server(me="me", page=2).add(
        issue(10, title="Epic", labels=(), assignees=()), ready(11), ready(12, labels=(READY, "area/ui")),
        ready(13, state="closed", reason="completed"), ready(14), pull(20), issue(30, assignees=()),
        issue(50, labels=(), assignees=()))
    server.subs[10] = [11, 12, 13, 14]
    server.blocked_by[12] = [11]
    server.blocked_by[14] = [50]
    return server


def test_epics_list_and_the_stable_selector():
    _, port = make(epic_server(), issue_graph_page_size=2)
    assert port.epics() == [{"name": "10", "title": "#10 Epic", "total": 4, "completed": 1}]


def test_epic_members_over_several_pages_with_edges_and_tags():
    _, port = make(epic_server(), issue_graph_page_size=2)
    assert port.epic("10") == [Member(11, (), frozenset(), 11), Member(12, (11,), frozenset({"area/ui"}), 12),
                               Member(13, (), frozenset(), 13), Member(14, (50,), frozenset(), 14)]


def test_epic_is_resolved_by_issue_number_only():
    _, port = make(epic_server())
    for ref in ("E-1", "20", "77"):
        with pytest.raises(planning.PortError):
            port.epic(ref)


def test_epic_member_with_an_outside_blocker_refuses_the_graph_even_beside_a_local_number():
    server = epic_server()
    server.blocked_by[14] = [issue(11, repo="elsewhere/x")]        # same number as the local member 11
    client, port = make(server)
    with pytest.raises(planning.PortError, match="another repository"):
        port.epic("10")
    with pytest.raises(GitHubError):
        client.plan_epic("10")


def test_partial_sub_issue_rows_are_a_failed_read():
    for broken in ({}, {"number": 15}, {**issue(15), "labels": None}, {**issue(15), "title": None}, "x", None):
        server = epic_server()
        server.subs[10] = [11, broken]
        _, port = make(server)
        with pytest.raises(GitHubError) as caught:
            port.epic("10")
        assert caught.value.reason == "transient"


def test_a_pull_request_payload_is_never_an_epic_member_or_an_open_issue():
    for marker in ({}, None, {"url": "u"}):
        server = epic_server()
        server.add(pull(41, pull_request=marker))
        server.subs[10].append(41)
        client, port = make(server)
        assert [m.number for m in port.epic("10")] == [11, 12, 13, 14]
        assert 41 not in client.open_records()


def test_epic_with_a_sub_issue_of_another_repository_is_refused():
    server = epic_server()
    server.add(issue(40, repo="elsewhere/x"))
    server.subs[10].append(40)
    _, port = make(server)
    with pytest.raises(planning.PortError, match="another repository"):
        port.epic("10")


def test_tracker_members_container_epic_cards_and_plan_epic():
    client, _ = make(epic_server())
    assert client.container("10")["title"] == "Epic" and client.container("10")["body"] == "A body"
    assert [m["number"] for m in client.members("10")] == [11, 12, 13, 14]
    assert client.members("10")[1] == {"number": 12, "title": "Card 12", "status": "ready", "deps": [11],
                                       "tags": ["area/ui"], "order": 12}
    assert client.epic_cards("10") == [{"number": n, "title": f"Card {n}"} for n in (11, 12, 13, 14)]
    assert {"number": 12, "deps": [11], "title": "Card 12"} in client.plan_epic("10")
    assert client.epics() == [{"name": "10", "title": "#10 Epic", "total": 4, "completed": 1}]


# ---- access and failures

@pytest.mark.parametrize("path,status", [("/repos/o/r/issues", 401), ("/repos/o/r/issues", 403), ("/repos/o/r", 404)])
def test_inaccessible_repository_is_denied_not_empty(path, status):
    server = Server()
    server.fail[path] = (status, "no", {})
    _, port = make(server)
    assert port.access() == Access(False, "scope")


def test_rate_limit_is_not_a_denial():
    server = Server()
    server.fail["/repos/o/r/issues"] = (403, "API rate limit exceeded", {"X-RateLimit-Remaining": "0"})
    _, port = make(server)
    with pytest.raises(GitHubError) as caught:
        port.access()
    assert caught.value.reason == "rate_limited"


def test_access_ok():
    assert make(Server())[1].access() == Access(True)


def test_inaccessible_single_record_is_not_takeable():
    server = Server(me="me").add(ready(1, state="closed", reason="completed"))
    server.fail["/repos/o/r/issues/1"] = (403, "Resource not accessible", {})
    _, port = make(server)
    assert port.card(1) == Card(1, False, "inaccessible", (), frozenset(), "")


def test_token_never_appears_in_an_error():
    server = Server()
    server.fail["/repos/o/r/issues"] = (500, "boom test-token", {})
    _, port = make(server)
    with pytest.raises(GitHubError) as caught:
        port.open_cards()
    assert "test-token" not in str(caught.value)


def test_error_maps_to_the_port_error_record():
    error = GitHubError("x", status=429, reason="rate_limited")
    record = issues_client.port_error(error)
    assert (record.code, record.write, record.details["status"]) == ("rate_limited", "none", 429)


# ---- the planner over this port

def test_planner_makes_a_ready_card_ready_and_waits_for_open_blockers():
    server = Server(me="me").add(ready(1), ready(2), ready(3, assignees=()))
    server.blocked_by[2] = [1]
    _, port = make(server)
    plan = planning.plan(port, [{"kind": "card", "number": n} for n in (1, 2, 3)])
    assert plan.ready == [1]
    assert plan.waiting[2] == planning.Wait("external-blocker", (1,)) and plan.waiting[3] == planning.Wait("not-ready")


def test_planner_over_an_epic_orders_blocks_and_holds_outside_blockers():
    _, port = make(epic_server())
    plan = planning.plan(port, [{"kind": "epic", "project": "p", "name": "10"}])
    assert plan.ready == [11] and plan.order == [11, 12, 13, 14]
    assert plan.waiting == {12: planning.Wait("blocked", (11,)), 14: planning.Wait("external-blocker", (50,))}


def test_json_rows_match_the_cli_shape():
    _, port = make(epic_server())
    json.dumps(port.epics()), json.dumps(port.open_cards())
    assert set(port.open_cards()[0]) == {"number", "title", "status"}


def test_queue_order_by_creation_reaches_the_planner_of_an_epic():
    """`queue.order_fallback = created`: equal cards are queued by creation time, from the sub-issue rows to the plan."""
    from test_card_read import project_ordered_by_creation
    server = Server(me="me", page=2).add(
        issue(10, title="Epic", labels=(), assignees=()),
        ready(11, created_at="2026-03-01T00:00:00Z"), ready(12, created_at="2026-01-01T00:00:00Z"),
        ready(13, created_at="2026-02-01T00:00:00Z"))
    server.subs[10] = [11, 12, 13]
    client = issues_client.GitHubIssues(project_ordered_by_creation(), "o/r", lambda: "test-token", server)
    port = client.planning_port(client.project)
    assert [m.order for m in port.epic("10")] == ["2026-03-01T00:00:00Z", "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"]
    plan = planning.plan(port, [{"kind": "epic", "project": "p", "name": "10"}])
    assert plan.order == [12, 13, 11]
    _, by_number = make(server)
    assert [m.order for m in by_number.epic("10")] == [11, 12, 13]
