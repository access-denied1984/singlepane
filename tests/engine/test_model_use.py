"""Run counts of a provider from the journals: starts in a window and starts without a result."""
import os
from datetime import datetime, timedelta, timezone

from vataga import shipped
from vataga.engine import cel, choice_facts, model_use, providers, settings
from vataga.engine.journal import Journal

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def put(root, repository, name, entries):
    path = Journal(repository, name, root).path
    path.parent.mkdir(parents=True, exist_ok=True)
    import json
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    return path


def start(model, hours_ago=1, step="worker", **extra):
    return {"started": step, "runs": "agent", "model": model, "at": (NOW - timedelta(hours=hours_ago)).isoformat(), **extra}


def test_started_counts_agent_starts_of_a_provider_in_the_window(tmp_path, monkeypatch):
    put(tmp_path, "one", "1", [start("claude-personal:sonnet"), start("claude-personal:sonnet", 5), start("codex-work:terra"),
                               {"started": "checks", "runs": "command", "at": NOW.isoformat()}])
    put(tmp_path, "two", "2", [start("claude-personal:sonnet", 2), start("claude-personal:sonnet", 30), start("codex-work:terra", 3)])
    old = put(tmp_path, "two", "3", [start("claude-personal:sonnet", 40)])
    os.utime(old, ((NOW - timedelta(hours=40)).timestamp(),) * 2)
    for path in (tmp_path / "journal").rglob("*.jsonl"):
        if path != old:
            os.utime(path, (NOW.timestamp(),) * 2)
    opened = []
    real = Journal.read
    monkeypatch.setattr(Journal, "read", lambda self: opened.append(self.path) or real(self))
    assert model_use.started(tmp_path, "claude-personal", 24, NOW) == 3
    assert model_use.started(tmp_path, "codex-work", 24, NOW) == 2
    assert old not in opened


def test_running_counts_starts_without_a_later_result(tmp_path):
    put(tmp_path, "one", "1", [start("claude-personal:sonnet"), {"step": "worker", "result": "ok"}])
    assert model_use.running(tmp_path, "claude-personal") == 0
    put(tmp_path, "one", "2", [start("claude-personal:sonnet"), start("codex-work:terra", step="reviewer")])
    assert model_use.running(tmp_path, "claude-personal") == 1
    assert model_use.running(tmp_path, "codex-work") == 1


def test_running_ignores_aborted_starts_and_keeps_tokens_apart(tmp_path):
    put(tmp_path, "one", "1", [start("claude-personal:sonnet"), {"action": "stop", "aborted": ["worker"]}])
    put(tmp_path, "one", "2", [start("claude-personal:sonnet", token="a"), start("claude-personal:sonnet", token="b"),
                               {"step": "worker", "token": "a", "result": "ok"}])
    assert model_use.running(tmp_path, "claude-personal") == 1


def test_a_corrupt_journal_does_not_fail_the_counts(tmp_path):
    path = put(tmp_path, "one", "1", [start("claude-personal:sonnet")])
    path.write_text("{bad\n" + path.read_text() * 2)
    put(tmp_path, "one", "2", [start("claude-personal:sonnet")])
    assert model_use.running(tmp_path, "claude-personal") == 1


def test_run_count_facts_declare_per_decision():
    for name in ("started", "running"):
        assert choice_facts.CHOICE_FACTS[name].cost.rate == "per_decision"
    assert choice_facts.CHOICE_FACTS["started"].args == ("provider", "int")
    assert choice_facts.CHOICE_FACTS["running"].args == ("provider",)


def test_started_fact_reads_the_state_root(tmp_path):
    (tmp_path / "engine.toml").write_text('[providers.alpha]\nkind = "local"\nurl = "http://127.0.0.1:1/v1"\ntimeout = 2\n')
    loaded = settings.load(None, tmp_path / "machine.toml", shipped=shipped.DIR)
    put(tmp_path / "state", "one", "1", [start("alpha:x"), start("alpha:x", step="r")])
    env = choice_facts.ChoiceEnv(choice_facts.Recorded(loaded, NOW), "worker", NOW, tmp_path / "state")
    assert env.call("started", ("alpha", 24)) == 2 and env.call("running", ("alpha",)) == 2
    expr = cel.parse("started('alpha', 24) >= 2")
    cel.check(expr, choice_facts.ChoiceScope(loaded))
    assert cel.evaluate(expr, env) is True
    assert choice_facts.ChoiceEnv(choice_facts.Recorded(loaded, NOW), "worker", NOW).call("started", ("alpha", 24)) == 0
