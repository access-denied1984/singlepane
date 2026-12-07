"""`project.project`: a journal reduced to its decision-relevant sequence, equal on the old and the scheme engine."""
from tests.engine.golden.project import project


def test_noise_keys_are_dropped():
    noisy = {"step": "worker", "result": "done", "at": "t", "head": "h1", "source": "role", "handle": "x", "session": "s",
             "model": "m", "folder": "/f", "snapshot": {"a": 1}, "data": {"tail": "x"}}
    assert project([noisy]) == [("step", "worker", "done")]


def test_a_pin_a_workflow_and_a_repin_line_vanish():
    entries = [{"pin": {"scheme": "task"}, "at": "t"}, {"workflow": "task", "at": "t"}, {"repin": "task", "at": "t"},
               {"step": "branch", "result": "ok"}]
    assert project(entries) == [("step", "branch", "ok")]


def test_ask_options_as_list_and_as_dict_reduce_to_the_same_names():
    as_list = {"asked": "reviewer: round limit", "options": ["stop", "one more round"]}
    as_dict = {"asked": "reviewer: round limit", "options": {"one more round": "worker", "stop": "end"}}
    assert project([as_list]) == project([as_dict]) == [("asked", "reviewer: round limit", ("one more round", "stop"))]


def test_owner_answers_of_shapes_b_and_c_reduce_equal():
    b = {"step": "reviewer", "answer": "stop", "result": "round limit", "source": "owner"}
    c = {"step": "reviewer: round limit", "result": "stop", "source": "owner"}
    assert project([b]) == project([c]) == [("action", "reviewer", "stop")]


def test_the_keys_new_to_the_scheme_engine_are_dropped():
    entries = [{"step": "worker", "result": "done", "role": "worker", "text": "t", "recommended": "x", "token": "k", "via": "e"},
               {"started": "push", "token": "k", "via": "e"}, {"ended": "merged", "token": "k"}]
    assert project(entries) == [("step", "worker", "done"), ("started", "push", None), ("ended", None, "merged")]


def test_a_decision_relevant_difference_is_kept():
    base = project([{"step": "reviewer", "result": "go"}])
    assert base != project([{"step": "reviewer", "result": "no_go"}])
    assert base != project([{"step": "checks", "result": "go"}])
    assert project([{"ended": "merged"}]) != project([{"ended": "stopped"}])
