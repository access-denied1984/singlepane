"""`run.history`: what the prompt of a role lists of the entries since its last run (#306)."""
from vataga.engine import run

RAN = {"step": "worker", "result": "done", "head": "a", "source": "role"}

worker_q = {"step": "worker", "result": "escalate", "source": "role", "role": "worker", "data": {"question": "Q1"}}
orch_esc = {"step": "orchestrator", "result": "escalate", "source": "orchestrator", "role": "orchestrator", "data": {"question": "Q2"}}
asked = {"asked": "orchestrator", "options": {}, "source": "engine"}
released = {"run": "released", "source": "engine"}
retry = {"step": "orchestrator", "result": "retry", "action": "retry", "source": "owner", "data": {"text": "T"}}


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


# ---- the window of a re-run after the owner answered the question of a run of the role (#787)

def test_a_rerun_after_the_owners_answer_lists_the_question_it_was_deciding():
    text = run.history([worker_q, orch_esc, asked, released, retry], "orchestrator")
    assert "Q1" in text and "T" in text and text.startswith("Recorded since the run whose question")


def test_chained():
    text = run.history([worker_q] + [orch_esc, asked, retry] * 3, "orchestrator")
    assert "Q1" in text


def test_unchanged_when_the_roles_last_run_asked_no_one():
    answered = {"step": "orchestrator", "result": "answer", "source": "orchestrator", "role": "orchestrator", "data": {"answer": "A"}}
    worker_q3 = {**worker_q, "data": {"question": "Q3"}}
    text = run.history([worker_q, answered, worker_q3], "orchestrator")
    assert "Q3" in text and "Q1" not in text and text.startswith("Recorded since you last ran")


def test_not_extended_before_the_owner_answers():
    text = run.history([worker_q, orch_esc, asked], "orchestrator")
    assert "Q1" not in text


def test_not_extended_for_a_question_of_another_step():
    text = run.history([worker_q, orch_esc, {"asked": "merge", "options": {}, "source": "engine"},
                        {"step": "merge", "answer": "yes", "source": "owner"}], "orchestrator")
    assert "Q1" not in text


def test_not_extended_when_another_role_ran_after_the_answer():
    worker_q3 = {**worker_q, "data": {"question": "Q3"}}
    text = run.history([worker_q, orch_esc, asked, retry, worker_q3], "orchestrator")
    assert "Q1" not in text and "Q3" in text


def test_advisor():
    advisor_esc = {**orch_esc, "source": "advisor", "role": "advisor"}
    text = run.history([worker_q, advisor_esc, asked, retry], "advisor")
    assert "Q1" in text
