"""The `choice` scope of model rules: facts over recorded readings, never a reader."""
from datetime import datetime, timedelta, timezone

import pytest

from vataga import shipped
from vataga.accounts.usage import Credits, Window, Windows
from vataga.engine import cel, choice_facts, fact_registry, providers, settings

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)      # a Friday
MACHINE = """
[providers.claude-personal]
kind = "subscription"
client = "claude"
config_dir = "~/.claude-personal"
[providers.claude-personal.limits]
five_hour_max = 85
weekly_max = 95
weekly_buffer = 10

[providers.box]
kind = "local"
url = "http://127.0.0.1:1/v1"
timeout = 2
"""


def windows(five, week, five_reset=2, week_reset=48, credits=None):
    return Windows(Window(five, NOW + timedelta(hours=five_reset)), Window(week, NOW + timedelta(hours=week_reset)), credits=credits)


def load(tmp_path, extra=""):
    (tmp_path / "engine.toml").write_text(MACHINE + extra)
    return settings.load(None, tmp_path / "machine.toml", shipped=shipped.DIR)


def env_of(loaded, tmp_path, records=(), role="worker", now_=NOW, record=True):
    state = tmp_path / "state"
    for provider, reading in records:
        providers.record_reading(state, provider, reading, NOW)
    stored = providers.stored_readings(state, now_) if record else None
    return choice_facts.ChoiceEnv(choice_facts.Recorded(loaded, now_, stored), role, now_)


def run(text, loaded, env):
    expr = cel.parse(text)
    cel.check(expr, choice_facts.ChoiceScope(loaded))
    return cel.evaluate(expr, env)


def test_used_reads_the_recorded_window(tmp_path):
    loaded = load(tmp_path)
    env = env_of(loaded, tmp_path, [("claude-personal", windows(40, 70))])
    assert run("used('claude-personal', 'five_hour') == 40", loaded, env) is True
    assert env.call("used", ("claude-personal", "five_hour")) == 40
    assert env.call("used", ("claude-personal", "week")) == 70
    assert env.call("has_reading", ("claude-personal",)) is True


def test_a_reset_window_counts_as_zero(tmp_path):
    loaded = load(tmp_path)
    env = env_of(loaded, tmp_path, [("claude-personal", windows(40, 70, five_reset=-1))])
    assert env.call("used", ("claude-personal", "five_hour")) == 0
    assert env.call("used", ("claude-personal", "week")) == 70


def test_used_is_null_for_local_and_unrecorded(tmp_path):
    loaded = load(tmp_path)
    env = env_of(loaded, tmp_path)
    for provider in ("box", "claude-personal"):
        assert env.call("used", (provider, "week")) is None
        assert env.call("has_reading", (provider,)) is False


def test_open_follows_the_verdict_over_the_record(tmp_path):
    loaded = load(tmp_path)
    assert env_of(loaded, tmp_path, [("claude-personal", windows(10, 96))]).call("open", ("claude-personal",)) is False
    assert env_of(loaded, tmp_path / "b", [("claude-personal", windows(10, 10))]).call("open", ("claude-personal",)) is True
    assert env_of(loaded, tmp_path / "c").call("open", ("claude-personal",)) is False
    assert env_of(loaded, tmp_path / "d", record=False).call("open", ("claude-personal",)) is False


def test_credits_allowed_reads_the_setting(tmp_path):
    loaded = load(tmp_path, '[providers.codex]\ncredits = "allow"\n')
    env = env_of(loaded, tmp_path)
    assert env.call("credits_allowed", ("codex",)) is True
    assert env.call("credits_allowed", ("claude-personal",)) is False
    other = tmp_path / "x"
    other.mkdir()
    assert env_of(load(other), other).call("credits_allowed", ("codex",)) is False


def test_on_credits(tmp_path):
    loaded = load(tmp_path)
    past = Credits(ordinary_allowed=False, reached_type="primary", has_credits=True)
    assert env_of(loaded, tmp_path, [("codex", windows(100, 10, credits=past))]).call("on_credits", ("codex",)) is True
    within = windows(10, 10, credits=Credits())
    assert env_of(loaded, tmp_path / "b", [("codex", within)]).call("on_credits", ("codex",)) is False
    assert env_of(loaded, tmp_path / "c").call("on_credits", ("codex",)) is False


def test_facts_never_run_a_reader(tmp_path, monkeypatch):
    loaded = load(tmp_path)

    def boom(*args, **kwargs):
        raise AssertionError("a reader ran")
    monkeypatch.setattr(providers, "READERS", {"claude": boom, "codex": boom, "local": boom}, raising=False)
    env = env_of(loaded, tmp_path)
    for text in ("used('claude-personal', 'week') != 1", "has_reading('claude-personal')", "open('claude-personal')",
                 "on_credits('claude-personal')", "credits_allowed('claude-personal')", "open('box')",
                 "role == 'worker'", "hour >= 0", "weekday == 'fri'"):
        run(text, loaded, env)


def test_scope_refuses_names_outside_the_scope(tmp_path):
    loaded = load(tmp_path)
    scope = choice_facts.ChoiceScope(loaded)
    for text in ("checks == 'pass'", "used('nope', 'week') > 1", "used('claude-personal', 'month') > 1",
                 "used('claude-personal') > 1", "used(claude, 'week') > 1", "started('claude', 1) > 1"):
        with pytest.raises(cel.CelError):
            cel.check(cel.parse(text), scope)
    assert cel.check(cel.parse("hour >= 9 && weekday == 'mon'"), scope).type == "bool"


def test_the_clock_facts(tmp_path):
    loaded = load(tmp_path)
    env = env_of(loaded, tmp_path)
    assert run("hour == 12 && weekday == 'fri' && role == 'worker'", loaded, env) is True


def test_null_follows_the_evaluator(tmp_path):
    loaded = load(tmp_path)
    env = env_of(loaded, tmp_path)
    for text in ("used('claude-personal','week') < 50", "used('claude-personal','week') >= 0", "used('claude-personal','week') == 5",
                 "has_reading('claude-personal') && used('claude-personal','week') != 5"):
        assert run(text, loaded, env) is not True
    assert run("used('claude-personal','week') != 5", loaded, env) is True
    assert run("!open('claude-personal')", loaded, env) is True


def test_every_choice_fact_declares_its_cost():
    assert choice_facts.CHOICE_FACTS
    assert all(isinstance(fact.cost, fact_registry.Cost) for fact in choice_facts.CHOICE_FACTS.values())
