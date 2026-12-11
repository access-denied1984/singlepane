import dataclasses
from dataclasses import replace

import pytest

from vataga.engine import cel, interpret, per, ports, settings_view
from vataga.engine.fact_registry import FACTS, UNEXPOSED, Cost, Fact, PerKind, fact, register
from vataga.engine.ports import Epic, Facts, Task

SOURCES = ("tracker", "host", "git")
PORTS = {"tracker": ports.Tracker, "host": ports.CodeHost, "git": ports.Git}


def facts(**changes):
    task = Task(number=1, title="t", state="open", status=None)
    return dataclasses.replace(Facts(task=task, head="h1", base="main", pr=3, checks="passed", closed=False), **changes)


def test_every_facts_attribute_is_registered_or_unexposed():
    attributes = {f.name for f in dataclasses.fields(Facts)}
    attributes |= {n for n, v in vars(Facts).items() if isinstance(v, property)}
    attributes |= {"needs_work", "blocked_reason"}      # the scalar projections of two tuples
    missing = {a for a in attributes if a not in FACTS and a not in UNEXPOSED}
    assert not missing
    assert not set(FACTS) & (set(UNEXPOSED) - {"threads"})
    assert all(reason for reason in UNEXPOSED.values())
    assert set(UNEXPOSED) == {"task", "subject", "mention", "finding", "remainder", "threads", "members_in", "members_pending",
                              "wait_note", "blocked", "changed_paths", "members_set"}
    assert FACTS["threads"].type == "string"


def test_every_port_names_a_method_of_its_protocol():
    for entry in FACTS.values():
        for name in entry.ports:
            port, method = name.split(".")
            assert port in PORTS, name
            assert hasattr(PORTS[port], method), name


def test_projections():
    assert FACTS["needs_work"].read(facts(needs_work=())) is False
    assert FACTS["needs_work"].read(facts(needs_work=(("t", "c", "u"),))) is True
    assert FACTS["blocked_reason"].read(facts(blocked=(7,))) == "blocked by #7"
    assert FACTS["blocked_reason"].read(facts(blocked=())) == ""
    assert FACTS["threads"].read(facts(needs_work=())) == ""
    triples = (("t", "c", "u"),)
    assert FACTS["threads"].read(facts(needs_work=triples)) == per.work_digest(triples)


def test_live_facts_read_the_attribute():
    sample = facts(base_ahead=2, commit="c1", reviewed=True)
    assert FACTS["head"].read(sample) == "h1" and FACTS["base_ahead"].read(sample) == 2
    assert FACTS["unreviewed"].read(sample) is False and FACTS["checks"].enum == ports.CHECKS
    assert FACTS["pr"].nullable and FACTS["pr"].type == "int" and not FACTS["base"].nullable


def test_the_per_kinds_equal_the_old_ones():
    sample = facts(commit="c1", needs_work=(("t", "c", "u"), ("t2", "c2", "u2")))
    journals = ([], [{"snapshot": {"t": {"c": "u"}}}])
    assert {k for k, v in FACTS.items() if v.per} == {"head", "commit", "threads", "setup", "members"}
    sample = replace(sample, no_setup=False, setup_mark="m", members_set="1:open")
    for kind in ("head", "commit", "threads", "setup", "members"):
        declared = FACTS[kind].per
        for journal in journals:
            assert declared.now(sample, journal) == per.PER[kind](sample, journal)
            assert declared.recorded(sample, journal) == per.PER[kind].recorded_value(sample, journal)


def test_no_fact_is_secret_or_named_like_one():
    for name, entry in FACTS.items():
        assert not entry.secret
        assert not any(word in name for word in settings_view.SECRET_WORDS), name


def test_cost_shape():
    for name, entry in FACTS.items():
        assert entry.cost.rate in ("free", "per_poll", "per_decision"), name
        assert entry.cost.calls >= 0, name
        if entry.cost.rate == "free":
            assert not entry.ports and entry.cost.calls == 0, name
    assert {k for k, v in FACTS.items() if v.cost.rate == "per_decision"} == {"needs_work", "checkout_busy", "touched"}


def test_register_and_lookup():
    assert fact("head") is FACTS["head"] and fact("nope") is None
    probe = Fact(name="zz_probe", type="bool", read=lambda f: True)
    register(probe)
    try:
        assert fact("zz_probe") is probe
    finally:
        del FACTS["zz_probe"]


def test_labels_of_task():
    task = Task(number=1, title="t", state="open", status=None, labels=("bug", "qa"))
    assert FACTS["labels"].type == "list<string>" and FACTS["labels"].read(facts(task=task, subject=task)) == ["bug", "qa"]


def test_labels_of_epic_from_row():
    epic = Epic("E1", "e", "open", None, labels=("qa",))
    assert FACTS["labels"].read(facts(task=None, subject=epic)) == ["qa"]


def test_sections_in_order_ignoring_code_fences():
    task = Task(number=1, title="t", state="open", status=None, body="## Why\n```\n## not\n```\n##  QA \n### sub\n")
    assert FACTS["sections"].type == "list<string>" and FACTS["sections"].read(facts(task=task, subject=task)) == ["Why", "QA"]
    epic = Epic("E1", "e", "open", None, body="## Plan\n")
    assert FACTS["sections"].read(facts(task=None, subject=epic)) == ["Plan"]


@pytest.mark.parametrize("body, expected", [
    ("````\n```\n## not\n```\n````\n## QA\n", ["QA"]),         # a shorter run does not close
    ("```\n~~~\n```\n## QA\n", ["QA"]),                         # the other character does not close
    ("```\n```python\n## not\n```\n## QA\n", ["QA"]),           # a closing fence has nothing after it
    ("```\n    ```\n## not\n```\n## QA\n", ["QA"]),             # indented four past the opener is code
    ("```a``` is inline\n## QA\n", ["QA"]),                     # a backtick in the info string: no fence
    ("~~~ a`b\n## not\n~~~~  \n## QA\n", ["QA"]),                # tildes may have it; a longer run closes
    ("- item\n\n    ```\n    ## not\n    ```\n## QA\n", ["QA"]),  # a fence inside a list item
    ("## Why\n```\n## not\n", ["Why"]),                          # never closed: code to the end
])
def test_sections_fence_closes_only_on_its_own_marker(body, expected):
    task = Task(number=1, title="t", state="open", status=None, body=body)
    assert FACTS["sections"].read(facts(task=task, subject=task)) == expected


def test_members_open_counts():
    assert FACTS["members_open"].type == "int" and FACTS["members_open"].read(facts(members_open=(4, 5, 6))) == 3


def test_condition_reads_labels():
    task = Task(number=1, title="t", state="open", status=None, labels=("qa",))
    assert cel.evaluate(cel.parse("'qa' in labels"), interpret.Env(facts(task=task, subject=task))) is True


def test_unexposed_has_no_members_open():
    assert "members_open" not in UNEXPOSED and "members_open" in FACTS


def test_touched_cost_per_decision():
    entry = FACTS["touched"]
    assert (entry.type, entry.args, entry.kind) == ("bool", ("string",), "live")
    assert entry.cost == Cost(1, "per_decision")
    assert entry.read(facts(changed_paths=("a/b.py",)), "a/**") is True
    assert entry.read(facts(), "a/**") is False


def test_registry_lists_scenario_tags():
    entry = FACTS["scenario_tags"]
    assert entry.type == "list<string>" and not entry.args and entry.kind == "live"
    assert entry.read(facts(scenario_tags=("web",))) == ["web"]
    assert entry.read(facts()) == []
