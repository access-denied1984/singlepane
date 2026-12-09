"""The pure helpers of the interpreter live in their own modules (task 6a of the constructor)."""


def test_blocked_reason_and_last_ended():
    from singlepane.engine.ports import blocked_reason
    from singlepane.engine.rounds import last_ended

    assert blocked_reason([3, "unreadable"]) == "blocked by #3; unreadable"
    assert last_ended([{"step": "a"}, {"ended": "x"}, {"step": "b"}]) == 1


def test_decisions_have_a_token_and_a_via_that_default_to_empty():
    from singlepane.engine.decisions import Ask, Step, Wait

    assert Step("x") == Step("x", "", "")
    assert Step("x").token == "" and Step("x").via == ""
    assert Wait("x").token == ""
    assert Ask("a", {}).token == ""


def test_begun_ignores_the_given_on_end_entries():
    from singlepane.engine.rounds import begun

    assert begun([{"step": "c"}], on_end="c") is False
    assert begun([{"step": "c"}], on_end="other") is True
