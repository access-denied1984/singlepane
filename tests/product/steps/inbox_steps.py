"""Steps of the inbox features, over the application layer (C3) and the fake world (C4); `scene` comes from conftest."""
from pytest_bdd import given, parsers, then, when

from singlepane.engine import application
from tests.product.steps.workflow_steps import journal, serve
from tests.product.world import REPOSITORY, go


@given(parsers.parse('the worker of task 1 asks "{text}" with the options "{first}" and "{second}", recommending the first'))
def _asks(scene, text, first, second):
    options = [{"id": "retry", "label": first, "recommended": True}, {"id": "other", "label": second}]
    scene.ctx = serve(scene.tmp, {("worker", 1): ("ask_owner", {"question": text, "options": options})})
    go(scene.ctx.engine, 1, None)


@when("the owner opens the inbox")
def _open(scene):
    scene.items = application.list_inbox(scene.ctx)


def asked(scene):
    return scene.items[0]["question"]


@then(parsers.parse('the inbox holds the question "{text}" of task 1'))
def _holds(scene, text):
    assert [(item["ref"], item["question"]["text"]) for item in scene.items] == [(f"{REPOSITORY}#1", text)]


@then(parsers.parse('its options are "{first}" and "{second}"'))
def _options(scene, first, second):
    assert [option["label"] for option in asked(scene)["options"]] == [first, second]


@then(parsers.parse('"{label}" is marked as recommended'))
def _recommended(scene, label):
    assert [o["recommended"] for o in asked(scene)["options"] if o["label"] == label] == [True]


@then(parsers.parse('"{label}" is not marked as recommended'))
def _not_recommended(scene, label):
    assert [o["recommended"] for o in asked(scene)["options"] if o["label"] == label] == [False]


@when(parsers.parse('the owner chooses "{label}"'))
def _choose(scene, label):
    item = application.list_inbox(scene.ctx)[0]
    chosen = next(o["id"] for o in item["question"]["options"] if o["label"] == label)
    application.answer_choice(scene.ctx, item["qid"], chosen, None)


@then(parsers.parse('the journal of task 1 ends with the answer option "{option}"'))
def _journalled(scene, option):
    assert journal(scene.ctx, 1).read()[-1]["data"]["option"] == option


@then("the inbox no longer holds the question")
def _gone(scene):
    assert application.list_inbox(scene.ctx) == []
