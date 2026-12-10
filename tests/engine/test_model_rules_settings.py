"""Settings of provider groups and model rules: refused at load, read as `Rule`s, and the group facts."""
from datetime import datetime, timedelta, timezone

import pytest

from vataga import shipped
from vataga.accounts.usage import Window, Windows
from vataga.engine import cel, choice_facts, model_rules, providers, settings

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
MACHINE = """
[providers.alpha]
kind = "subscription"
client = "claude"
config_dir = "~/.claude-a"
[providers.beta]
kind = "local"
url = "http://127.0.0.1:1/v1"
timeout = 2
[providers.gamma]
kind = "subscription"
client = "claude"
config_dir = "~/.codex-g"
"""


def load(tmp_path, extra=""):
    (tmp_path / "engine.toml").write_text(MACHINE + extra)
    return settings.load(None, tmp_path / "machine.toml", shipped=shipped.DIR)


def refused(tmp_path, extra, path, word):
    with pytest.raises(settings.SettingsError) as raised:
        load(tmp_path, extra)
    assert raised.value.path == path
    assert word in str(raised.value)


def rule(body, name="r"):
    return f"\n[model_rules.{name}]\n{body}\n"


@pytest.mark.parametrize("body, path, word", [
    ('action = "shuffle"\nmodels = ["alpha:x"]', "model_rules.r.action", "action"),
    ('action = "replace"', "model_rules.r.action", "models"),
    ('action = "replace"\nmodels = ["alpha"]', "model_rules.r.models", "provider:model"),
    ('action = "replace"\nmodels = ["nope:x"]', "model_rules.r.models", "nope"),
    ('action = "remove"\nmodels = ["alpha:x"]\nroles = ["ghost"]', "model_rules.r.roles", "ghost"),
    ('action = "remove"\nmodels = ["alpha:x"]\nwhen = "hour >"', "model_rules.r.when", "when"),
    ('action = "remove"\nmodels = ["alpha:x"]\nwhen = "hour"', "model_rules.r.when", "bool"),
    ('action = "remove"\nmodels = ["alpha:x"]\nwhen = "checks == \'pass\'"', "model_rules.r.when", "checks"),
    ('action = "remove"\nmodels = ["alpha:x"]\nwhen = "used_min(\'nogroup\', \'week\') > 1"', "model_rules.r.when", "nogroup"),
    ('action = "order"', "model_rules.r.action", "by"),
    ('action = "order"\nby = "used"', "model_rules.r.by", "used"),
    ('action = "order"\nby = "started"', "model_rules.r.by", "started"),
    ('action = "order"\nby = "ghost"', "model_rules.r.by", "ghost"),
    ('action = "order"\nby = "running"\ndirection = "sideways"', "model_rules.r.direction", "asc, desc"),
    ('action = "share"', "model_rules.r.action", "weights"),
    ('action = "share"\nweights = { alpha = 0 }', "model_rules.r.weights.alpha", "alpha"),
    ('action = "share"\nweights = { ghost = 1 }', "model_rules.r.weights.ghost", "ghost"),
    ('action = "share"\nweights = { alpha = 1 }\nwindow_hours = 0', "model_rules.r.window_hours", "window_hours"),
])
def test_a_rule_is_refused(tmp_path, body, path, word):
    refused(tmp_path, rule(body), path, word)


def test_a_group_member_must_be_a_provider(tmp_path):
    refused(tmp_path, '\n[provider_groups]\ng = ["alpha", "ghost"]\n', "provider_groups.g", "ghost")


def test_rules_load_sorted_by_order_then_name(tmp_path):
    loaded = load(tmp_path, rule('action = "append"\nmodels = ["alpha:x"]\norder = 2', "b")
                  + rule('action = "append"\nmodels = ["alpha:x"]\norder = 1', "z")
                  + rule('action = "prepend"\nmodels = ["beta:y"]\norder = 2', "a"))
    found = model_rules.rules(loaded)
    assert [r.name for r in found] == ["z", "a", "b"]
    assert found[0].when == "true" and found[0].roles == ("*",) and found[1].action == "prepend"
    assert found[1].models == ("beta:y",)


def test_shipped_settings_have_no_rules(tmp_path):
    loaded = settings.load(None, tmp_path / "machine.toml", shipped=shipped.DIR)
    assert model_rules.rules(loaded) == [] and loaded.names("provider_groups") == []


def test_action_keys():
    assert {key: model_rules.ACTION_KEYS[key] for key in ("replace", "prepend", "append", "remove")} == {
        key: ("models",) for key in ("replace", "prepend", "append", "remove")}


def env_of(loaded, tmp_path, weeks):
    state = tmp_path / "state"
    for provider, week in weeks.items():
        providers.record_reading(state, provider, Windows(Window(10, NOW + timedelta(hours=2)), Window(week, NOW + timedelta(hours=48))), NOW)
    stored = providers.stored_readings(state, NOW)
    return choice_facts.ChoiceEnv(choice_facts.Recorded(loaded, NOW, stored), "worker", NOW)


def test_group_facts(tmp_path):
    loaded = load(tmp_path, '\n[provider_groups]\ng = ["alpha", "beta", "gamma"]\nnone = ["beta"]\n')
    env = env_of(loaded, tmp_path, {"alpha": 50, "gamma": 90})
    assert [env.call(name, ("g", "week")) for name in ("used_min", "used_avg", "used_max")] == [50, 70, 90]
    assert [env.call(name, ("none", "week")) for name in ("used_min", "used_avg", "used_max")] == [None] * 3
    expr = cel.parse("used_min('none', 'week') < 5")
    cel.check(expr, choice_facts.ChoiceScope(loaded))
    assert cel.evaluate(expr, env) is False


def test_a_rules_table_matches_the_schema_file():
    import json
    assert json.loads(settings.SCHEMA_FILE.read_text()) == settings.schema()
    assert "model_rules" in settings.schema()["properties"] and "provider_groups" in settings.schema()["properties"]


def test_order_and_share_rules_load(tmp_path):
    loaded = load(tmp_path, rule('action = "order"\nby = "running"\ndirection = "desc"', "o")
                  + rule('action = "share"\nweights = { alpha = 3, gamma = 1 }\nwindow_hours = 6', "s"))
    found = {r.name: r for r in model_rules.rules(loaded)}
    assert (found["o"].by, found["o"].direction) == ("running", "desc")
    assert dict(found["s"].weights) == {"alpha": 3, "gamma": 1} and found["s"].window_hours == 6
    assert found["o"].window_hours == 24 and found["o"].direction == "desc" and found["s"].direction == "asc"
