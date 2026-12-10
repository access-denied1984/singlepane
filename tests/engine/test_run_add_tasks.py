"""`add tasks` (vataga/engine/run.py): each finding of a role's last verdict becomes one queued sub-task of the subject."""
from vataga import shipped
from types import SimpleNamespace

import pytest

from vataga.engine import guard, run, scheme
from vataga.engine.ports import Epic
from vataga.engine.scheme_flow import SchemeFlow

FLOW = SchemeFlow(scheme.parse("w", {"start": "walk", "nodes": {
    "walk": {"kind": "role", "role": "walker"}, "file": {"kind": "action", "do": "add tasks", "args": {"from": "walker"}}}}), None, False)


class Tracker:
    """The `ports.Tracker` methods the action uses. `fail`: `(method, nth call of it)` that raise, writing nothing; `lose`: the first create writes, then raises."""

    def __init__(self, fail=(), lose=False):
        self.statuses = {"queue": "Queue", "taken": "In progress", "done": "Done"}      # event -> the tracker's status name
        self.issues, self.parents, self.fail, self.lose, self.calls, self.closed = {}, {}, set(fail), lose, {}, []
        self.epics, self.closed_epics, self.edges, self.closed_tasks = {}, set(), {}, set()      # origin task -> its epic; epic ids closed; card -> blockers; closed origins

    def _call(self, method):
        nth = self.calls.get(method, 0)
        self.calls[method] = nth + 1
        if (method, nth) in self.fail:
            raise RuntimeError("HTTP 500")

    def find_marked(self, marker):
        self._call("find_marked")
        return [n for n, issue in self.issues.items() if marker in issue["body"]]

    def create_task(self, title, body, labels=()):
        self._call("create_task")
        number = 100 + len(self.issues)
        self.issues[number] = {"title": title, "body": body, "status": None, "state": "open", "labels": tuple(labels)}
        if self.lose:
            self.lose = False
            raise RuntimeError("the answer was lost")
        return number

    def attach(self, parent, child):
        self._call("attach")
        new = self.parents.get(child) != parent
        self.parents[child] = parent
        return new

    def epic_of(self, number):
        if number in self.parents:
            return str(self.parents[number])
        return self.epics.get(number)

    def epic(self, id):
        return SimpleNamespace(id=id, state="closed" if id in self.closed_epics else "open")

    def add_blocker(self, number, blocker):
        self._call("add_blocker")
        self.edges.setdefault(number, []).append(blocker)
        return True

    def blockers(self, number):
        return list(self.edges.get(number, []))

    def set_status(self, number, event):
        self._call("set_status")
        self.issues[number]["status"] = self.statuses[event]
        return True

    def task(self, number):
        if number not in self.issues:
            return SimpleNamespace(number=number, status=None, state="closed" if number in self.closed_tasks else "open")
        issue = self.issues[number]
        return SimpleNamespace(number=number, status=issue["status"], state=issue["state"])

    def close(self, number, reason):
        self.closed.append(number)

    close_epic = close


def verdict(*findings, step="walk"):
    return {"step": step, "result": "fail", "source": "role", "data": {"findings": list(findings)}}


def finding(title="the button does nothing", body="press it"):
    return {"title": title, "body": body, "scenario": "S", "step": "Then it opens"}


def ctx_for(tracker, *entries, subject=None):
    return SimpleNamespace(tracker=tracker, entries=list(entries), flow=FLOW, args={"from": "walker", "body_fields": ["body", "scenario", "step"]},
                           subject=subject or SimpleNamespace(number=9))


def add(ctx):
    done = run.run_add_tasks(ctx, "file")
    ctx.entries.append({"step": "file", "result": done.result, "data": done.data, "source": "engine"})      # as `record` journals it
    return done


def test_findings_become_subtasks_queued():
    tracker = Tracker()
    done = add(ctx_for(tracker, verdict(finding("a"), finding("b", "second"))))
    assert (done.result, done.data) == ("ok", {"tasks": [100, 101]})
    assert tracker.parents == {100: 9, 101: 9}
    assert [(i["title"], i["status"]) for i in tracker.issues.values()] == [("a", "Queue"), ("b", "Queue")]
    body = tracker.issues[101]["body"]
    assert body.startswith("<!-- vataga add-tasks 9 0 1 -->") and "second" in body and "Then it opens" in body


def test_the_registry_runs_it_with_the_args_of_the_node():
    tracker = Tracker()
    ctx = ctx_for(tracker, verdict(finding()))
    ctx.args = {}
    assert run.executor(ctx, "file").run(ctx, "file").result == "ok"
    assert run.ACTIONS["add tasks"].kind == "tracker" and run.ACTIONS["add tasks"].results == {"ok", "partial", "none"}


def test_the_status_event_is_an_argument():
    tracker = Tracker()
    ctx = ctx_for(tracker, verdict(finding()))
    ctx.args["status"] = "taken"
    assert add(ctx).result == "ok" and tracker.issues[100]["status"] == "In progress"


def test_only_the_last_verdict_of_the_role_is_read():
    tracker = Tracker()
    other = {"step": "review", "result": "no", "source": "role", "data": {"findings": [finding("not mine")]}}
    add(ctx_for(tracker, verdict(finding("old")), verdict(finding("new")), other))
    assert [i["title"] for i in tracker.issues.values()] == ["new"]


def test_marker_generation_same_across_partial_retries():
    tracker = Tracker(fail=[("attach", 0)])
    ctx = ctx_for(tracker, {"started": "walk"}, verdict(finding()))
    first = add(ctx)
    assert first.result == "partial" and first.data["tasks"] == [100] and first.data["failed"][0]["reason"] == "HTTP 500"
    assert add(ctx).result == "ok"
    assert list(tracker.issues) == [100] and "add-tasks 9 1 0 " in tracker.issues[100]["body"] and tracker.parents == {100: 9}


def test_lost_create_answer_finds_marked():
    tracker = Tracker(lose=True)
    ctx = ctx_for(tracker, verdict(finding()))
    assert add(ctx).result == "partial"
    done = add(ctx)
    assert (done.result, done.data) == ("ok", {"tasks": [100]}) and list(tracker.issues) == [100]
    assert tracker.parents == {100: 9} and tracker.issues[100]["status"] == "Queue"


def test_found_unattached_is_attached():
    tracker = Tracker()
    tracker.issues[55] = {"title": "t", "body": "<!-- vataga add-tasks 9 0 0 -->", "status": None, "state": "open"}
    assert add(ctx_for(tracker, verdict(finding()))).data == {"tasks": [55]}
    assert tracker.parents == {55: 9} and list(tracker.issues) == [55]


@pytest.mark.parametrize("round_between", [False, True])
def test_same_title_previous_round_closed_not_reused(round_between):
    tracker = Tracker()
    ctx = ctx_for(tracker, verdict(finding()))
    add(ctx)
    tracker.issues[100]["state"] = "closed"
    ctx.entries = ctx.entries + [verdict(finding())] if round_between else [{"started": "walk"}, verdict(finding())]
    assert add(ctx).data == {"tasks": [101]} and tracker.issues[101]["status"] == "Queue"


def test_new_round_new_marker_no_reuse_of_closed():
    tracker = Tracker()
    ctx = ctx_for(tracker, verdict(finding()))
    add(ctx)
    tracker.issues[100]["state"] = "closed"
    ctx.entries.append(verdict(finding()))
    add(ctx)
    assert "add-tasks 9 0 0 " in tracker.issues[100]["body"] and "add-tasks 9 2 0 " in tracker.issues[101]["body"]


def test_subject_not_closed():
    tracker = Tracker()
    add(ctx_for(tracker, verdict(finding())))
    assert tracker.closed == []


def test_an_epic_gets_the_subtasks():
    tracker = Tracker()
    assert add(ctx_for(tracker, verdict(finding()), subject=Epic("20", "e", "open", "queue"))).result == "ok"
    assert tracker.parents == {100: 20} and tracker.closed == []


@pytest.mark.parametrize("entries", [[], [verdict()], [{"step": "walk", "result": "pass", "source": "role"}],
                                     [verdict(finding()), {"step": "walk", "result": "pass", "source": "role", "data": {}}]])
def test_no_findings_none(entries):
    tracker = Tracker()
    assert add(ctx_for(tracker, *entries)).result == "none" and tracker.issues == {} and tracker.calls == {}


def test_no_role_named_is_aborted():
    ctx = ctx_for(Tracker(), verdict(finding()))
    ctx.args = {}
    assert isinstance(run.run_add_tasks(ctx, "file"), run.Aborted)


def test_a_finding_without_a_title_is_not_dropped():
    tracker = Tracker()
    add(ctx_for(tracker, verdict({"body": "it crashes\nalways"}, "a plain line")))
    assert [i["title"] for i in tracker.issues.values()] == ["it crashes", "a plain line"]


def test_failed_status_partial_then_completed():
    tracker = Tracker(fail=[("set_status", 0)])
    ctx = ctx_for(tracker, verdict(finding("a"), finding("b")))
    first = add(ctx)
    assert first.result == "partial" and first.data["tasks"] == [100, 101] and len(first.data["failed"]) == 1
    assert tracker.issues[101]["status"] == "Queue"      # the others still go
    assert add(ctx).result == "ok" and list(tracker.issues) == [100, 101] and tracker.issues[100]["status"] == "Queue"


@pytest.mark.parametrize("method", ["find_marked", "create_task"])
def test_a_failed_read_or_create_leaves_the_others(method):
    tracker = Tracker(fail=[(method, 0)])
    ctx = ctx_for(tracker, verdict(finding("a"), finding("b")))
    first = add(ctx)
    assert first.result == "partial" and [i["title"] for i in tracker.issues.values()] == ["b"]
    assert add(ctx).result == "ok" and sorted(i["title"] for i in tracker.issues.values()) == ["a", "b"]


@pytest.mark.parametrize("method, answer", [("epic_of", None), ("task", SimpleNamespace(status=None, state="open"))])
def test_a_write_not_read_back_is_partial(monkeypatch, method, answer):
    tracker = Tracker()
    monkeypatch.setattr(tracker, method, lambda number: answer)
    done = add(ctx_for(tracker, verdict(finding())))
    assert done.result == "partial" and "read back" in done.data["failed"][0]["reason"]


@pytest.mark.parametrize("state, status", [("closed", None), ("open", "In progress"), ("open", "Done")])
def test_a_retry_leaves_a_task_that_has_moved_on(state, status):
    tracker = Tracker(fail=[("set_status", 1)])
    ctx = ctx_for(tracker, verdict(finding("a"), finding("b")))
    assert add(ctx).result == "partial"
    tracker.issues[100].update(state=state, status=status)
    assert add(ctx).result == "ok" and tracker.issues[100]["status"] == status


def test_guard_refuses_forbidden_word_in_finding():
    tracker = Tracker()
    guarded = guard.Tracker(tracker, guard.Guard(lambda: ["zebra"]))
    with pytest.raises(guard.Forbidden):
        run.run_add_tasks(ctx_for(guarded, verdict(finding(body="a Zebra here"))), "file")
    assert tracker.issues == {}


def test_an_epic_with_a_string_id_gets_the_subtasks():
    tracker = Tracker()
    epic = Epic("E-7", "e", "open", "queue")
    done = add(ctx_for(tracker, verdict(finding()), subject=epic))
    assert done.result == "ok" and tracker.parents == {100: "E-7"} and "add-tasks E-7 0 0 " in tracker.issues[100]["body"]
    assert add(ctx_for(tracker, verdict(finding()), subject=epic)).data == {"tasks": [100]} and list(tracker.issues) == [100]


def test_parent_none_leaves_the_task_standing_alone():
    tracker = Tracker()
    ctx = ctx_for(tracker, verdict(finding()))
    ctx.args["parent"] = "none"
    done = add(ctx)
    assert (done.result, done.data) == ("ok", {"tasks": [100]}) and tracker.parents == {} and tracker.issues[100]["status"] == "Queue"
    assert "attach" not in tracker.calls and tracker.epic_of(100) is None     # no member of the epic: the members the `qa: tasks gate` waits for do not include it


def test_an_unknown_parent_is_aborted():
    ctx = ctx_for(Tracker(), verdict(finding()))
    ctx.args["parent"] = "sibling"
    assert isinstance(run.run_add_tasks(ctx, "file"), run.Aborted)


def test_labels_are_given_to_the_new_task():
    tracker = Tracker()
    ctx = ctx_for(tracker, verdict(finding()))
    ctx.args["labels"] = ["bug", "found-by-qa"]
    add(ctx)
    assert tracker.issues[100]["labels"] == ("bug", "found-by-qa")


def test_body_fields_name_the_finding_fields_of_the_body():
    tracker = Tracker()
    ctx = ctx_for(tracker, verdict({"title": "t", "body": "text", "file": "a.py", "scenario": "S"}))
    ctx.args["body_fields"] = ["body", "file"]
    add(ctx)
    assert tracker.issues[100]["body"].endswith("\n\ntext\n\nFile: a.py")


def test_the_shipped_default_is_the_body_alone():
    tracker = Tracker()
    ctx = ctx_for(tracker, verdict(finding()))
    del ctx.args["body_fields"]
    add(ctx)
    assert tracker.issues[100]["body"].endswith("\n\npress it")


@pytest.mark.parametrize("workflow", ["epic", "epic local", "epic close"])
def test_the_qa_node_of_every_epic_workflow_lists_scenario_and_step(workflow):
    from vataga.engine import settings
    node = settings.load(None, machine_text="", shipped=shipped.DIR).scheme(None, workflow).nodes["add tasks"]
    assert node.args["body_fields"] == ["body", "scenario", "step"]


@pytest.mark.parametrize("key, value", [("body_fields", "scenario"), ("labels", "bug"), ("labels", [1])])
def test_body_fields_and_labels_must_be_lists_of_strings(key, value):
    tracker = Tracker()
    ctx = ctx_for(tracker, verdict(finding()))
    ctx.args[key] = value
    assert isinstance(run.run_add_tasks(ctx, "file"), run.Aborted) and 100 not in tracker.issues


# ---- a reference that is no task (a remainder): no subject, the origin task in the facts

def remainder_ctx(tracker, *entries, origin=7, **args):
    ctx = ctx_for(tracker, *entries)
    ctx.subject = None
    ctx.ref = SimpleNamespace(name=lambda: "remainder-abc")
    ctx.facts = SimpleNamespace(origin=origin, task=None)
    ctx.args = {"from": "walker", "parent": "none", **args}
    return ctx


def test_without_a_subject_the_marker_is_the_reference_name():
    tracker = Tracker()
    assert add(remainder_ctx(tracker, verdict(finding()))).result == "ok"
    assert "<!-- vataga add-tasks remainder-abc 0 0 -->" in tracker.issues[100]["body"]


def test_parent_subject_without_a_subject_aborts():
    ctx = remainder_ctx(Tracker(), verdict(finding()), parent="subject")
    done = run.run_add_tasks(ctx, "file")
    assert isinstance(done, run.Aborted) and "parent = subject" in str(done)


def test_parent_epic_attaches_to_the_origin_tasks_epic():
    tracker = Tracker()
    tracker.epics[7] = "E1"
    done = add(remainder_ctx(tracker, verdict(finding()), parent="epic"))
    assert (done.result, done.data) == ("ok", {"tasks": [100]}) and tracker.parents == {100: "E1"}


def test_parent_epic_with_no_or_a_closed_epic_makes_the_card_standalone():
    for epic, closed in ((None, False), ("E1", True)):
        tracker = Tracker()
        if epic:
            tracker.epics[7] = epic
        if closed:
            tracker.closed_epics.add(epic)
        done = add(remainder_ctx(tracker, verdict(finding()), parent="epic"))
        assert done.result == "ok" and "attach" not in tracker.calls and list(tracker.issues) == [100]


def test_the_epic_the_facts_recorded_is_read_before_the_tracker():
    tracker = Tracker()
    ctx = remainder_ctx(tracker, verdict(finding()), parent="epic")
    ctx.facts.origin_epic = "E9"
    assert add(ctx).result == "ok" and tracker.parents == {100: "E9"}


def test_blocked_by_source_adds_the_origin_as_blocker_once():
    tracker = Tracker()
    ctx = remainder_ctx(tracker, verdict(finding()), blocked_by="source")
    assert add(ctx).result == "ok"
    assert add(ctx).result == "ok" and list(tracker.issues) == [100]
    assert tracker.edges == {100: [7]} and tracker.calls["add_blocker"] == 1


def test_a_closed_origin_counts_as_a_written_blocker():
    tracker = Tracker()
    tracker.closed_tasks.add(7)
    assert add(remainder_ctx(tracker, verdict(finding()), blocked_by="source")).result == "ok" and tracker.edges == {}


def test_blocked_by_source_without_origin_aborts():
    done = run.run_add_tasks(remainder_ctx(Tracker(), verdict(finding()), origin=None, blocked_by="source"), "file")
    assert isinstance(done, run.Aborted) and "blocked_by" in str(done)


def test_blocked_by_epic_adds_the_origin_epic_as_blocker():
    tracker = Tracker()
    tracker.epics[7] = "E1"
    assert add(remainder_ctx(tracker, verdict(finding()), blocked_by="epic")).result == "ok" and tracker.edges == {100: ["E1"]}


def test_blocked_by_epic_without_an_epic_aborts():
    done = run.run_add_tasks(remainder_ctx(Tracker(), verdict(finding()), blocked_by="epic"), "file")
    assert isinstance(done, run.Aborted) and "blocked_by" in str(done)


def test_a_blocker_that_is_not_read_back_is_partial(monkeypatch):
    tracker = Tracker()
    monkeypatch.setattr(tracker, "blockers", lambda number: [])
    done = add(remainder_ctx(tracker, verdict(finding()), blocked_by="source"))
    assert done.result == "partial" and "read back" in done.data["failed"][0]["reason"]


def test_an_unknown_blocked_by_is_aborted():
    assert isinstance(run.run_add_tasks(remainder_ctx(Tracker(), verdict(finding()), blocked_by="all"), "file"), run.Aborted)


def test_field_reads_another_key():
    tracker = Tracker()
    entry = {"step": "walk", "result": "split", "source": "role", "data": {"tasks": [finding("from tasks")], "findings": [finding("not this")]}}
    assert add(remainder_ctx(tracker, entry, field="tasks")).result == "ok"
    assert [i["title"] for i in tracker.issues.values()] == ["from tasks"]


def test_a_task_reference_is_unchanged_by_the_new_arguments():
    tracker = Tracker()
    assert add(ctx_for(tracker, verdict(finding()))).result == "ok" and tracker.parents == {100: 9} and tracker.edges == {}


def test_placed_by_ends_the_body_with_the_outcome_and_reason_of_a_role():
    tracker = Tracker()
    chose = {"step": "choose", "result": "investigate", "source": "role", "data": {"outcome": "standalone after epic", "reason": "it overlaps the epic"}}
    ctx = remainder_ctx(tracker, verdict(finding()), chose)
    ctx.flow = SchemeFlow(scheme.parse("w", {"start": "walk", "nodes": {"walk": {"kind": "role", "role": "walker"}, "choose": {"kind": "role", "role": "chooser"}}}), None, False)
    ctx.args["placed_by"] = "chooser"
    assert add(ctx).result == "ok"
    assert tracker.issues[100]["body"].endswith("press it\n\nPlaced by chooser: standalone after epic. Why: it overlaps the epic")


def test_placed_by_a_role_that_said_neither_adds_nothing():
    tracker = Tracker()
    ctx = remainder_ctx(tracker, verdict(finding()))
    ctx.args["placed_by"] = "walker"
    assert add(ctx).result == "ok" and tracker.issues[100]["body"].endswith("press it")
