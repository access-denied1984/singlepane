import sys

import pytest


def test_entry_point_resolves_string_and_table(tmp_path, monkeypatch):
    from agent_harness.ports.registry import Registry, SecretReader

    (tmp_path / "fake_adapter.py").write_text(
        "class Adapter:\n"
        "    def __init__(self, settings, secrets):\n"
        "        self.settings = settings\n"
        "        self.secret = secrets.read(settings['secret_file']) if 'secret_file' in settings else None\n"
    )
    dist = tmp_path / "fake_adapter-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Name: fake-adapter\nVersion: 1.0\n")
    (dist / "entry_points.txt").write_text("[harness.adapters]\ntracker.fake = fake_adapter:Adapter\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    secret = tmp_path / "token"
    secret.write_text("test-token\n")
    registry = Registry()
    first = registry.build("tracker", "fake", SecretReader())
    assert first.settings == {}
    second = registry.build("tracker", {"adapter": "fake", "secret_file": str(secret), "timeout": 3}, SecretReader())
    assert second.settings == {"secret_file": str(secret), "timeout": 3}
    assert second.secret == "test-token"
    sys.modules.pop("fake_adapter", None)


def test_unknown_adapter_is_clear():
    from agent_harness.ports.registry import Registry, SecretReader
    with pytest.raises(ValueError, match="tracker.missing"):
        Registry().build("tracker", "missing", SecretReader())


@pytest.mark.parametrize("setting", [{}, {"adapter": ""}, 3])
def test_invalid_setting_is_rejected(setting):
    from agent_harness.ports.registry import Registry
    with pytest.raises(ValueError, match="adapter"):
        Registry().resolve("tracker", setting)


def test_missing_secret_file_propagates_error(tmp_path):
    from agent_harness.ports.registry import SecretReader
    with pytest.raises(FileNotFoundError):
        SecretReader().read(str(tmp_path / "missing"))
