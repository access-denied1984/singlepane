"""Engine providers and limits: the first model of a role whose provider is within its limits; `engine providers`."""
from datetime import datetime, timedelta, timezone

import pytest

from singlepane import cli
from singlepane.accounts import endpoint
from singlepane.accounts.usage import UsageError, Window, Windows
from singlepane.engine import providers, settings

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def windows(five, week, five_reset=2, week_reset=48):
    return Windows(Window(five, NOW + timedelta(hours=five_reset)), Window(week, NOW + timedelta(hours=week_reset)))


def load(tmp_path, machine=""):
    machine_file = tmp_path / "machine.toml"
    if machine:
        (tmp_path / "engine.toml").write_text(machine)
    return settings.load(None, machine_file)


def readers(**by_client):
    return {client: (reading if callable(reading) else (lambda *a, _r=reading, **k: _r)) for client, reading in by_client.items()}


def test_the_first_model_within_limits_is_picked(tmp_path):
    loaded = load(tmp_path)
    result = providers.choose("worker", loaded, NOW, readers(claude=windows(10, 10), codex=windows(0, 0)))
    assert isinstance(result, providers.Pick) and result.model == "claude:sonnet"


def test_the_first_model_over_limit_gives_the_second(tmp_path):
    loaded = load(tmp_path)
    result = providers.choose("worker", loaded, NOW, readers(claude=windows(90, 10), codex=windows(0, 0)))
    assert isinstance(result, providers.Pick) and result.model == "codex:terra"


def test_all_over_limit_waits_for_the_earliest_reset(tmp_path):
    loaded = load(tmp_path)
    result = providers.choose("worker", loaded, NOW, readers(claude=windows(90, 10, five_reset=3),
                                                                codex=windows(10, 96, week_reset=30)))
    assert isinstance(result, providers.Wait)
    assert result.until == NOW + timedelta(hours=3)
    assert "claude:sonnet" in result.reasons[0] and "codex:terra" in result.reasons[1]


def test_a_provider_over_both_windows_reopens_at_the_later_reset(tmp_path):
    loaded = load(tmp_path)
    result = providers.choose("worker", loaded, NOW, readers(claude=windows(90, 99, five_reset=3, week_reset=40),
                                                                codex=windows(100, 100, five_reset=5, week_reset=20)))
    assert result.until == NOW + timedelta(hours=20)


def test_thresholds_are_settings_per_window(tmp_path):
    loaded = load(tmp_path, '[providers.claude.limits]\nfive_hour_max = 95\nweekly_max = 20\n')
    assert providers.choose("worker", loaded, NOW, readers(claude=windows(90, 10), codex=windows(0, 0))).model == "claude:sonnet"
    assert providers.choose("worker", loaded, NOW, readers(claude=windows(10, 25), codex=windows(0, 0))).model == "codex:terra"


def test_a_banned_model_is_never_used(tmp_path):
    loaded = load(tmp_path, '[models]\nbanned = ["claude:sonnet"]\n')
    result = providers.choose("worker", loaded, NOW, readers(claude=windows(0, 0), codex=windows(0, 0)))
    assert result.model == "codex:terra"


def test_all_banned_waits_with_no_reset(tmp_path):
    loaded = load(tmp_path, '[models]\nbanned = ["claude:sonnet", "codex:terra"]\n')
    result = providers.choose("worker", loaded, NOW, readers(claude=windows(0, 0), codex=windows(0, 0)))
    assert isinstance(result, providers.Wait) and result.until is None and "banned" in result.reasons[0]


def test_an_unreadable_provider_is_closed_not_an_error(tmp_path):
    def broken(*args, **kwargs):
        raise UsageError("no network")

    loaded = load(tmp_path)
    result = providers.choose("worker", loaded, NOW, readers(claude=broken, codex=windows(0, 0)))
    assert result.model == "codex:terra"
    status = providers.status("worker", loaded, NOW, readers(claude=broken, codex=windows(0, 0)))
    assert "unreadable: no network" in status[0].reason


def test_a_provider_is_read_once_per_call(tmp_path):
    calls = []

    def reading(*args, **kwargs):
        calls.append(1)
        return windows(0, 0)

    loaded = load(tmp_path, '[roles.worker]\nmodels = ["claude:sonnet", "claude:opus"]\n')
    providers.status("worker", loaded, NOW, readers(claude=reading, codex=windows(0, 0)))
    assert len(calls) == 1


def test_the_config_dir_of_a_claude_provider_is_a_setting(tmp_path):
    seen = []
    loaded = load(tmp_path, '[providers.claude]\nconfig_dir = "~/.claude-alt"\n')
    providers.choose("worker", loaded, NOW, readers(claude=lambda config_dir: seen.append(config_dir) or windows(0, 0),
                                                       codex=windows(0, 0)))
    assert seen == ["~/.claude-alt"]


LOCAL = '[providers.qwen]\nkind = "local"\nprofile = "local-qwen"\nurl = "http://127.0.0.1:1/v1"\n' \
        '[roles.worker]\nmodels = ["qwen:q", "codex:terra"]\n'


def test_a_local_provider_is_open_while_its_endpoint_answers(tmp_path):
    loaded = load(tmp_path, LOCAL)
    up = readers(local=endpoint.Reading(True, "ok"), codex=windows(0, 0))
    assert providers.choose("worker", loaded, NOW, up).model == "qwen:q"
    down = readers(local=endpoint.Reading(False, "endpoint not answering (refused)"), codex=windows(0, 0))
    assert providers.choose("worker", loaded, NOW, down).model == "codex:terra"


def test_the_local_check_gets_the_url_and_timeout_of_the_settings(tmp_path):
    seen = []
    loaded = load(tmp_path, LOCAL.replace("profile", "timeout = 2\nprofile"))
    providers.choose("worker", loaded, NOW, readers(local=lambda pool: seen.append(pool) or endpoint.Reading(True, "ok"),
                                                       codex=windows(0, 0)))
    assert seen[0].check_url == "http://127.0.0.1:1/v1" and seen[0].check_timeout == 2


API = '[providers.router]\nkind = "api_key"\nprofile = "router"\nbudget = 10\nspent = {spent}\n' \
      '[roles.worker]\nmodels = ["router:m", "codex:terra"]\n'


def test_an_api_key_provider_is_open_under_its_budget(tmp_path):
    loaded = load(tmp_path, API.format(spent=3))
    assert providers.choose("worker", loaded, NOW, readers(codex=windows(0, 0))).model == "router:m"


def test_an_api_key_provider_over_its_budget_is_closed(tmp_path):
    loaded = load(tmp_path, API.format(spent=10))
    result = providers.choose("worker", loaded, NOW, readers(codex=windows(0, 0)))
    assert result.model == "codex:terra"
    assert "budget" in providers.status("worker", loaded, NOW, readers(codex=windows(0, 0)))[0].reason


def test_an_api_key_provider_without_a_budget_is_a_settings_error(tmp_path):
    loaded = load(tmp_path, '[providers.router]\nkind = "api_key"\nprofile = "router"\n[roles.worker]\nmodels = ["router:m"]\n')
    with pytest.raises(settings.SettingsError, match="providers.router.budget"):
        providers.choose("worker", loaded, NOW, readers())


def test_a_subscription_without_limits_is_a_settings_error(tmp_path):
    loaded = load(tmp_path, '[providers.pro]\nkind = "subscription"\nprofile = "p"\nclient = "claude"\n'
                            '[roles.worker]\nmodels = ["pro:m"]\n')
    with pytest.raises(settings.SettingsError, match="providers.pro.limits"):
        providers.choose("worker", loaded, NOW, readers(claude=windows(0, 0)))


def test_an_unknown_role_is_a_settings_error(tmp_path):
    with pytest.raises(settings.SettingsError, match="no role"):
        providers.choose("nobody", load(tmp_path), NOW, readers())


def test_the_command_prints_each_model_and_the_pick(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(providers, "READERS", readers(claude=windows(90, 10, five_reset=3), codex=windows(0, 0)))
    monkeypatch.setattr(providers, "now", lambda: NOW)
    code = cli.run(["--config", str(tmp_path / "machine.toml"), "engine", "providers", "--role", "worker"])
    out = capsys.readouterr().out
    assert code == 0
    assert "claude:sonnet  closed" in out and "5h window at 90%" in out
    assert "codex:terra  open" in out
    assert "worker: codex:terra" in out


def test_the_command_prints_the_wait_and_exits_one(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(providers, "READERS", readers(claude=windows(90, 10, five_reset=3), codex=windows(95, 10, five_reset=4)))
    monkeypatch.setattr(providers, "now", lambda: NOW)
    code = cli.run(["--config", str(tmp_path / "machine.toml"), "engine", "providers", "--role", "reviewer"])
    out = capsys.readouterr().out
    assert code == 1
    assert "reviewer: wait until 2026-12-04 15:00 UTC" in out
