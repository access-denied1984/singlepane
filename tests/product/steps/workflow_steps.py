"""Steps of the task-workflow features, over the application layer (C3) and the fake world (C4). `serve`, `journal` and `reach_the_ask` are
shared with the other step modules; `scene` comes from conftest. The task is stepped through `application.step_task`, so the examples run on whichever executor the workflow uses."""
from types import SimpleNamespace

import pytest
from pytest_bdd import given, parsers, then, when

from singlepane.engine import application, daemon, inbox
from singlepane.engine.journal import Journal
from singlepane.engine.ports import Pr
from tests.product.world import REPOSITORY, build

REFERENCE = f"{REPOSITORY}#1"
BRANCH = "feat/sp-1/x"


def serve(folder, verdicts=None):
    """The context of a daemon over a fake world in `folder`, read once."""
    folder.mkdir(exist_ok=True)
    world, engine = build(folder, verdicts)
    (folder / "machine.toml").write_text("")
    (folder / "engine.toml").write_text(f'[skills]\nadapter = "none"\n[repositories.{REPOSITORY}]\nengine = "new"\ntracker = "github:a/b"\n')
    found = daemon.Daemon(folder / "machine.toml", state=folder / "state", connect=lambda loaded, name: engine, log=lambda text: None)
    found.poll()
    return SimpleNamespace(daemon=found, loaded=found.loaded, engine=engine, world=world, folder=folder)


def journal(ctx, number=1):
    """The journal of task `number` (a `Journal`; `.read()` gives its entries)."""
    return Journal(REPOSITORY, number, ctx.folder / "state")


def reviews(scene):
    """The `reviewer` results of task 1, oldest first."""
    return [entry for entry in journal(scene.ctx).read() if entry.get("step") == "reviewer" and "result" in entry]


def step_until_it_waits(scene):
    """Step task 1 until a step adds nothing: it waits (for the owner's yes, or for a change)."""
    for _ in range(40):
        if not application.step_task(scene.ctx, REFERENCE)["entries"]:
            return
    pytest.fail("task 1 did not settle in 40 steps")


def reviewers_started(scene):
    return [start for start in scene.ctx.engine.agent.starts if start[:2] == ("reviewer", 1)]


@given("task 1 is reviewed and its pull request waits for the owner's yes on merge")
def reach_the_ask(scene):
    scene.ctx = serve(scene.tmp)
    step_until_it_waits(scene)
    assert len(reviews(scene)) == 1 and inbox.qid_of(REFERENCE, journal(scene.ctx).read())
    scene.starts = len(reviewers_started(scene))


@when("the engine steps task 1 again")
def _step_again(scene):
    application.step_task(scene.ctx, REFERENCE)


@when("the branch of task 1 gets a new commit")
def _new_commit(scene):
    world = scene.ctx.world
    world.remote[BRANCH] = "head-2"
    world.prs[BRANCH] = Pr(10, "open", "head-2", "main", BRANCH, "https://pr")


@when("the engine steps task 1 until it waits")
def _step_until_waits(scene):
    step_until_it_waits(scene)


@then("the review of task 1 is not started again")
def _not_again(scene):
    assert len(reviewers_started(scene)) == scene.starts == 1 and len(reviews(scene)) == 1


@then("task 1 was reviewed twice")
def _twice(scene):
    assert len(reviewers_started(scene)) == 2 and len(reviews(scene)) == 2


@then("the second review is recorded for the new head")
def _new_head(scene):
    assert [entry["head"] for entry in reviews(scene)] == ["head-1", "head-2"]
