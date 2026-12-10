"""The shipped `triage` role: its entry loads, and every verdict of the entry is named in its instruction."""
import tomllib
from pathlib import Path

from singlepane.engine import settings

ENGINE = Path(__file__).resolve().parents[2] / "singlepane" / "engine"


def role():
    return tomllib.loads((ENGINE / "defaults.toml").read_text())["roles"]["triage"]


def test_the_role_entry_loads_through_the_settings_loader():
    loaded = settings.load(None, machine_file="/nonexistent/machine.toml")
    assert loaded.value("roles.triage.verdicts") == ["confirmed", "disproved", "escalate"]
    assert loaded.value("roles.triage.writes_code") is False


def test_the_role_entry_is_read_only_and_names_its_verdicts():
    entry = role()
    assert entry["writes_code"] is False
    assert entry["verdicts"] == ["confirmed", "disproved", "escalate"]
    assert entry["passes"] == ["confirmed", "disproved"] and entry["rounds"] >= 1
    assert entry["models"] and entry["effort"]


def test_every_verdict_is_named_in_the_instruction():
    entry = role()
    text = (ENGINE / entry["instruction"]).read_text()
    for verdict in entry["verdicts"]:
        assert f"`{verdict}`" in text, verdict


def test_the_instruction_holds_the_data_of_confirmed():
    text = (ENGINE / role()["instruction"]).read_text()
    for key in ("cause", "reproduction", "test", "reason", "tasks", "title", "body"):
        assert f'"{key}"' in text, key


def test_triage_does_not_choose_the_outcome():
    """Where the tasks go is the orchestrator's: the data of `confirmed` has no `outcome`."""
    assert '"outcome"' not in (ENGINE / role()["instruction"]).read_text()
