"""The Tailscale Funnel: the command lines and the reconcile on daemon start."""
from vataga import shipped
from types import SimpleNamespace

import pytest

from vataga.engine import funnel, settings


@pytest.fixture
def loaded(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def enable(tmp_path, value):
    (tmp_path / "engine.toml").write_text(f"[funnel]\nenabled = {value}\nport = 9443\n[api]\npublic_port = 9000\n")
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def test_argv_lists(loaded):
    assert funnel.argv("on", loaded) == ["tailscale", "funnel", "--bg", "--https=8443", "http://127.0.0.1:8766"]
    assert funnel.argv("off", loaded) == ["tailscale", "funnel", "--https=8443", "off"]
    assert funnel.argv("status", loaded) == ["tailscale", "funnel", "status"]
    with pytest.raises(ValueError):
        funnel.argv("bogus", loaded)


def test_argv_follows_the_settings(tmp_path):
    loaded = enable(tmp_path, "true")
    assert funnel.argv("on", loaded)[3:] == ["--https=9443", "http://127.0.0.1:9000"]


@pytest.mark.parametrize("value, action", [("true", "on"), ("false", "off")])
def test_reconcile_runs_on_or_off_by_the_setting(tmp_path, value, action):
    loaded, ran = enable(tmp_path, value), []
    funnel.reconcile(loaded, lambda command: ran.append(command) or SimpleNamespace(returncode=0))
    assert ran == [funnel.argv(action, loaded)]


def test_the_funnel_is_off_by_default(loaded):
    assert loaded.value("funnel.enabled") is False and loaded.value("funnel.port") == 8443
    ran = []
    funnel.reconcile(loaded, ran.append)
    assert ran == [funnel.argv("off", loaded)]


def test_funnel_keys_are_machine_layer_only(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    repo = tmp_path / "repo"
    (repo / "engine").mkdir(parents=True)
    (repo / "engine" / "acme.toml").write_text("[funnel]\nenabled = true\n")
    (tmp_path / "machine.toml").write_text(f'config_repo = "{repo}"\n')
    with pytest.raises(settings.SettingsError, match="funnel.enabled"):
        settings.load("acme", machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def test_the_daemon_logs_a_failing_tailscale_and_goes_on(tmp_path):
    from vataga.engine import daemon
    logged = []
    found = SimpleNamespace(loaded=settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR), log=logged.append,
                            funnel_run=lambda command: SimpleNamespace(returncode=1, stderr="not logged in", stdout=""))
    daemon.Daemon.reconcile_funnel(found)
    assert logged and "not logged in" in logged[0]

    def missing(command):
        raise FileNotFoundError("tailscale")
    found.funnel_run = missing
    daemon.Daemon.reconcile_funnel(found)
    assert "tailscale" in logged[1]
