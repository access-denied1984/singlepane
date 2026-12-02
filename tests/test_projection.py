"""Delivery events projected onto the status of a GitHub issue (core/projection.py), over `fakes/github_server.py`.

The issue's own status stays the only status: the projection keeps the latest intent per issue, asks
`approvals.tracker_move` before every write, and writes through the existing client."""
import json

import pytest

from fakes.github_server import Server, issue
from singlepane.adapters.github import issues_client
from singlepane.core import kanban_run, projection
from singlepane.settings import config

EVENTS = {"started": "working", "fix": "working", "published": "review", "pr_open": "review", "merged": "done"}
ISSUES = "/repos/o/r/issues"
RUN = {"id": "SP-7", "number": 7, "ref": "SP-7", "pr": "https://github.com/o/r/pull/50", "target": "master"}


def project(**settings):
    base = dict(name="p", repo="/nowhere", key="SP", tracker="github", delivery="pr", statuses=dict(EVENTS))
    return config.Project(**{**base, **settings})


def world(tmp_path, labels=("status/ready",), **settings):
    server = Server().add(issue(7, labels=labels, assignees=("Me",)))
    server.extra_labels |= {"status/working", "status/review", "status/done"}
    proj = project(**settings)
    return server, proj, issues_client.GitHubIssues(proj, "o/r", lambda: "test-token", server), tmp_path / "state"


def go(project_, action, subject, **question):
    return "go"


class Asked:
    """A gate that answers per subject (default `wait`) and records what it was asked."""

    def __init__(self, **answers):
        self.answers, self.asked = answers, []

    def __call__(self, project_, action, subject, **question):
        assert action == "tracker_move"
        self.asked.append(subject)
        return next((v for key, v in self.answers.items() if subject.endswith(key)), "wait")


def project_event(proj, state, tracker, event, gate=go, run=RUN, **more):
    record = projection.propose(proj, state, run, event, **more)
    return projection.process(proj, state, tracker, run["number"], gate) if record else None


def labels(server):
    return sorted(label["name"] for label in server.issues[7]["labels"])


def writes(server):
    return [(method, path) for method, path, _ in server.sent]


# ---- the map

def test_each_event_writes_its_mapped_status_and_never_an_assignment(tmp_path):
    server, proj, tracker, state = world(tmp_path)
    for event, want in (("started", "status/working"), ("pr_open", "status/review"), ("fix", "status/working"),
                        ("published", "status/review")):
        assert project_event(proj, state, tracker, event, head="abc123456789") == "done"
        assert labels(server) == [want]
    assert all("assignees" not in (payload or {}) for _, _, payload in server.sent)
    assert [a["login"] for a in server.issues[7]["assignees"]] == ["Me"]


def test_an_event_the_project_does_not_map_moves_nothing_and_leaves_no_record(tmp_path):
    server, proj, tracker, state = world(tmp_path, statuses={"started": "working", "pr_open": "review", "merged": "done"})
    for event in ("started", "fix", "pr_open", "published"):
        project_event(proj, state, tracker, event)
    assert [p for m, p in writes(server)] == [f"{ISSUES}/7/labels"] * 2          # started, pr_open: no third and no fourth move
    assert project_event(project(statuses={}), state, tracker, "started") is None
    assert len(server.sent) == 2


def test_a_project_of_another_tracker_is_not_projected(tmp_path):
    assert projection.applies(project(tracker="forgejo")) is False
    assert projection.applies(project()) is True


# ---- the gate

def test_ask_without_an_answer_writes_nothing_and_keeps_the_projection_pending(tmp_path):
    server, proj, tracker, state = world(tmp_path)
    gate = Asked()
    assert project_event(proj, state, tracker, "started", gate, head=None) == "pending"
    assert server.sent == [] and labels(server) == ["status/ready"]
    assert gate.asked == ["p/SP-7/started@-"]


def test_the_question_is_tied_to_project_run_event_and_verified_head(tmp_path):
    _, proj, tracker, state = world(tmp_path)
    gate = Asked()
    project_event(proj, state, tracker, "pr_open", gate, head="0123456789abcdef")
    assert gate.asked == ["p/SP-7/pr_open@0123456789ab"]


def test_a_yes_found_by_the_next_pass_writes_once(tmp_path):
    server, proj, tracker, state = world(tmp_path)
    project_event(proj, state, tracker, "started", Asked())
    assert projection.resume(proj, state, tracker, Asked(**{"started@-": "go"})) == ["done"]
    assert labels(server) == ["status/working"] and len(server.sent) == 1
    assert projection.resume(proj, state, tracker, Asked(**{"started@-": "go"})) == []      # nothing left to do
    assert len(server.sent) == 1


def test_a_refused_closing_move_writes_nothing_and_stays_refused(tmp_path):
    server, proj, tracker, state = world(tmp_path, labels=("status/review",))
    assert project_event(proj, state, tracker, "merged", Asked(**{"merged@abc": "stop"}), head="abc", verified=True) \
        == "refused"
    assert server.sent == [] and server.issues[7]["state"] == "open" and labels(server) == ["status/review"]
    assert projection.resume(proj, state, tracker, go) == []          # a No is not asked again nor retried
    assert server.sent == []


def test_an_approval_that_arrives_after_a_later_event_cannot_regress_the_issue(tmp_path):
    server, proj, tracker, state = world(tmp_path)
    project_event(proj, state, tracker, "started", Asked())                       # waits
    project_event(proj, state, tracker, "pr_open", Asked(), head="abc")           # a newer event: waits too
    late = Asked(**{"started@-": "go"})                                           # the owner answers the old one
    assert projection.resume(proj, state, tracker, late) == ["pending"]
    assert server.sent == [] and late.asked == ["p/SP-7/pr_open@abc"]             # the old question is not even asked
    assert projection.resume(proj, state, tracker, Asked(**{"pr_open@abc": "go"})) == ["done"]
    assert labels(server) == ["status/review"] and len(server.sent) == 1          # never `working`


def test_a_newer_event_replaces_the_stored_projection_of_the_issue(tmp_path):
    _, proj, _, state = world(tmp_path)
    projection.propose(proj, state, RUN, "started")
    projection.propose(proj, state, RUN, "pr_open", head="abc")
    files = list((state / "projections").glob("*.json"))
    assert [f.name for f in files] == ["7.json"]
    stored = json.loads(files[0].read_text())
    assert (stored["event"], stored["seq"], stored["state"]) == ("pr_open", 2, "pending")


def test_without_a_gate_nothing_is_written(tmp_path):
    server, proj, tracker, state = world(tmp_path)
    projection.propose(proj, state, RUN, "started")
    assert projection.process(proj, state, tracker, 7, None) == "pending"
    assert server.sent == []


# ---- the read before a write

def test_a_late_non_closing_move_does_not_reopen_a_closed_issue(tmp_path):
    server, proj, tracker, state = world(tmp_path)
    server.issues[7].update(state="closed", state_reason="completed")
    assert project_event(proj, state, tracker, "pr_open") == "skipped"
    assert server.sent == []


def test_a_retry_reads_the_issue_first_and_does_not_repeat_a_write_that_took_effect(tmp_path):
    server, proj, tracker, state = world(tmp_path)
    real = server.write

    def dropped(method, path, payload):
        real(method, path, payload)                      # applied, but the answer never arrives and the read differs
        raise OSError("connection dropped")
    server.write = dropped
    server.lose.clear()
    assert project_event(proj, state, tracker, "started") == "done"      # the read-back shows it: nothing is pending
    server.write = real
    server.issues[7]["labels"] = [{"name": "status/ready"}]
    server.sent.clear()
    server.log.clear()

    def refuse(method, path, payload):
        raise OSError("down")
    server.write = refuse
    assert project_event(proj, state, tracker, "pr_open") == "pending"
    stored = json.loads((state / "projections" / "7.json").read_text())
    assert stored["attempts"] == 1 and "OSError" not in stored["diagnostic"] and stored["diagnostic"]
    server.write = real
    server.log.clear()
    server.issues[7]["labels"] = [{"name": "status/review"}]      # somebody moved it meanwhile
    assert projection.resume(proj, state, tracker, go) == ["done"]
    assert server.sent == []
    assert ("GET", f"https://api.github.com{ISSUES}/7") in server.log


# ---- the closing move

def test_a_merge_that_is_not_verified_closes_nothing(tmp_path):
    server, proj, tracker, state = world(tmp_path, labels=("status/review",))
    assert project_event(proj, state, tracker, "merged", head="abc") == "skipped"
    assert server.sent == [] and server.issues[7]["state"] == "open"


def test_labels_mode_writes_the_label_then_closes_as_two_checked_writes(tmp_path):
    server, proj, tracker, state = world(tmp_path, labels=("status/review",))
    assert project_event(proj, state, tracker, "merged", head="abc", verified=True) == "done"
    assert writes(server) == [("PUT", f"{ISSUES}/7/labels"), ("PATCH", f"{ISSUES}/7")]
    assert server.issues[7]["state"] == "closed" and server.issues[7]["state_reason"] == "completed"
    assert labels(server) == ["status/done"]


NATIVE = dict(issue_status_mode="native", issue_statuses={"ready": "Todo", "working": "In Progress",
                                                          "review": "In Review", "done": "Done"})


def test_native_mode_selects_the_terminal_status_once_and_github_closes(tmp_path):
    server, proj, tracker, state = world(tmp_path, labels=(), **NATIVE)
    server.statuses[7] = "In Review"
    assert project_event(proj, state, tracker, "merged", head="abc", verified=True) == "done"
    assert server.mutated == ["setIssueStatus"] and server.sent == []         # no second close write
    assert (server.issues[7]["state"], server.issues[7]["state_reason"]) == ("closed", "completed")


def test_a_status_written_but_a_close_that_times_out_stays_pending_with_a_diagnostic(tmp_path):
    server, proj, tracker, state = world(tmp_path, labels=("status/review",))
    real = server.write

    def timeout_on_close(method, path, payload):
        if method == "PATCH":
            raise OSError("timed out")
        return real(method, path, payload)
    server.write = timeout_on_close
    assert project_event(proj, state, tracker, "merged", head="abc", verified=True) == "pending"
    stored = json.loads((state / "projections" / "7.json").read_text())
    assert labels(server) == ["status/done"] and server.issues[7]["state"] == "open"
    assert stored["state"] == "pending" and stored["attempts"] == 1 and "close" in stored["diagnostic"]
    server.write = real
    server.sent.clear()
    assert projection.resume(proj, state, tracker, go) == ["done"]
    assert writes(server) == [("PATCH", f"{ISSUES}/7")]                      # the label is not written again
    assert server.issues[7]["state"] == "closed"


# ---- the sweep: which merge closes

class Tracked:
    def __init__(self, tracker):
        self.tracker, self.moves = tracker, []


def sweep(tmp_path, proj, tracker, info, gate=go, latest="master", **more):
    state = tmp_path / "state"
    run = {**RUN, "phase": "PR_OPEN", "pushed": "abc", "title": "t", "reviewers": [], "tasks": [], "worker": "w",
           "reviewer": "r", "branch": "feat/sp-7", **more}
    kanban_run.save(state, run)
    return kanban_run.sweep([proj], lambda repo: state, lambda p: tracker, lambda *a, **k: None,
                            pr_view=lambda repo, url: info, gate=gate, latest_release=lambda p: latest)


def test_an_intermediate_stacked_merge_does_not_close_the_issue(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    sweep(tmp_path, proj, tracker, {"state": "MERGED", "number": 50, "baseRefName": "feat/sp-6", "headRefOid": "abc"})
    assert server.sent == [] and server.issues[7]["state"] == "open"


def test_the_exact_pr_merged_to_the_target_closes_the_issue(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    sweep(tmp_path, proj, tracker, {"state": "MERGED", "number": 50, "baseRefName": "master", "headRefOid": "abc"})
    assert server.issues[7]["state"] == "closed" and labels(server) == ["status/done"]


def test_a_merge_of_another_pr_closes_nothing(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    sweep(tmp_path, proj, tracker, {"state": "MERGED", "number": 51, "baseRefName": "master"})
    assert server.sent == []


def test_a_failed_closing_move_is_retried_by_the_next_sweep(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    real = server.write
    server.write = lambda *a: (_ for _ in ()).throw(OSError("down"))
    info = {"state": "MERGED", "number": 50, "baseRefName": "master", "headRefOid": "abc"}
    sweep(tmp_path, proj, tracker, info)
    assert server.issues[7]["state"] == "open"
    server.write = real
    kanban_run.sweep([proj], lambda repo: tmp_path / "state", lambda p: tracker, lambda *a, **k: None,
                     pr_view=lambda repo, url: info, gate=go, latest_release=lambda p: "master")
    assert server.issues[7]["state"] == "closed"


# ---- the existing path

def test_move_of_a_forgejo_project_still_writes_at_once_without_a_projection(tmp_path):
    class Plain:
        moves = []

        def set_status(self, number, slug):
            self.moves.append((number, slug))
    plain = Plain()
    kanban_run.move(project(tracker="forgejo"), plain, RUN, "started")
    assert plain.moves == [(7, "working")] and not (tmp_path / "state").exists()


def test_move_of_a_github_project_without_a_gate_leaves_the_write_for_the_sweep(tmp_path):
    server, proj, tracker, state = world(tmp_path)
    kanban_run.move(proj, tracker, RUN, "started", state_dir=state)
    assert server.sent == [] and (state / "projections" / "7.json").exists()
    kanban_run.move(proj, tracker, RUN, "started", state_dir=state, gate=go)
    assert labels(server) == ["status/working"]


# ---- the PR text

def test_the_pr_mentions_the_issue_by_number_and_no_closing_keyword_survives():
    body = kanban_run.pr_body("SP-7", "https://github.com/o/r/issues/7", "Fixes #7 and closes o/r#7.\nResolved #8 too",
                              None, None, number=7)
    assert "Issue #7" in body
    for word in ("Fixes #", "closes o/r#", "Resolved #"):
        assert word.lower() not in body.lower()
    assert "#8" in body


def test_the_pr_text_of_another_tracker_is_unchanged():
    assert kanban_run.pr_body("NT-7", "https://x/7", "Fixes #7", None, None) \
        == "[NT-7](https://x/7)\n\nFixes #7\n\n- No project check is configured."


# ---- review findings: what the merge, the head and the issue of the run are

def test_a_fix_run_of_a_stacked_pr_closes_nothing_when_its_pr_lands_in_the_parent_branch(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    fix = dict(kind="fix", target="feat/sp-6", final_target="master")          # the PR's base is the parent's branch
    sweep(tmp_path, proj, tracker, {"state": "MERGED", "number": 50, "baseRefName": "feat/sp-6", "headRefOid": "abc"},
          **fix)
    assert server.sent == [] and server.issues[7]["state"] == "open"


def test_a_fix_run_closes_when_its_pr_lands_in_the_final_target(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    sweep(tmp_path, proj, tracker, {"state": "MERGED", "number": 50, "baseRefName": "master", "headRefOid": "abc"},
          kind="fix", target="feat/sp-6", final_target="master")
    assert server.issues[7]["state"] == "closed"


def test_a_fix_run_with_no_known_final_target_closes_nothing(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    sweep(tmp_path, proj, tracker, {"state": "MERGED", "number": 50, "baseRefName": "feat/sp-6", "headRefOid": "abc"},
          kind="fix", target="feat/sp-6")
    assert server.sent == []


def test_the_closing_question_is_tied_to_the_head_the_merged_pr_has_not_the_one_last_published(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    gate = Asked()
    sweep(tmp_path, proj, tracker, {"state": "MERGED", "number": 50, "baseRefName": "master",
                                    "headRefOid": "def456789abc0"}, gate=gate)       # pushed was "abc"
    assert gate.asked == ["p/SP-7/merged@def456789abc"]


def test_a_merge_whose_head_is_not_read_closes_nothing(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    info = {"state": "MERGED", "number": 50, "baseRefName": "master"}
    sweep(tmp_path, proj, tracker, info)
    state = tmp_path / "state"
    assert server.sent == [] and not (state / "projections").exists()
    assert kanban_run.load(state, "SP-7")["phase"] == "PR_OPEN"             # still re-read by the next sweep
    info["headRefOid"] = "abc"
    kanban_run.sweep([proj], lambda repo: state, lambda p: tracker, lambda *a, **k: None,
                     pr_view=lambda repo, url: info, gate=go, latest_release=lambda p: "master")
    assert server.issues[7]["state"] == "closed"
    assert kanban_run.load(state, "SP-7")["phase"] == "MERGED"


def test_a_merge_into_another_branch_without_a_head_still_ends_the_run(tmp_path):
    server, proj, tracker, _ = world(tmp_path, labels=("status/review",))
    sweep(tmp_path, proj, tracker, {"state": "MERGED", "number": 50, "baseRefName": "feat/sp-6"})
    assert server.sent == [] and kanban_run.load(tmp_path / "state", "SP-7")["phase"] == "MERGED"


def test_the_closing_rewrite_needs_no_issue_number():
    body = kanban_run.pr_body("PR-9", None, "Fixes https://github.com/o/r/issues/7", None, None, github=True)
    assert "Fixes" not in body and "Refs https://github.com/o/r/issues/7" in body and "Issue #" not in body


def test_a_run_without_a_reliable_issue_number_is_not_projected(tmp_path):
    server, proj, tracker, state = world(tmp_path, labels=("status/review",))
    run = {"id": "SP-pr50", "kind": "fix", "ref": "PR-7", "pr": "https://github.com/o/r/pull/50"}   # ref fell back to PR-N
    kanban_run.move(proj, tracker, run, "fix", state_dir=state, gate=go)
    sweep(tmp_path, proj, tracker, {"state": "MERGED", "number": 50, "baseRefName": "master", "headRefOid": "abc"},
          id="SP-pr50", kind="fix", ref="PR-7", number=None, final_target="master")
    assert server.sent == [] and not (state / "projections").exists()


def test_a_save_that_fails_between_the_merge_and_the_projection_is_found_again(tmp_path, monkeypatch):
    server, proj, tracker, state = world(tmp_path, labels=("status/review",))
    info = {"state": "MERGED", "number": 50, "baseRefName": "master", "headRefOid": "abc"}
    real = projection.save

    def broken(*args):
        raise OSError("disk full")
    monkeypatch.setattr(projection, "save", broken)
    sweep(tmp_path, proj, tracker, info)
    assert kanban_run.load(state, "SP-7")["phase"] == "PR_OPEN"      # the run was not marked merged without a projection
    assert server.sent == [] and server.issues[7]["state"] == "open"
    monkeypatch.setattr(projection, "save", real)
    kanban_run.sweep([proj], lambda repo: state, lambda p: tracker, lambda *a, **k: None,
                     pr_view=lambda repo, url: info, gate=go, latest_release=lambda p: "master")
    assert server.issues[7]["state"] == "closed"


def test_a_closed_issue_with_no_reason_does_not_confirm_a_closing_projection(tmp_path):
    server, proj, tracker, state = world(tmp_path, labels=("status/done",))
    server.issues[7].update(state="closed", state_reason=None)
    assert project_event(proj, state, tracker, "merged", head="abc", verified=True) == "pending"
    stored = json.loads((state / "projections" / "7.json").read_text())
    assert stored["attempts"] == 1 and "completed" in stored["diagnostic"]


def test_an_issue_closed_as_not_planned_is_not_confirmed_either(tmp_path):
    server, proj, tracker, state = world(tmp_path, labels=("status/review",))
    server.issues[7].update(state="closed", state_reason="not_planned")
    assert project_event(proj, state, tracker, "merged", head="abc", verified=True) == "skipped"
    assert server.sent == []


def test_an_issue_closed_as_completed_confirms_the_closing_projection(tmp_path):
    server, proj, tracker, state = world(tmp_path, labels=("status/done",))
    server.issues[7].update(state="closed", state_reason="completed")
    assert project_event(proj, state, tracker, "merged", head="abc", verified=True) == "done"
    assert server.sent == []


@pytest.mark.parametrize("text", [
    "Fixes https://github.com/o/r/issues/7", "closes: https://github.com/o/r/issues/7", "Resolved o/r#7",
    "fix GH-7", "Close #7", "RESOLVES   #7"])
def test_every_closing_form_of_github_is_taken_out_of_the_pr_text(text):
    body = kanban_run.pr_body("SP-7", None, text, None, None, number=7)
    assert body.lower().startswith("[sp-7]\nissue #7")
    assert not projection.CLOSING.search(body), body
    assert "Refs" in body


def test_a_plain_mention_and_a_pull_request_url_are_left_alone():
    assert projection.mention("See #7, o/r#8 and https://github.com/o/r/pull/9; fixed point") \
        == "See #7, o/r#8 and https://github.com/o/r/pull/9; fixed point"
