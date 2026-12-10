"""The shipped `triage` role: its entry loads and is read-only."""
from vataga import shipped
import tomllib
from pathlib import Path

from vataga.engine import settings

SHIPPED = Path(__file__).resolve().parents[2] / "vataga" / "shipped"


def role():
    return tomllib.loads((SHIPPED / "defaults.toml").read_text())["roles"]["triage"]


def test_the_role_entry_loads_through_the_settings_loader():
    loaded = settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR)
    assert loaded.value("roles.triage.verdicts") == ["confirmed", "disproved", "escalate"]
    assert loaded.value("roles.triage.writes_code") is False


def test_the_role_entry_is_read_only_and_names_its_verdicts():
    entry = role()
    assert entry["writes_code"] is False
    assert entry["verdicts"] == ["confirmed", "disproved", "escalate"]
    assert entry["passes"] == ["confirmed", "disproved"] and entry["rounds"] >= 1
    assert entry["models"] and entry["effort"]
