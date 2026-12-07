"""`run.history`: what the prompt of a role lists of the entries since its last run (#306)."""
from singlepane.engine import run

RAN = {"step": "worker", "result": "done", "head": "a", "source": "role"}


def test_an_answer_with_text_after_the_roles_run_is_listed():
    answer = {"step": "worker", "result": "go on", "head": "a", "source": "owner", "data": {"text": "use the cache"}}
    text = run.history([RAN, answer], "worker")
    assert "use the cache" in text and "go on" in text


def test_an_answer_without_text_is_listed_as_the_answer():
    answer = {"step": "worker", "answer": "yes", "head": "a", "source": "owner"}
    text = run.history([RAN, answer], "worker")
    assert "worker" in text and "yes" in text


def test_an_entry_of_another_step_is_listed_as_before():
    review = {"step": "reviewer", "result": "no go", "head": "a", "source": "role", "data": {"findings": ["x"]}}
    assert run.history([RAN, review], "worker") == (
        'Recorded since you last ran:\n- reviewer: no go {"findings": ["x"]}\n')


def test_an_entry_before_the_roles_run_is_not_listed():
    old = {"step": "worker", "result": "go on", "source": "owner", "data": {"text": "old"}}
    assert run.history([old, RAN], "worker") == ""
