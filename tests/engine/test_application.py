"""The application layer (singlepane/engine/application.py): each function answers what the API handler answers for the same input.

A call that writes runs on two equal fake worlds, one through the handler and one through the function; their journals are compared.
"""
import json
from types import SimpleNamespace

import pytest

from singlepane import cli
from singlepane.engine import api, application, daemon, inbox, run
from singlepane.engine.journal import Journal
from tests.product.world import REF1, REPOSITORY, build, go

REFERENCE = f"{REPOSITORY}#1"
QUESTION = {"question": "who?", "options": [{"id": "retry", "label": "Retry it by hand"}, {"id": "other", "label": "Another way"}]}
ASKING = {("worker", 1): ("ask_owner", QUESTION)}
SPLITTING = {("worker", 1): ("split", {"tasks": ["part"]}),
             ("architect", 1): ("split", {"tasks": [{"title": "part", "body": "b", "result": "r"}, {"title": "part 2", "body": "b", "result": "r"}]})}


def serve(folder, verdicts=None, until=None, started=True):
    """The context of a daemon over a fake world in `folder`, task 1 stepped until `until` (or until it waits or asks)."""
    folder.mkdir(exist_ok=True)
    world, engine = build(folder, verdicts)
    (folder / "machine.toml").write_text("")
    (folder / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.{REPOSITORY}]\nengine = "new"\ntracker = "github:a/b"\n')
    found = daemon.Daemon(folder / "machine.toml", state=folder / "state", connect=lambda loaded, name: engine, log=lambda text: None)
    found.poll()
    if started:
        go(engine, 1, until)
    return SimpleNamespace(daemon=found, loaded=found.loaded, engine=engine, folder=folder)


def call(ctx, method, path, query=None, body=None):
    return api.ROUTES[(method, path)](ctx, query or {}, {}, json.dumps(body).encode() if body is not None else b"")


def recorded(ctx, number=1):
    """The journal of a task without what differs between two equal worlds: times, run handles and the folder."""
    entries = Journal(REPOSITORY, number, ctx.folder / "state").read()
    kept = [{key: value for key, value in entry.items() if key not in ("at", "handle")} for entry in entries]
    return json.loads(json.dumps(kept).replace(str(ctx.folder), "<folder>"))


def qid(ctx):
    return inbox.qid_of(REFERENCE, Journal(REPOSITORY, 1, ctx.folder / "state").read())


def pair(tmp_path, **kw):
    return serve(tmp_path / "api", **kw), serve(tmp_path / "app", **kw)


def test_list_tasks_equals_api(tmp_path):
    ctx = serve(tmp_path / "w")
    Journal(REPOSITORY, 2, ctx.folder / "state").append({"step": "merge", "result": "ok", "data": {"pr": 2, "pr_url": "https://pr"}})
    status, expected = call(ctx, "GET", "/api/tasks")
    assert status == 200 and application.list_tasks(ctx) == expected
    done = daemon.done_rows(ctx.loaded, ctx.daemon.state, ctx.daemon.facts(), daemon.week_start())
    assert [row.reference for row in done] == [f"{REPOSITORY}#2"]
    assert f"{REPOSITORY}#2" in json.dumps(expected) and len(expected) > len(done)


def test_show_queue_equals_api(tmp_path):
    ctx = serve(tmp_path / "w")
    status, expected = call(ctx, "GET", "/api/queue")
    assert status == 200 and expected["order"] and application.show_queue(ctx) == expected


def test_list_inbox_equals_api(tmp_path):
    ctx = serve(tmp_path / "w", verdicts=ASKING)
    status, expected = call(ctx, "GET", "/api/inbox")
    assert status == 200 and expected and application.list_inbox(ctx) == expected


def test_answer_option_equals_api(tmp_path):
    one, two = pair(tmp_path, verdicts=SPLITTING)
    status, expected = call(one, "POST", "/api/answer", body={"qid": qid(one), "option": "no", "text": "keep it whole"})
    assert status == 200 and application.answer_option(two, qid(two), "no", "keep it whole") == expected
    assert recorded(two) == recorded(one)


def test_answer_choice_equals_api(tmp_path):
    one, two = pair(tmp_path, verdicts=ASKING)
    status, expected = call(one, "POST", "/api/answer", body={"qid": qid(one), "choice": {"text": "my own words"}})
    assert status == 200 and application.answer_choice(two, qid(two), None, "my own words") == expected
    assert recorded(two) == recorded(one) and recorded(two)[-1]["data"] == {"text": "my own words"}


def test_option_and_choice_with_same_value_take_their_paths(tmp_path):
    one, two = pair(tmp_path, verdicts=ASKING)
    application.answer_option(one, qid(one), "retry", None)
    application.answer_choice(two, qid(two), "retry", None)
    assert "data" not in recorded(one)[-1]
    assert recorded(two)[-1]["data"] == {"option": "retry", "label": "Retry it by hand"}


@pytest.mark.parametrize("answer", [application.answer_option, application.answer_choice])
def test_a_refused_answer_raises_what_the_handler_says(tmp_path, answer):
    ctx = serve(tmp_path / "w", verdicts=ASKING)
    given = {"option": "nope"} if answer is application.answer_option else {"choice": {"option": "nope"}}
    status, expected = call(ctx, "POST", "/api/answer", body={"qid": qid(ctx), **given})
    with pytest.raises(inbox.BadOption) as raised:
        answer(ctx, qid(ctx), "nope", None)
    assert status == 409 and {"error": str(raised.value), "options": raised.value.options} == expected
    with pytest.raises(api.UnknownRepository):
        answer(ctx, "other#1@1", "yes", None)
    with pytest.raises(ValueError):
        answer(ctx, "nonsense", "yes", None)


def test_stop_task_equals_api(tmp_path):
    one, two = pair(tmp_path, until="branch")
    status, expected = call(one, "POST", "/api/task/stop", body={"ref": REFERENCE})
    two.daemon.kick.clear()
    assert status == 200 and application.stop_task(two, REFERENCE) == expected
    assert recorded(two) == recorded(one) and two.daemon.kick.is_set()
    status, refused = call(two, "POST", "/api/task/stop", body={"ref": REFERENCE})
    with pytest.raises(inbox.AnswerError) as raised:
        application.stop_task(two, REFERENCE)
    assert status == 409 and refused == {"error": str(raised.value)}


def test_task_history_equals_api(tmp_path):
    ctx = serve(tmp_path / "w")
    status, expected = call(ctx, "GET", "/api/task", {"ref": REFERENCE})
    assert status == 200 and expected["history"] and application.task_history(ctx, REFERENCE) == expected


@pytest.mark.parametrize("reference, kind", [("other#1", api.UnknownRepository), ("bad", ValueError)])
def test_task_history_of_no_task_raises_the_handler_message(tmp_path, reference, kind):
    ctx = serve(tmp_path / "w", started=False)
    expected = call(ctx, "GET", "/api/task", {"ref": reference})[1]["error"]
    with pytest.raises(kind) as raised:
        application.task_history(ctx, reference)
    assert str(raised.value) == expected


def merged(ctx, *days):
    """Merges of task 1 on `days`; written as lines, since `Journal.append` stamps the time of now."""
    path = Journal(REPOSITORY, 1, ctx.folder / "state").path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"at": f"{day}T12:00:00+00:00", "step": "merge", "result": "ok", "data": {"pr": 1, "pr_url": day}}) + "\n"
                            for day in days))


@pytest.mark.parametrize("given, count", [
    ({"week": "2026-W49"}, 2),
    ({"since": "2026-12-02", "until": "2026-12-03"}, 1),            # a day
    ({"since": "2026-12-01", "until": "2027-01-01"}, 3),            # a month
    ({"since": "2026-12-03", "until": "2026-12-17"}, 2),            # custom
    ({}, None),                                                     # this week
])
def test_report_week_day_month_custom_equal_api(tmp_path, given, count):
    ctx = serve(tmp_path / "w", started=False)
    merged(ctx, "2026-12-02", "2026-12-04", "2026-12-10")
    names = {"week": "week", "since": "from", "until": "to"}
    status, expected = call(ctx, "GET", "/api/report", {names[key]: value for key, value in given.items()})
    found = application.report(ctx, **given)
    assert status == 200 and found == expected
    assert count is None or len(found["merged"]) == count


@pytest.mark.parametrize("given", [
    {"since": "2026-12-08", "until": "2026-12-08"}, {"since": "2026-12-08", "until": "2026-12-01"},
    {"since": "nope", "until": "2026-12-01"}, {"since": "2026-12-08"}, {"until": "2026-12-08"}, {"week": "nope"},
])
def test_report_bad_range_raises_handler_message(tmp_path, given):
    ctx = serve(tmp_path / "w", started=False)
    names = {"week": "week", "since": "from", "until": "to"}
    status, expected = call(ctx, "GET", "/api/report", {names[key]: value for key, value in given.items()})
    with pytest.raises(ValueError) as raised:
        application.report(ctx, **given)
    assert status == 400 and str(raised.value) == expected["error"]


def test_step_task_equals_engine_step(tmp_path, monkeypatch):
    one, two = pair(tmp_path, started=False)
    for _ in range(5):                                       # up to the worker's start and result
        before = len(recorded(one))
        monkeypatch.setattr(run, "connect", lambda loaded, repository: one.engine)
        monkeypatch.setattr(cli, "reference_of", lambda args: (one.loaded, REF1))
        assert cli.run_engine_step(SimpleNamespace()) == 0
        added = application.step_task(two, REFERENCE)["entries"]
        assert recorded(two) == recorded(one)
        assert len(added) == len(recorded(one)) - before
        assert added == Journal(REPOSITORY, 1, two.folder / "state").read()[before:]
    assert [(role, number) for role, number, handle in two.engine.agent.starts][:1] == [("worker", 1)]


def test_step_task_returns_no_entries_while_another_step_runs(tmp_path, monkeypatch):
    ctx = serve(tmp_path / "w", until="branch")
    journal = Journal(REPOSITORY, 1, ctx.folder / "state")
    real = run.step

    def meanwhile(engine, ref):                              # the step holding the lock writes before ours returns
        journal.append({"step": "worker", "result": "started"})
        return real(engine, ref)

    monkeypatch.setattr(run, "step", meanwhile)
    with run.locked(journal.path.with_suffix(".lock")):
        assert application.step_task(ctx, REFERENCE) == {"entries": []}
