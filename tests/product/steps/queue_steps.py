"""Steps of the queue features, over the application layer (C3) and the fake world (C4). `scene` is shared with the other step modules."""
from types import SimpleNamespace

import pytest
from pytest_bdd import given, parsers, then, when

from singlepane.engine import application, daemon
from singlepane.engine.journal import Journal
from tests.product.world import REPOSITORY, build, go


def serve(folder, verdicts=None):
    """The context of a daemon over a fake world in `folder`, read once."""
    folder.mkdir(exist_ok=True)
    world, engine = build(folder, verdicts)
    (folder / "machine.toml").write_text("")
    (folder / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.{REPOSITORY}]\nengine = "new"\ntracker = "github:a/b"\n')
    found = daemon.Daemon(folder / "machine.toml", state=folder / "state", connect=lambda loaded, name: engine, log=lambda text: None)
    found.poll()
    return SimpleNamespace(daemon=found, loaded=found.loaded, engine=engine, world=world, folder=folder)


def journal(ctx, number):
    return Journal(REPOSITORY, number, ctx.folder / "state")


@pytest.fixture
def scene(tmp_path):
    return SimpleNamespace(tmp=tmp_path / "scene", ctx=None, items=None, before=None, added=None)


def rows_of(ctx):
    """`{task number: its row}` of the task list (Now and Done)."""
    return {row["number"]: row for row in application.list_tasks(ctx)}


@given(parsers.parse("tasks 1 and 2 are in Now"))
def _two_tasks_in_now(scene):
    scene.ctx = serve(scene.tmp)
    assert {n: row["kind"] for n, row in rows_of(scene.ctx).items()} == {1: "queued", 2: "queued"}


@when("task 2 is closed in the tracker and the daemon reads it")
def _close_and_read(scene):
    scene.ctx.world.states[2] = "closed"
    scene.ctx.daemon.poll()


@when("task 2 is delivered this week")
def _deliver(scene):
    written = journal(scene.ctx, 2)         # the merge, the end of the round and the cleanup after it, as the engine leaves them
    for entry in ({"step": "merge", "result": "ok", "data": {"pr": 2, "pr_url": "https://pr"}}, {"ended": "merged", "again": None},
                  {"step": "cleanup", "result": "ok", "source": "engine"}):
        written.append(entry)


@then(parsers.parse("task {number:d} is in Now"))
def _in_now(scene, number):
    assert rows_of(scene.ctx)[number]["kind"] in ("now", "queued")


@then(parsers.parse("task {number:d} is not in Now"))
def _not_in_now(scene, number):
    assert rows_of(scene.ctx).get(number, {}).get("kind") not in ("now", "queued")


@then(parsers.parse("task {number:d} is in Done"))
def _in_done(scene, number):
    assert rows_of(scene.ctx)[number]["kind"] == "done"


@then(parsers.parse("task {number:d} is not in the task list"))
def _not_listed(scene, number):
    assert number not in rows_of(scene.ctx)


@given("task 1 is in work")
def _in_work(scene):
    scene.ctx = serve(scene.tmp)
    go(scene.ctx.engine, 1, "branch")
    assert rows_of(scene.ctx)[1]["kind"] == "now"


@given("the owner stops task 1")
def _stop(scene):
    application.stop_task(scene.ctx, f"{REPOSITORY}#1")
    for _ in range(5):                                      # the engine settles the stop
        if not application.step_task(scene.ctx, f"{REPOSITORY}#1")["entries"]:
            break


@given("the tracker shows task 1 with Status: current")
def _label(scene):
    scene.ctx.world.labels[1] = "current"
    scene.ctx.daemon.poll()


@when("the engine steps task 1 again")
def _step(scene):
    scene.before = len(journal(scene.ctx, 1).read())
    scene.added = application.step_task(scene.ctx, f"{REPOSITORY}#1")["entries"]


@then("the step adds nothing to the journal of task 1")
def _nothing_added(scene):
    assert scene.added == [] and len(journal(scene.ctx, 1).read()) == scene.before


@then("no agent was started for task 1")
def _no_agent(scene):
    assert [start for start in scene.ctx.engine.agent.starts if start[1] == 1] == []


@then("task 1 shows as ended: stopped by the owner")
def _ended(scene):
    assert rows_of(scene.ctx)[1]["step"] == "ended: stopped by the owner"
