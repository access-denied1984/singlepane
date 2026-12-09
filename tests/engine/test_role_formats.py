"""A role's output format lives only in its instruction file; the prompt adds what depends on the run (SP-649)."""
import re

import pytest

from singlepane.engine import run, settings
from tests.engine import test_run as base
from tests.engine.test_works_on import SCRIPT, TASK, WORKS_ON


def load(tmp_path):
    (tmp_path / "engine.toml").write_text('[skills]\nadapter = "none"\n')
    return settings.load(None, machine_file=tmp_path / "machine.toml")


def instruction(loaded, role):
    return settings.instruction_path(loaded.value(f"roles.{role}.instruction")).read_text()


def names(loaded, role):
    return list(loaded.value(f"roles.{role}.verdicts", []))


def test_every_verdict_of_a_role_is_named_in_its_instruction(tmp_path):
    loaded = load(tmp_path)
    roles = loaded.names("roles")
    assert roles
    for role in roles:
        text = instruction(loaded, role)
        assert [v for v in names(loaded, role) if not re.search(rf"\b{v}\b", text)] == [], role


@pytest.mark.parametrize("role, facts", [
    ("worker", ["split", '"tasks"', '"needs"', "sub-tasks", '`summary`', '`replies`', "thread id"]),
    ("qa", ['"scenarios"', '"findings"', '"steps"', '"result"', '"evidence"', "not run", "pass", "fail",
            "every scenario of the prompt appears once", "non-empty `evidence`", "allows no step with `fail` or `not run`",
            "has a finding with that `scenario` and `step`"]),
])
def test_the_instruction_holds_the_format_facts(tmp_path, role, facts):
    text = instruction(load(tmp_path), role)
    assert [f for f in facts if f not in text] == []


def test_the_prompt_adds_no_format_text_of_its_own(tmp_path):
    world, agent, engine = base.build(tmp_path, SCRIPT)
    ctx = run.Ctx(engine, TASK, base.journal(tmp_path), [], WORKS_ON["task"].facts(engine, TASK, []))
    prompt = run.role_prompt(ctx, "worker", "/f")
    assert prompt.endswith("Never commit that file.")
    assert not hasattr(run, "SPLIT_NOTE") and not hasattr(run, "REPLIES_NOTE") and not hasattr(run, "QA_VERDICT")
