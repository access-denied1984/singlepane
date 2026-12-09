"""The old workflow keys (`steps`, `on`, `passes`, `per`, `waits`, `limits`): what the settings still accept and refuse of a workflow that has `steps`.
These tests left `test_settings.py` (SP-377): their point is the old key itself, so they go with the old keys (48c)."""
import json
import tomllib
from pathlib import Path

import pytest

from singlepane.engine import settings
from tests.engine.test_settings import Home


def _old_task_table():
    """The sections of the frozen old `task` workflow (`steps`, `per`, `waits`, `passes`, `on`), renamed `legacy`: `task` is a scheme now, and these tests
    check what the settings accept of a workflow that has `steps` (the old tables stay valid for a workflow of the owner's own)."""
    frozen = (Path(__file__).parent / "golden" / "oracle" / "defaults_frozen.toml").read_text().splitlines()
    out, keep = [], False
    for line in frozen:
        if line.startswith("["):
            keep = line.startswith("[workflows.task]") or line.startswith("[workflows.task.")
        if keep and not line.startswith('"base conflict: round limit"'):      # its step is not a step of the list: only a shipped route may stand
            out.append(line.replace("workflows.task", "workflows.legacy"))
    return "\n".join(out) + "\n"


OLD_TASK = _old_task_table()


def steps_with(name):
    """The steps of the old table (as TOML) with the step `name` before `checks`."""
    steps = list(tomllib.loads(OLD_TASK)["workflows"]["legacy"]["steps"])
    steps.insert(steps.index("checks"), name)
    return json.dumps(steps)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    monkeypatch.delenv("HARNESS_CONFIG", raising=False)
    return Home(tmp_path)


def test_a_step_that_is_not_defined_is_refused(home):
    home.repository_layer(OLD_TASK)
    file = home.machine_layer('[workflows.legacy]\nsteps = ["take task", "worker", "dance"]\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "workflows.legacy.steps" in str(error.value) and "dance" in str(error.value) and str(file) in str(error.value)


def test_a_workflow_step_may_be_a_role_defined_in_a_layer(home):
    home.repository_layer(OLD_TASK)
    home.machine_layer('[roles.auditor]\nmodels = ["codex:terra"]\nverdicts = ["fine"]\npasses = ["fine"]\n[workflows.legacy]\n'
                       f'steps = {steps_with("auditor")}\n')
    assert "auditor" in home.load().value("workflows.legacy.steps")


def test_the_old_per_head_is_refused_with_the_key_that_replaces_it(home):
    home.repository_layer('[workflows.task]\nper_head = ["reviewer"]\n')
    with pytest.raises(settings.SettingsError, match=r"per_head moved to workflows\.task\.per\.head"):
        home.load()


def test_per_head_must_name_steps_of_the_workflow(home):
    home.repository_layer(OLD_TASK)
    home.machine_layer('[workflows.legacy.per]\nhead = ["nonsense"]\n')
    with pytest.raises(settings.SettingsError, match="per.head names 'nonsense'"):
        home.load()


def test_per_names_a_fact_of_per_and_a_role_first_under_threads(home):
    home.repository_layer(OLD_TASK)
    home.machine_layer('[workflows.legacy.per]\nbogus = ["worker"]\n')
    with pytest.raises(settings.SettingsError, match="per.bogus is not a fact"):
        home.load()
    home.machine_layer('[workflows.legacy.per]\nthreads = ["push", "reviewer"]\n')
    with pytest.raises(settings.SettingsError, match="not a role"):
        home.load()


def test_waits_names_a_fact_of_the_facts(home):
    home.repository_layer(OLD_TASK)
    home.machine_layer('[workflows.legacy.waits]\nmerge = "nothing"\n')
    with pytest.raises(settings.SettingsError, match="not an attribute of the facts"):
        home.load()
    home.machine_layer('[workflows.legacy.waits]\nmerge = "needs_work"\n')
    assert home.load().workflow_value(None, "legacy", "waits") == {"merge": "needs_work"}


def test_the_old_tables_of_a_workflow_with_steps_are_settings(home):
    home.repository_layer(OLD_TASK)
    found = home.load()
    assert found.value("workflows.legacy.passes.checks") == ["passed"]
    assert found.value("workflows.legacy.on.base conflict") == "worker"       # the agent that resolves a conflict is a setting
    assert found.value("workflows.legacy.on.worker: round limit")["ask"] == {"one more round": "worker", "stop": "end"}


def test_on_entries_merge_one_by_one(home):
    home.repository_layer(OLD_TASK)
    home.machine_layer('[workflows.legacy.on]\n"checks: failed" = "reviewer"\n')
    loaded = home.load()
    assert loaded.value('workflows.legacy.on.checks: failed') == "reviewer"
    assert loaded.layer('workflows.legacy.on.checks: failed') == "machine"
    assert loaded.layer("workflows.legacy.on.reviewer: no_go") == "repository"


def test_a_limit_names_a_step_of_the_workflow(home):
    home.repository_layer(OLD_TASK)
    home.machine_layer('[workflows.legacy.limits]\nnonsense = 2\n')
    with pytest.raises(settings.SettingsError, match="limits.nonsense names a step"):
        home.load()


def test_every_step_needs_a_passes_entry(home):
    home.repository_layer(OLD_TASK)
    layer = home.machine_layer(f'[workflows.legacy]\nsteps = {steps_with("inspect")}\n[roles.inspect]\ninstruction = "roles/x.md"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    text = str(error.value)
    assert str(layer) in text and "workflows.legacy" in text and "'inspect'" in text and "passes" in text


def test_a_passes_entry_at_workflow_level_is_enough(home):
    home.repository_layer(OLD_TASK)
    home.machine_layer(f'[workflows.legacy]\nsteps = {steps_with("inspect")}\n[workflows.legacy.passes]\ninspect = ["fine"]\n'
                          '[roles.inspect]\ninstruction = "roles/x.md"\n')
    assert home.load().value("workflows.legacy.passes.inspect") == ["fine"]


def test_a_repository_that_drops_a_step_an_old_route_names_is_refused_with_its_name(home):
    steps = json.dumps([name for name in tomllib.loads(OLD_TASK)["workflows"]["legacy"]["steps"] if name != "worker"])
    text = f'{OLD_TASK}[repositories."o/r"]\npath = "/x"\n[repositories."o/r".workflows.legacy]\nsteps = {steps}\n'
    with pytest.raises(settings.SettingsError) as raised:
        settings.validate(home.machine, text)
    assert raised.value.repository == "o/r" and raised.value.key == 'workflows.legacy.on."reviewer: no_go"'


def test_recommended_route_checked(home):
    home.repository_layer(OLD_TASK)
    home.machine_layer('[workflows.legacy.on]\n"worker: round limit" = { ask = { "one more round" = "worker", "stop" = "end" }, recommended = "maybe" }\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "recommended" in str(error.value) and "worker: round limit" in str(error.value)
    home.machine_layer('[workflows.legacy.on]\n"worker: round limit" = { ask = { "one more round" = "worker", "stop" = "end" }, recommended = "stop" }\n')
    assert home.load().workflow_value("", "legacy", "on")["worker: round limit"]["recommended"] == "stop"
