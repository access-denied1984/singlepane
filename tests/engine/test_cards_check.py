"""The result check `cards`: what makes the answer of the architect role invalid."""
from singlepane.engine import cards_check, checks


def part(**more):
    return {"title": "A part", "body": "What it does.", "result": "It works.", **more}


def problems(verdict, data):
    return cards_check.problems(verdict, data, {})


def test_the_check_is_registered_and_selects_nothing():
    assert checks.CHECKS["cards"] is cards_check
    assert cards_check.select(None, "architect", "folder") == {}
    assert cards_check.refusal(None, {}) == []
    assert cards_check.record({}, str) == {}


def test_split_needs_two_parts():
    assert problems("split", {"tasks": [part()]})
    assert problems("split", {"tasks": []})
    assert problems("split", {})
    assert problems("split", {"tasks": [part(), part()]}) == []


def test_remainder_needs_one_part_and_no_needs():
    assert problems("remainder", {"tasks": []})
    assert problems("remainder", {"tasks": [part(needs=[0])]})
    assert problems("remainder", {"tasks": [part()]}) == []


def test_each_part_needs_title_body_result():
    for key in ("title", "body", "result"):
        assert problems("split", {"tasks": [part(), part(**{key: " "})]})
        assert problems("split", {"tasks": [part(), {k: v for k, v in part().items() if k != key}]})
    assert problems("split", {"tasks": [part(), "a title"]})


def test_needs_inside_the_list_no_self_no_cycle():
    assert problems("split", {"tasks": [part(), part(needs=[0])]}) == []
    assert problems("split", {"tasks": [part(), part(needs=[2])]})
    assert problems("split", {"tasks": [part(), part(needs=[-1])]})
    assert problems("split", {"tasks": [part(), part(needs=["0"])]})
    assert problems("split", {"tasks": [part(), part(needs=[True])]})
    assert problems("split", {"tasks": [part(), part(needs=0)]})
    assert problems("split", {"tasks": [part(), part(needs=[1])]})
    assert problems("split", {"tasks": [part(needs=[1]), part(needs=[0])]})
    assert problems("split", {"tasks": [part(needs=[2]), part(), part(needs=[1])]}) == []
    assert problems("split", {"tasks": [part(needs=[1]), part(needs=[2]), part(needs=[0])]})


def test_refuse_needs_a_reason():
    assert problems("refuse", {})
    assert problems("refuse", {"reason": "  "})
    assert problems("refuse", {"reason": "It fits one cycle."}) == []
    assert problems("refuse", None)
