"""`block` and `set_parent` of the GitHub Issues client: validated before the first write, read back after it, the
dependency graph and the sub-issue graph kept apart. Over `fakes/github_server.py`; its sub-issue routes follow the
REST docs ("Add sub-issue", "Remove sub-issue", "Get parent issue")."""
import pytest

import test_github_writes as tw
from fakes.github_server import Server, issue, pull
from test_github_writes import ISSUES, failure, make

DEPS = "/dependencies/blocked_by"


def graph(*numbers):
    return Server().add(*(issue(n) for n in numbers))


def refused(server, call, reason="invalid"):
    error = failure(call)
    assert (error.reason, error.write) == (reason, "none") and server.sent == []
    return error


def drop_answers(server):
    """Every write is lost with no effect: the connection drops before GitHub applies it."""
    def lost(method, path, payload):
        server.sent.append((method, path, payload))
        raise OSError("connection dropped")
    server.write = lost


def answer_without_effect(server):
    """Every write is answered 201 and changes nothing."""
    server.write = lambda method, path, payload: (server.sent.append((method, path, payload)) or (201, {}, b"{}"))


def reroute(server, path, answer):
    """GET `path` answers `answer(server)` instead of what the server holds."""
    base = server.route

    def route(requested, query):
        return answer(server) if requested == path else base(requested, query)
    server.route = route


# ---- block: validation before the first write

def test_block_refuses_a_direct_cycle():
    server = graph(1, 2)
    server.blocked_by[2] = [1]                  # 1 already blocks 2
    refused(server, lambda: make(server).block(2, 1))


def test_block_refuses_a_cycle_through_a_chain():
    server = graph(1, 2, 3)
    server.blocked_by[2] = [3]                  # 3 blocks 2
    server.blocked_by[3] = [1]                  # 1 blocks 3
    error = refused(server, lambda: make(server).block(2, 1))      # 2 would block 1: 1 -> 3 -> 2 -> 1
    assert "cycle" in str(error)


def test_block_on_a_chain_that_does_not_return_is_written():
    server = graph(1, 2, 3)
    server.blocked_by[2] = [3]
    make(server).block(2, 1)
    assert server.blocked_by[1] == [2]


def test_block_refuses_a_self_link_before_any_request():
    server = graph(1)
    refused(server, lambda: make(server).block(1, 1))
    assert server.log == []


@pytest.mark.parametrize("bad", [0, -1, True, "2", None, 1.5])
def test_block_refuses_what_is_not_an_issue_number(bad):
    server = graph(1, 2)
    refused(server, lambda: make(server).block(bad, 1))
    assert server.log == []


def test_block_refuses_a_blocker_of_another_repository_on_the_way():
    server = graph(1, 2)
    server.blocked_by[2] = [issue(9, repo="elsewhere/x")]
    refused(server, lambda: make(server).block(2, 1))


def test_block_refuses_a_pull_request_on_the_way():
    server = graph(1, 2).add(pull(7))
    server.blocked_by[2] = [7]
    refused(server, lambda: make(server).block(2, 1))


def test_block_refuses_an_unreachable_graph():
    server = graph(1, 2, 3)
    server.blocked_by[2] = [3]
    server.fail[f"{ISSUES}/3{DEPS}"] = (502, "Bad Gateway", {})
    error = failure(lambda: make(server).block(2, 1))
    assert (error.write, server.sent) == ("none", [])


def test_block_refuses_a_partial_row_on_the_way():
    server = graph(1, 2)
    server.blocked_by[2] = [{"number": 3, "repository_url": "https://api.github.com/repos/o/r"}]
    error = failure(lambda: make(server).block(2, 1))
    assert (error.write, server.sent) == ("none", [])


def test_block_refuses_when_a_later_page_of_the_graph_fails():
    server = graph(1, 2, 3, 4, 5)
    server.blocked_by[2] = [3, 4, 5]

    def second_page_fails(method, url, headers, body):
        if method == "GET" and "page=2" in url and "/issues/2/dependencies" in url:
            return 502, {}, b'{"message": "Bad Gateway"}'
        return server(method, url, headers, body)
    client = tw.issues_client.GitHubIssues(tw.project(issue_graph_page_size=2), "o/r", lambda: "test-token",
                                           second_page_fails)
    error = failure(lambda: client.block(2, 1))
    assert (error.write, server.sent) == ("none", [])


def test_block_finds_the_cycle_on_a_later_page_and_pages_by_the_setting():
    server = graph(1, 2, 3, 4, 5)
    server.blocked_by[2] = [3, 4, 5]            # 5 is on the second page
    server.blocked_by[5] = [1]
    refused(server, lambda: make(server, issue_graph_page_size=2).block(2, 1))
    reads = [url for method, url in server.log if "/issues/2/dependencies" in url]
    assert len(reads) == 2 and all("per_page=2" in url for url in reads)


def test_block_refuses_a_missing_issue_and_a_pull_request():
    server = graph(1).add(pull(2))
    refused(server, lambda: make(server).block(9, 1), "missing")
    refused(server, lambda: make(server).block(2, 1), "missing")


# ---- block: after the write

def test_block_reads_the_exact_edge_back():
    server = graph(1, 2)
    make(server).block(2, 1)
    assert [s[:3] for s in server.sent] == [("POST", f"{ISSUES}/1{DEPS}", {"issue_id": 1002})]
    assert server.log[-1][0] == "GET" and f"{ISSUES}/1{DEPS}" in server.log[-1][1]


def test_block_accepted_but_not_shown_on_read_back_is_partial():
    server = graph(1, 2)
    answer_without_effect(server)
    error = failure(lambda: make(server).block(2, 1))
    assert (error.reason, error.write) == ("conflict", "partial") and len(server.sent) == 1


def test_block_with_a_lost_answer_and_no_effect_is_unknown_and_not_replayed():
    server = graph(1, 2)
    drop_answers(server)
    error = failure(lambda: make(server).block(2, 1))
    assert error.write == "unknown" and len(server.sent) == 1


def test_block_with_a_lost_answer_that_was_applied_is_read_back_and_not_replayed():
    server = graph(1, 2)
    server.lose.add(("POST", f"{ISSUES}/1{DEPS}"))
    error = failure(lambda: make(server).block(2, 1))
    assert (error.write, server.blocked_by[1], len(server.sent)) == ("partial", [2], 1)


def test_block_with_a_read_back_that_fails_after_the_write_is_unknown():
    server = graph(1, 2)
    base = server.write

    def write_then_break(method, path, payload):
        answer = base(method, path, payload)
        server.fail[f"{ISSUES}/1{DEPS}"] = (502, "Bad Gateway", {})
        return answer
    server.write = write_then_break
    error = failure(lambda: make(server).block(2, 1))
    assert error.write == "unknown" and len(server.sent) == 1


def test_block_that_holds_is_not_sent():
    server = graph(1, 2)
    server.blocked_by[1] = [2]
    make(server).block(2, 1)
    assert server.sent == []


def test_block_whose_repository_changes_under_it_is_not_trusted():
    server = graph(1, 2)
    state = {"id": 4242}
    reroute(server, "/repos/o/r", lambda s: s.reply({"id": state["id"], "full_name": "o/r"}))
    base = server.write

    def write(method, path, payload):
        state["id"] = 9999
        return base(method, path, payload)
    server.write = write
    error = failure(lambda: make(server).block(2, 1))
    assert error.write in ("partial", "unknown") and len(server.sent) == 1


# ---- set_parent

def test_set_parent_adds_the_sub_issue_and_reads_the_parent_back():
    server = graph(1, 2)
    make(server).set_parent(1, 2)
    assert server.subs[2] == [1]
    assert [s[:3] for s in server.sent] == [("POST", f"{ISSUES}/2/sub_issues", {"sub_issue_id": 1001})]
    assert server.log[-1][0] == "GET" and server.log[-1][1].endswith(f"{ISSUES}/1/parent")


def test_set_parent_that_holds_writes_nothing():
    server = graph(1, 2)
    server.subs[2] = [1]
    make(server).set_parent(1, 2)
    assert server.sent == []


def test_set_parent_refuses_a_second_parent():
    server = graph(1, 2, 3)
    server.subs[3] = [1]
    error = refused(server, lambda: make(server).set_parent(1, 2), "conflict")
    assert "#3" in str(error) and server.subs == {3: [1]}


def test_set_parent_replaces_the_parent_when_asked():
    server = graph(1, 2, 3)
    server.subs[3] = [1]
    make(server).set_parent(1, 2, replace=True)
    assert server.subs[2] == [1] and server.subs[3] == []
    assert [s[:3] for s in server.sent] == [("POST", f"{ISSUES}/2/sub_issues",
                                             {"sub_issue_id": 1001, "replace_parent": True})]


def test_set_parent_replace_of_the_same_parent_writes_nothing():
    server = graph(1, 2)
    server.subs[2] = [1]
    make(server).set_parent(1, 2, replace=True)
    assert server.sent == []


def test_set_parent_replace_must_be_a_boolean():
    server = graph(1, 2)
    refused(server, lambda: make(server).set_parent(1, 2, replace="yes"))


def test_set_parent_none_removes_the_parent():
    server = graph(1, 3)
    server.subs[3] = [1]
    make(server).set_parent(1, None)
    assert server.subs[3] == []
    assert [s[:3] for s in server.sent] == [("DELETE", f"{ISSUES}/3/sub_issue", {"sub_issue_id": 1001})]


def test_set_parent_none_without_a_parent_writes_nothing():
    server = graph(1)
    make(server).set_parent(1, None)
    assert server.sent == []


def test_set_parent_refuses_itself_before_any_request():
    server = graph(1)
    refused(server, lambda: make(server).set_parent(1, 1))
    assert server.log == []


def test_set_parent_refuses_a_cycle_up_the_parents():
    server = graph(1, 2, 3)
    server.subs[3] = [2]                        # 3 is the parent of 2
    server.subs[2] = [1]                        # 2 is the parent of 1
    error = refused(server, lambda: make(server).set_parent(3, 1))     # 1 would become the parent of 3
    assert "cycle" in str(error)


def test_set_parent_refuses_a_direct_cycle():
    server = graph(1, 2)
    server.subs[2] = [1]
    refused(server, lambda: make(server).set_parent(2, 1))


def test_set_parent_refuses_a_parent_of_another_repository_on_the_way():
    server = graph(1, 2, 3)
    server.subs[3] = [2]
    reroute(server, f"{ISSUES}/3/parent", lambda s: s.reply(issue(9, repo="elsewhere/x")))
    refused(server, lambda: make(server).set_parent(1, 3))


def test_set_parent_refuses_when_the_parents_cannot_be_read():
    server = graph(1, 2)
    server.fail[f"{ISSUES}/2/parent"] = (502, "Bad Gateway", {})
    error = failure(lambda: make(server).set_parent(1, 2))
    assert (error.write, server.sent) == ("none", [])


def test_set_parent_refuses_a_partial_parent_row():
    server = graph(1, 2)
    reroute(server, f"{ISSUES}/2/parent",
            lambda s: s.reply({"number": 5, "repository_url": "https://api.github.com/repos/o/r"}))
    error = failure(lambda: make(server).set_parent(1, 2))
    assert (error.write, server.sent) == ("none", [])


def test_set_parent_of_a_missing_issue_and_a_pull_request_writes_nothing():
    server = graph(1).add(pull(2))
    refused(server, lambda: make(server).set_parent(1, 9), "missing")
    refused(server, lambda: make(server).set_parent(1, 2), "missing")
    refused(server, lambda: make(server).set_parent(9, 1), "missing")


@pytest.mark.parametrize("bad", [0, -2, True, "2", 1.5])
def test_set_parent_refuses_what_is_not_an_issue_number(bad):
    server = graph(1, 2)
    refused(server, lambda: make(server).set_parent(bad, 2))
    refused(server, lambda: make(server).set_parent(1, bad))
    assert server.log == []


def test_set_parent_accepted_but_not_shown_on_read_back_is_partial():
    server = graph(1, 2)
    answer_without_effect(server)
    error = failure(lambda: make(server).set_parent(1, 2))
    assert (error.reason, error.write) == ("conflict", "partial") and len(server.sent) == 1


def test_set_parent_with_a_lost_answer_that_was_applied_is_read_back_and_not_replayed():
    server = graph(1, 2)
    server.lose.add(("POST", f"{ISSUES}/2/sub_issues"))
    error = failure(lambda: make(server).set_parent(1, 2))
    assert (error.write, server.subs[2], len(server.sent)) == ("partial", [1], 1)


def test_set_parent_with_a_lost_answer_and_no_effect_is_unknown_and_not_replayed():
    server = graph(1, 2)
    drop_answers(server)
    error = failure(lambda: make(server).set_parent(1, 2))
    assert error.write == "unknown" and len(server.sent) == 1


def test_set_parent_removal_with_a_lost_answer_is_read_back():
    server = graph(1, 3)
    server.subs[3] = [1]
    server.lose.add(("DELETE", f"{ISSUES}/3/sub_issue"))
    error = failure(lambda: make(server).set_parent(1, None))
    assert (error.write, server.subs[3], len(server.sent)) == ("partial", [], 1)


def test_a_rejected_replace_that_the_read_back_does_not_show_is_unknown():
    server = graph(1, 2, 3)
    server.subs[3] = [1]
    server.write = lambda method, path, payload: (server.sent.append((method, path, payload))
                                                  or (422, {}, b'{"message": "Validation Failed"}'))
    error = failure(lambda: make(server).set_parent(1, 2, replace=True))
    assert (error.reason, error.write) == ("invalid", "unknown") and server.subs[3] == [1]
    assert server.log[-1][0] == "GET" and server.log[-1][1].endswith(f"{ISSUES}/1/parent")    # read back, not replayed


# ---- the two graphs stay apart

def test_a_pair_in_both_graphs_is_written_and_read_back_per_graph():
    server = graph(1, 2)
    server.subs[2] = [1]                        # 2 is the parent of 1
    make(server).block(2, 1)                    # and now 2 blocks 1 as well
    assert server.blocked_by[1] == [2] and server.subs[2] == [1]
    assert [s[1] for s in server.sent] == [f"{ISSUES}/1{DEPS}"]


def test_a_blocker_is_not_a_parent_for_the_parent_cycle_check():
    server = graph(1, 2)
    server.blocked_by[2] = [1]                  # 1 blocks 2
    make(server).set_parent(1, 2)               # 2 becomes the parent of 1: the other graph, no cycle
    assert server.subs[2] == [1] and server.blocked_by[2] == [1]


def test_a_parent_is_not_a_blocker_for_the_dependency_cycle_check():
    server = graph(1, 2)
    server.subs[1] = [2]                        # 1 is the parent of 2
    make(server).block(2, 1)                    # 2 blocks 1: the other graph, no cycle
    assert server.blocked_by[1] == [2]


def test_a_dependency_that_holds_does_not_stand_for_the_parent_edge():
    server = graph(1, 2)
    server.blocked_by[1] = [2]
    make(server).set_parent(1, 2)
    assert server.subs[2] == [1] and server.blocked_by[1] == [2]



# ---- identity of both sides, before and after the write

def renumbered(server, number, after):
    """GET issue `number` answers its true record `after` times, then another issue's id under the same number."""
    count = {"n": 0}
    base = server.route
    path = f"{ISSUES}/{number}"

    def route(requested, query):
        if requested == path:
            count["n"] += 1
            if count["n"] > after:
                return server.reply({**server.issues[number], "id": 7777})
        return base(requested, query)
    server.route = route


def changes_after_write(server, number):
    base = server.write

    def write(method, path, payload):
        out = base(method, path, payload)
        renumbered(server, number, after=0)
        return out
    server.write = write


@pytest.mark.parametrize("number", [1, 2])
def test_block_refuses_when_either_side_changes_identity_before_the_write(number):
    server = graph(1, 2)
    renumbered(server, number, after=1)
    refused(server, lambda: make(server).block(2, 1), "conflict")


@pytest.mark.parametrize("number", [1, 2])
def test_block_whose_side_changes_identity_after_the_write_is_not_trusted(number):
    server = graph(1, 2)
    changes_after_write(server, number)
    error = failure(lambda: make(server).block(2, 1))
    assert error.write in ("partial", "unknown") and len(server.sent) == 1


@pytest.mark.parametrize("number", [1, 2])
def test_set_parent_refuses_when_either_side_changes_identity_before_the_write(number):
    server = graph(1, 2)
    renumbered(server, number, after=1)
    refused(server, lambda: make(server).set_parent(1, 2), "conflict")


@pytest.mark.parametrize("number", [1, 2])
def test_set_parent_whose_side_changes_identity_after_the_write_is_not_trusted(number):
    server = graph(1, 2)
    changes_after_write(server, number)
    error = failure(lambda: make(server).set_parent(1, 2))
    assert error.write in ("partial", "unknown") and len(server.sent) == 1


def test_set_parent_removal_refuses_when_the_child_changes_identity_before_the_write():
    server = graph(1, 3)
    server.subs[3] = [1]
    renumbered(server, 1, after=1)
    refused(server, lambda: make(server).set_parent(1, None), "conflict")


def test_removal_whose_child_changes_identity_after_the_write_is_not_trusted():
    server = graph(1, 3)
    server.subs[3] = [1]
    changes_after_write(server, 1)
    error = failure(lambda: make(server).set_parent(1, None))
    assert error.write in ("partial", "unknown") and len(server.sent) == 1


def test_block_refuses_an_issue_without_an_id_before_the_write():
    server = graph(1, 2)
    reroute(server, f"{ISSUES}/1", lambda s: s.reply({k: v for k, v in s.issues[1].items() if k != "id"}))
    error = failure(lambda: make(server).block(2, 1))
    assert (error.write, server.sent) == ("none", [])


def test_set_parent_refuses_an_issue_without_an_id_before_the_write():
    server = graph(1, 2)
    reroute(server, f"{ISSUES}/1", lambda s: s.reply({k: v for k, v in s.issues[1].items() if k != "id"}))
    error = failure(lambda: make(server).set_parent(1, 2))
    assert (error.write, server.sent) == ("none", [])


# ---- an unreadable ancestor is not "no parent"

def test_set_parent_refuses_when_an_ancestor_on_the_way_cannot_be_read():
    server = graph(1, 2, 3)
    server.subs[2] = [3]                        # 2 is the parent of 3; 2 reads neither itself nor its parent
    server.fail[f"{ISSUES}/2/parent"] = (404, "Not Found", {})
    server.fail[f"{ISSUES}/2"] = (404, "Not Found", {})
    refused(server, lambda: make(server).set_parent(1, 3), "missing")


def test_a_root_without_a_parent_still_ends_the_ascent():
    server = graph(1, 2, 3)
    server.subs[3] = [2]                        # 2 has no parent: a 404 of /parent on an issue that reads
    make(server).set_parent(1, 2)
    assert server.subs[2] == [1]


# ---- a failed write is read back and reported, never replayed

def test_a_rejected_write_that_shows_in_the_read_back_is_partial():
    server = graph(1, 2)
    base = server.write

    def apply_then_reject(method, path, payload):
        base(method, path, payload)
        return 422, {}, b'{"message": "Validation Failed"}'
    server.write = apply_then_reject
    error = failure(lambda: make(server).block(2, 1))
    assert (error.write, server.blocked_by[1], len(server.sent)) == ("partial", [2], 1)


def test_a_rejected_block_that_the_read_back_does_not_show_is_unknown():
    server = graph(1, 2)
    server.write = lambda method, path, payload: (server.sent.append((method, path, payload))
                                                  or (422, {}, b'{"message": "Validation Failed"}'))
    error = failure(lambda: make(server).block(2, 1))
    assert (error.reason, error.write, len(server.sent)) == ("invalid", "unknown", 1)
    assert server.log[-1][0] == "GET" and f"{ISSUES}/1{DEPS}" in server.log[-1][1]


def test_a_rejected_block_whose_read_back_fails_is_unknown():
    server = graph(1, 2)
    def reject_then_break(method, path, payload):
        server.sent.append((method, path, payload))
        server.fail[f"{ISSUES}/1{DEPS}"] = (500, "Server Error", {})
        return 422, {}, b'{"message": "Validation Failed"}'
    server.write = reject_then_break
    error = failure(lambda: make(server).block(2, 1))
    assert (error.write, len(server.sent)) == ("unknown", 1)


# ---- partial rows are caught before the pages are deduplicated

def test_a_partial_row_on_a_later_page_that_repeats_an_earlier_row_is_refused():
    server = graph(1, 2, 3, 4)
    server.blocked_by[2] = [3, 4, {"number": 3, "repository_url": "https://api.github.com/repos/o/r"}]
    error = failure(lambda: make(server, issue_graph_page_size=2).block(2, 1))
    assert (error.write, server.sent) == ("none", [])


def test_a_row_repeated_across_pages_is_kept_once():
    server = graph(1, 2, 3, 4)
    server.blocked_by[2] = [3, 4, 3]
    make(server, issue_graph_page_size=2).block(2, 1)
    assert server.blocked_by[1] == [2]


# ---- the whole dependency list is judged

def test_block_refuses_when_the_blocked_issue_lists_a_blocker_of_another_repository():
    server = graph(1, 2)
    server.blocked_by[1] = [issue(9, repo="elsewhere/x")]
    refused(server, lambda: make(server).block(2, 1))


def test_block_refuses_when_the_blocked_issue_lists_a_pull_request():
    server = graph(1, 2).add(pull(7))
    server.blocked_by[1] = [7]
    refused(server, lambda: make(server).block(2, 1))
