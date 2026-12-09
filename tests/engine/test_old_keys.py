"""The old workflow keys (`steps`, `on`, `passes`, `per`, `waits`, `limits`): their leaves are still read by the settings (they go with 48c);
the validation of their references went with the old path (SP-376)."""
import pytest

from singlepane.engine import settings
from tests.engine.test_settings import Home

OLD = """
[workflows.legacy]
steps = ["take task", "worker", "checks"]
[workflows.legacy.passes]
checks = ["passed"]
[workflows.legacy.on]
"base conflict" = "worker"
"reviewer: no_go" = "worker"
"worker: round limit" = { ask = { "one more round" = "worker", "stop" = "end" } }
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    monkeypatch.delenv("HARNESS_CONFIG", raising=False)
    return Home(tmp_path)


def test_the_old_per_head_is_refused_with_the_key_that_replaces_it(home):
    home.repository_layer('[workflows.task]\nper_head = ["reviewer"]\n')
    with pytest.raises(settings.SettingsError, match=r"per_head moved to workflows\.task\.per\.head"):
        home.load()


def test_the_old_tables_are_settings_leaves(home):
    home.repository_layer(OLD)
    found = home.load()
    assert found.value("workflows.legacy.passes.checks") == ["passed"]
    assert found.value("workflows.legacy.on.base conflict") == "worker"
    assert found.value("workflows.legacy.on.worker: round limit")["ask"] == {"one more round": "worker", "stop": "end"}


def test_on_entries_merge_one_by_one(home):
    home.repository_layer(OLD)
    home.machine_layer('[workflows.legacy.on]\n"checks: failed" = "reviewer"\n')
    loaded = home.load()
    assert loaded.layer('workflows.legacy.on.checks: failed') == "machine"
    assert loaded.layer("workflows.legacy.on.reviewer: no_go") == "repository"
