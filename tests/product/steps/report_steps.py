"""Steps of the report features, over the application layer (C3) and the fake world (C4); `scene` comes from conftest."""
from datetime import datetime, timedelta

from pytest_bdd import given, parsers, then, when

from singlepane.engine import application, inbox
from tests.product.steps.workflow_steps import REFERENCE, journal, reach_the_ask, step_until_it_waits



def iso_week(day):
    year, number, _ = day.isocalendar()
    return f"{year}-W{number:02d}"


@given("task 1 is merged after the owner's yes")
def _merged(scene):
    reach_the_ask(scene)
    application.answer_option(scene.ctx, inbox.qid_of(REFERENCE, journal(scene.ctx).read()), "yes", None)
    step_until_it_waits(scene)
    assert any(entry.get("step") == "merge" and entry.get("result") == "ok" for entry in journal(scene.ctx).read())


@when("the owner opens the report of this week")
def _this_week(scene):
    scene.report = application.report(scene.ctx)


@when("the owner opens the report of the week before")
def _week_before(scene):
    scene.report = application.report(scene.ctx, week=iso_week(datetime.now().astimezone() - timedelta(days=7)))


@then("the report lists task 1 as merged")
def _lists(scene):
    assert [item["ref"] for item in scene.report["merged"]] == [REFERENCE]


@then("the report lists no merges")
def _lists_none(scene):
    assert scene.report["merged"] == []


@then(parsers.parse("the report counts {count:d} owner answer"))
def _counts(scene, count):
    assert scene.report["owner_answers"] == count
