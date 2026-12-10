"""Engine providers and limits: the first model of a role whose provider is within its limits; `engine providers`."""
from vataga import shipped
import json
from datetime import datetime, timedelta, timezone

import pytest

from vataga import cli
from vataga.accounts import endpoint
from vataga.accounts.usage import Credits as usage_credits, UsageError, Window, Windows
from vataga.engine import providers, settings

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def windows(five, week, five_reset=2, week_reset=48):
    return Windows(Window(five, NOW + timedelta(hours=five_reset)), Window(week, NOW + timedelta(hours=week_reset)))


def load(tmp_path, machine=""):
    machine_file = tmp_path / "machine.toml"
    if machine:
        (tmp_path / "engine.toml").write_text(machine)
    return settings.load(None, machine_file, shipped=shipped.DIR)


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


LOCAL = '[providers.qwen]\nkind = "local"\ntimeout = 5\nurl = "http://127.0.0.1:1/v1"\n' \
        '[roles.worker]\nmodels = ["qwen:q", "codex:terra"]\n'


def test_a_local_provider_is_open_while_its_endpoint_answers(tmp_path):
    loaded = load(tmp_path, LOCAL)
    up = readers(local=endpoint.Reading(True, "ok"), codex=windows(0, 0))
    assert providers.choose("worker", loaded, NOW, up).model == "qwen:q"
    down = readers(local=endpoint.Reading(False, "endpoint not answering (refused)"), codex=windows(0, 0))
    assert providers.choose("worker", loaded, NOW, down).model == "codex:terra"


def test_the_local_check_gets_the_url_and_timeout_of_the_settings(tmp_path):
    seen = []
    loaded = load(tmp_path, LOCAL.replace("timeout = 5", "timeout = 2"))
    providers.choose("worker", loaded, NOW, readers(local=lambda pool: seen.append(pool) or endpoint.Reading(True, "ok"),
                                                       codex=windows(0, 0)))
    assert seen[0].check_url == "http://127.0.0.1:1/v1" and seen[0].check_timeout == 2


API = '[providers.router]\nkind = "api_key"\nbudget = 10\nspent = {spent}\n' \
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
    loaded = load(tmp_path, '[providers.router]\nkind = "api_key"\n[roles.worker]\nmodels = ["router:m"]\n')
    with pytest.raises(settings.SettingsError, match="providers.router.budget"):
        providers.choose("worker", loaded, NOW, readers())


def test_a_subscription_without_limits_is_a_settings_error(tmp_path):
    loaded = load(tmp_path, '[providers.pro]\nkind = "subscription"\nclient = "claude"\n'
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


def codex_reading(credits, five=100, week=10, five_reset=3, week_reset=48):
    return windows(five, week, five_reset, week_reset).under("deny") if credits is None else \
        Windows(Window(five, NOW + timedelta(hours=five_reset)), Window(week, NOW + timedelta(hours=week_reset)), credits=credits)


CODEX_ONLY = '[roles.worker]\nmodels = ["codex:terra"]\n'


def test_out_of_plan_with_credits_denied_is_closed_until_the_blocking_window_resets(tmp_path):
    credits = usage_credits(ordinary_allowed=False, reached_type="primary", has_credits=True)
    loaded = load(tmp_path, CODEX_ONLY)
    result = providers.choose("worker", loaded, NOW, readers(codex=codex_reading(credits, five=40, week=40)))
    assert isinstance(result, providers.Wait) and "credits not allowed" in result.reasons[0]
    assert result.until == NOW + timedelta(hours=48)    # nothing is over its max: the later reset blocks


def test_out_of_plan_with_credits_allowed_and_left_is_open(tmp_path):
    credits = usage_credits(ordinary_allowed=False, reached_type="primary", has_credits=True)
    loaded = load(tmp_path, CODEX_ONLY + '[providers.codex]\ncredits = "allow"\n')
    assert providers.choose("worker", loaded, NOW, readers(codex=codex_reading(credits))).model == "codex:terra"


def test_credits_allowed_but_none_left_is_closed(tmp_path):
    credits = usage_credits(ordinary_allowed=False, reached_type="primary", has_credits=False)
    loaded = load(tmp_path, CODEX_ONLY + '[providers.codex]\ncredits = "allow"\n')
    assert isinstance(providers.choose("worker", loaded, NOW, readers(codex=codex_reading(credits))), providers.Wait)


def test_a_reached_spend_control_is_closed_under_allow(tmp_path):
    credits = usage_credits(ordinary_allowed=False, reached_type="primary", has_credits=True, spend_control_reached=True)
    loaded = load(tmp_path, CODEX_ONLY + '[providers.codex]\ncredits = "allow"\n')
    result = providers.choose("worker", loaded, NOW, readers(codex=codex_reading(credits)))
    assert isinstance(result, providers.Wait) and "spend control" in result.reasons[0]


def test_credits_must_be_deny_or_allow(tmp_path):
    with pytest.raises(settings.SettingsError, match="providers.codex.credits"):
        load(tmp_path, '[providers.codex]\ncredits = "maybe"\n')


def test_a_model_of_an_undefined_provider_is_a_settings_error(tmp_path):
    loaded = load(tmp_path)
    loaded.values["roles.worker.models"] = (["ghost:m"], "shipped")     # bypasses the load-time check
    with pytest.raises(settings.SettingsError, match="no provider 'ghost'"):
        providers.choose("worker", loaded, NOW, readers())


def test_the_schema_says_spent_is_entered_by_hand():
    assert "by hand" in settings.schema()["properties"]["providers"]["additionalProperties"]["properties"]["spent"]["description"]


def test_a_local_provider_without_a_timeout_is_a_settings_error(tmp_path):
    loaded = load(tmp_path, LOCAL.replace("timeout = 5\n", ""))
    with pytest.raises(settings.SettingsError, match="providers.qwen.timeout"):
        providers.choose("worker", loaded, NOW, readers(local=endpoint.Reading(True, "ok"), codex=windows(0, 0)))


def test_an_api_key_provider_without_spent_is_a_settings_error(tmp_path):
    loaded = load(tmp_path, API.replace("spent = {spent}\n", "").format())
    with pytest.raises(settings.SettingsError, match="providers.router.spent"):
        providers.choose("worker", loaded, NOW, readers(codex=windows(0, 0)))


def test_a_codex_provider_without_credits_is_a_settings_error(tmp_path):
    loaded = load(tmp_path, '[providers.plus]\nkind = "subscription"\nclient = "codex"\n'
                            '[providers.plus.limits]\nfive_hour_max = 85\nweekly_max = 95\nweekly_buffer = 10\n'
                            '[roles.worker]\nmodels = ["plus:m"]\n')
    with pytest.raises(settings.SettingsError, match="providers.plus.credits"):
        providers.choose("worker", loaded, NOW, readers(codex=windows(0, 0)))


def test_nothing_is_banned_by_a_shipped_setting_and_an_empty_ban_list_is_valid(tmp_path):
    assert load(tmp_path).value("models.banned") == []
    assert load(tmp_path, "[models]\nbanned = []\n").value("models.banned") == []


def test_provider_status_reads_one_provider_whatever_the_roles(tmp_path):
    loaded = load(tmp_path)
    verdict = providers.provider_status(loaded, "claude", NOW, readers(claude=windows(90, 10)))
    assert not verdict.open and verdict.reopens == NOW + timedelta(hours=2)
    assert providers.provider_status(loaded, "codex", NOW, readers(codex=windows(0, 0))).open


def test_provider_status_closes_a_provider_with_a_missing_field(tmp_path):
    loaded = load(tmp_path, '[providers.mine]\nkind = "local"\n')
    verdict = providers.provider_status(loaded, "mine", NOW, readers())
    assert not verdict.open and verdict.reason.startswith("incomplete: ")
    assert providers.choose("worker", loaded, NOW, readers(claude=windows(10, 10), codex=windows(0, 0))).model == "claude:sonnet"


def test_provider_status_closes_an_unreadable_provider(tmp_path):
    def broken(*args, **kwargs):
        raise UsageError("no usage file")
    verdict = providers.provider_status(load(tmp_path), "claude", NOW, readers(claude=broken))
    assert not verdict.open and verdict.reason.startswith("unreadable: ")


def readings_of(state):
    path = state / "providers.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def claude_readings(state):
    return [r for r in readings_of(state) if r["provider"] == "claude"]


def test_reading_recorded_once_per_interval(tmp_path):
    loaded = load(tmp_path)
    state, found = tmp_path / "state", readers(claude=windows(10, 20), codex=windows(0, 0))
    providers.choose("worker", loaded, NOW, found, state=state)
    providers.choose("worker", loaded, NOW + timedelta(seconds=100), found, state=state)
    assert len(claude_readings(state)) == 1
    providers.choose("worker", loaded, NOW + timedelta(seconds=400), found, state=state)
    lines = claude_readings(state)
    assert [r["at"] for r in lines] == [NOW.isoformat(), (NOW + timedelta(seconds=400)).isoformat()]
    assert lines[0] == {"at": NOW.isoformat(), "provider": "claude", "five_hour": 10, "week": 20,
                        "five_hour_resets": (NOW + timedelta(hours=2)).isoformat(), "week_resets": (NOW + timedelta(hours=48)).isoformat()}


def test_readings_cut_to_keep(tmp_path):
    state = tmp_path / "state"
    old, recent = NOW - timedelta(days=130), NOW - timedelta(days=10)
    providers.record_reading(state, "claude", windows(1, 1), old)
    providers.record_reading(state, "claude", windows(2, 2), recent, interval=300, keep=120)
    providers.record_reading(state, "claude", windows(3, 3), NOW, interval=300, keep=120)
    assert [r["five_hour"] for r in readings_of(state)] == [2, 3]


def counting(reading_of_call):
    calls = []

    def reader(*args, **kwargs):
        calls.append(args)
        return reading_of_call(len(calls))
    return reader, calls


def test_fresh_reading_reused_without_running_reader(tmp_path):
    loaded, state = load(tmp_path), tmp_path / "state"
    providers.record_reading(state, "claude", windows(10, 20), NOW)
    reader, calls = counting(lambda n: windows(99, 99))
    verdicts = providers.status("worker", loaded, NOW + timedelta(seconds=60), readers(claude=reader, codex=windows(0, 0)), state=state)
    assert calls == [] and verdicts[0].open


def test_old_reading_runs_reader_and_records(tmp_path):
    loaded, state = load(tmp_path), tmp_path / "state"
    providers.record_reading(state, "claude", windows(10, 20), NOW)
    reader, calls = counting(lambda n: windows(30, 20))
    later = NOW + timedelta(seconds=400)
    providers.status("worker", loaded, later, readers(claude=reader, codex=windows(0, 0)), state=state)
    assert len(calls) == 1
    assert [r["five_hour"] for r in claude_readings(state)] == [10, 30]


def test_passed_reset_time_runs_reader(tmp_path):
    loaded, state = load(tmp_path), tmp_path / "state"
    providers.record_reading(state, "claude", windows(90, 20, five_reset=0.01), NOW)
    reader, calls = counting(lambda n: windows(0, 20))
    verdicts = providers.status("worker", loaded, NOW + timedelta(seconds=60), readers(claude=reader, codex=windows(0, 0)), state=state)
    assert len(calls) == 1 and verdicts[0].open


def test_failed_read_not_reused(tmp_path):
    loaded, state = load(tmp_path), tmp_path / "state"

    def fail(n):
        raise UsageError("boom")
    reader, calls = counting(fail)
    found = readers(claude=reader, codex=windows(0, 0))
    providers.status("worker", loaded, NOW, found, state=state)
    providers.status("worker", loaded, NOW + timedelta(seconds=10), found, state=state)
    assert len(calls) == 2 and claude_readings(state) == []


def test_no_state_reads_every_time(tmp_path):
    loaded = load(tmp_path)
    reader, calls = counting(lambda n: windows(10, 20))
    found = readers(claude=reader, codex=windows(0, 0))
    providers.status("worker", loaded, NOW, found)
    providers.status("worker", loaded, NOW + timedelta(seconds=10), found)
    assert len(calls) == 2


def test_zero_setting_reads_every_time(tmp_path):
    loaded, state = load(tmp_path, "[report]\nreading_reuse = 0\n"), tmp_path / "state"
    providers.record_reading(state, "claude", windows(10, 20), NOW)
    reader, calls = counting(lambda n: windows(10, 20))
    providers.status("worker", loaded, NOW + timedelta(seconds=10), readers(claude=reader, codex=windows(0, 0)), state=state)
    assert len(calls) == 1


def test_three_choices_in_a_minute_read_each_provider_once(tmp_path):
    loaded = load(tmp_path, '[providers.claude2]\nkind = "subscription"\nclient = "claude"\nconfig_dir = "~/.claude2"\n'
                  '[providers.claude2.limits]\nfive_hour_max = 80\nweekly_max = 80\nweekly_buffer = 10\n'
                  '[roles.worker]\nmodels = ["claude:sonnet", "claude2:sonnet"]\n')
    state = tmp_path / "state"
    reader, calls = counting(lambda n: windows(10, 10))
    found = readers(claude=reader, codex=windows(0, 0))
    for seconds in (0, 20, 40):
        providers.choose("worker", loaded, NOW + timedelta(seconds=seconds), found, state=state)
    assert len(calls) == 2


def test_closed_by_cached_reading_reports_reopen_time(tmp_path):
    loaded, state = load(tmp_path), tmp_path / "state"
    found = readers(claude=windows(90, 10, five_reset=3), codex=windows(0, 0))
    live = providers.status("worker", loaded, NOW, found, state=state)[0]
    reader, calls = counting(lambda n: windows(0, 0))
    cached = providers.status("worker", loaded, NOW + timedelta(seconds=30), readers(claude=reader, codex=windows(0, 0)), state=state)[0]
    assert calls == [] and not cached.open
    assert (cached.reason, cached.reopens) == (live.reason, live.reopens) and cached.reopens == NOW + timedelta(hours=3)


def test_a_cached_codex_reading_keeps_its_credits_state(tmp_path):
    credits = usage_credits(ordinary_allowed=False, reached_type="primary", has_credits=True)
    loaded, state = load(tmp_path, CODEX_ONLY + '[providers.codex]\ncredits = "allow"\n'), tmp_path / "state"
    providers.status("worker", loaded, NOW, readers(codex=codex_reading(credits, five=40, week=40)), state=state)
    reader, calls = counting(lambda n: windows(0, 0))
    verdict = providers.status("worker", loaded, NOW + timedelta(seconds=30), readers(codex=reader), state=state)[0]
    assert calls == [] and verdict.open and verdict.reason == "on credits"


# --- model rules named in the command and kept out of the way without them ------------------------------------------------------

RULE = '[model_rules.night]\nwhen = "role == \'worker\'"\naction = "prepend"\nmodels = ["codex:terra"]\n'


def test_engine_providers_prints_rules_and_notes(tmp_path):
    loaded = load(tmp_path, RULE + '[model_rules.gone]\nwhen = "has_reading(\'claude\') && used(\'claude\', \'week\') > 50"\n'
                  'action = "remove"\nmodels = ["codex:terra"]\n')
    lines = []
    providers.report(["worker"], loaded, lines.append, readers(claude=windows(10, 10), codex=windows(0, 0)), state=tmp_path / "state")
    assert "rules: night" in lines
    assert lines[-1] == "worker: codex:terra"


def test_report_prints_a_note_for_a_rule_with_no_reading(tmp_path):
    loaded = load(tmp_path, '[model_rules.cold]\nwhen = "used(\'claude\', \'week\') > 50"\naction = "remove"\nmodels = ["codex:terra"]\n')
    lines = []
    providers.report(["worker"], loaded, lines.append, readers(claude=windows(10, 10), codex=windows(0, 0)), state=tmp_path / "state")
    assert any("not evaluated" in line and "claude" in line for line in lines), lines
    assert not any(line.startswith("rules:") for line in lines)


def test_without_rules_the_output_is_unchanged(tmp_path):
    loaded = load(tmp_path)
    state = tmp_path / "state"
    providers.record_reading(state, "claude", windows(99, 99), NOW - timedelta(minutes=1))      # stale, conflicts with the live reader
    plain, with_state = [], []
    live = readers(claude=windows(10, 10), codex=windows(0, 0))
    providers.report(["worker"], loaded, plain.append, live)
    providers.report(["worker"], loaded, with_state.append, live, state=state)
    assert plain == with_state
    assert plain[-1] == "worker: claude:sonnet" and not any(line.startswith("rules:") for line in plain)


def test_report_evaluates_rules_once(tmp_path, monkeypatch):
    loaded = load(tmp_path, RULE)
    real, calls = providers.plan, []

    def spy(*args, **kwargs):
        calls.append(1)
        edited = real(*args, **kwargs)
        return edited if len(calls) == 1 else __import__("vataga.engine.model_rules", fromlist=["Edited"]).Edited(["claude:sonnet"], (), ())
    monkeypatch.setattr(providers, "plan", spy)
    lines = []
    providers.report(["worker"], loaded, lines.append, readers(claude=windows(10, 10), codex=windows(0, 0)), state=tmp_path / "state")
    assert len(calls) == 1
    assert "rules: night" in lines and lines[-1] == "worker: codex:terra" and any("codex:terra  open" in l for l in lines)
