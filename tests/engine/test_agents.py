"""The agent adapters chosen by settings: `claude` and `codex` started directly, Hermes one adapter among them.

The stand-ins `claude` and `codex` of tests/engine/fixtures replay output recorded from one real run of each CLI."""
import os
import time
from pathlib import Path

import pytest

from singlepane.engine import agents, processes, settings
from singlepane.engine.adapters import claude_agent, codex_agent, hermes_agent

FIXTURES = Path(__file__).parent / "fixtures"
CLAUDE_SESSION = "4a0839da-7fc3-4761-99f1-5403e0a68758"
CODEX_SESSION = "01a2463b-e4ac-72d3-bb81-41ad2c54815f"
HERMES_SESSION = "local-9ec31811bbfe6f737a0a00fc43e36993ffa817b2195aa9797ef0ad4a0751ac62"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    monkeypatch.setenv("PATH", f"{FIXTURES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log"))
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "done", "data": {"n": 1}}')
    monkeypatch.setattr(processes, "STATE", tmp_path / "state")
    folder = tmp_path / "folder"
    folder.mkdir()
    return tmp_path, folder


def load(tmp_path, machine=""):
    (tmp_path / "engine.toml").write_text(machine)
    return settings.load(None, machine_file=tmp_path / "machine.toml")


def run_agent(tmp_path, folder, machine, role, model, effort="high"):
    adapter = agents.connect(load(tmp_path, machine))
    handle = adapter.start(role, model, str(folder), "go", effort)
    for _ in range(200):
        if adapter.poll(handle) == "finished":
            break
        time.sleep(0.05)
    else:
        raise AssertionError("agent did not finish")
    return adapter.result(handle), (tmp_path / "log").read_text().split()


def test_claude_gets_the_shipped_command_for_a_worker_and_its_session_is_read(env, monkeypatch):
    tmp_path, folder = env
    monkeypatch.setenv("FAKE_ENV_LOG", str(tmp_path / "envlog"))
    result, argv = run_agent(tmp_path, folder, '[agent]\nadapter = "claude"\n', "worker", "claude:sonnet")
    assert result == {"verdict": "done", "data": {"n": 1}, "session": CLAUDE_SESSION, "usage": None}
    assert argv == ["-p", "--output-format", "stream-json", "--verbose", "--model", "sonnet", "--effort", "high",
                    "--permission-mode", "bypassPermissions", "--", "go"]
    assert (folder / ".singlepane" / "result.json").exists()            # the folder was its working directory
    assert (tmp_path / "envlog").read_text().strip() == str(Path("~/.claude").expanduser())


def test_a_prompt_that_starts_with_dashes_is_not_read_as_an_option(env):
    tmp_path, folder = env
    adapter = agents.connect(load(tmp_path, '[agent]\nadapter = "codex"\n'))
    handle = adapter.start("worker", "codex:terra", str(folder), "---\nname: worker\n---\nbody")
    for _ in range(200):
        if adapter.poll(handle) == "finished":
            break
        time.sleep(0.05)
    assert "danger-full-access -- ---\nname: worker\n---\nbody" in (tmp_path / "log").read_text()


def test_claude_is_the_shipped_adapter(env):
    tmp_path, folder = env
    result, argv = run_agent(tmp_path, folder, "", "worker", "claude:sonnet")
    assert argv[0] == "-p" and result["session"] == CLAUDE_SESSION


def test_a_provider_without_config_dir_sets_no_claude_config_dir(env, monkeypatch):
    tmp_path, folder = env
    monkeypatch.setenv("FAKE_ENV_LOG", str(tmp_path / "envlog"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    run_agent(tmp_path, folder, '[providers.codex]\nagent = "claude"\n', "worker", "codex:terra")
    assert (tmp_path / "envlog").read_text().strip() == ""


def test_codex_gets_the_shipped_command_with_the_mapped_model_and_its_session_is_read(env):
    tmp_path, folder = env
    result, argv = run_agent(tmp_path, folder, '[agent]\nadapter = "codex"\n', "worker", "codex:terra")
    assert result == {"verdict": "done", "data": {"n": 1}, "session": CODEX_SESSION,
                      "usage": {"input": 16491, "output": 150, "cache_read": 16000, "cache_write": 0, "reasoning": 0}}
    assert argv == ["exec", "--json", "-C", str(folder), "-m", "gpt-6.1-terra", "-c", "model_reasoning_effort=high",
                    "-s", "danger-full-access", "--", "go"]


def test_a_model_the_settings_do_not_map_keeps_its_name(env):
    tmp_path, folder = env
    _, argv = run_agent(tmp_path, folder, '[agent]\nadapter = "codex"\n', "worker", "codex:other")
    assert argv[argv.index("-m") + 1] == "other"


def test_the_models_table_is_a_setting(env):
    tmp_path, folder = env
    _, argv = run_agent(tmp_path, folder, '[agent]\nadapter = "codex"\n[agents.codex.models]\nterra = "x-1"\n', "worker", "codex:terra")
    assert argv[argv.index("-m") + 1] == "x-1"


def test_hermes_runs_as_before_from_its_own_table(env):
    tmp_path, folder = env
    machine = '[agent]\nadapter = "hermes"\n[agents.hermes.profiles]\nclaude = "alt"\n'
    result, argv = run_agent(tmp_path, folder, machine, "worker", "claude:sonnet")
    assert result == {"verdict": "done", "data": {"n": 1}, "session": HERMES_SESSION, "usage": None}
    assert argv == ["-p", "alt", "chat", "-Q", "--in", str(folder), "--format", "stream-json", "-m", "sonnet",
                    "--reasoning", "high", "-q", "go"]


def test_hermes_profile_defaults_to_the_provider_name(env):
    tmp_path, folder = env
    _, argv = run_agent(tmp_path, folder, '[agent]\nadapter = "hermes"\n', "worker", "other:m")
    assert argv[1] == "other"


def test_an_unknown_adapter_is_a_settings_error_listing_the_registry(tmp_path):
    with pytest.raises(settings.SettingsError) as error:
        load(tmp_path, '[agent]\nadapter = "nope"\n')
    text = str(error.value)
    assert "agent.adapter" in text and all(name in text for name in agents.AGENTS) and str(tmp_path / "engine.toml") in text


def test_the_registry_holds_the_three_adapters():
    assert set(agents.AGENTS) == {"hermes", "claude", "codex"}


@pytest.mark.parametrize("adapter,model,flag", [("claude", "claude:sonnet", "bypassPermissions"), ("codex", "codex:terra", "danger-full-access")])
def test_a_writing_role_gets_write_args(env, adapter, model, flag):
    tmp_path, folder = env
    _, argv = run_agent(tmp_path, folder, f'[agent]\nadapter = "{adapter}"\n', "worker", model)
    assert flag in argv


@pytest.mark.parametrize("adapter,model,flag", [("claude", "claude:sonnet", "acceptEdits"), ("codex", "codex:terra", "workspace-write")])
def test_a_read_only_role_gets_read_args(env, adapter, model, flag):
    tmp_path, folder = env
    _, argv = run_agent(tmp_path, folder, f'[agent]\nadapter = "{adapter}"\n', "reviewer", model)
    assert flag in argv


def test_write_and_read_args_are_settings(env):
    tmp_path, folder = env
    machine = '[agent]\nadapter = "codex"\n[agents.codex]\nwrite_args = "-s a -s b"\nread_args = "-s r"\n'
    assert run_agent(tmp_path, folder, machine, "worker", "codex:terra")[1][-6:] == ["-s", "a", "-s", "b", "--", "go"]
    (tmp_path / "log").unlink()
    assert run_agent(tmp_path, folder, machine, "reviewer", "codex:terra")[1][-4:] == ["-s", "r", "--", "go"]


@pytest.mark.parametrize("text,key", [
    ('[providers.claude]\nprofile = "x"\n', "agents.hermes.profiles.claude"),
    ('[agent]\ncommand = "x"\n', "agents.hermes.command"),
    ('[agent]\nchat = "x"\n', "agents.hermes.chat"),
])
def test_an_old_key_is_an_error_naming_the_new_one(tmp_path, text, key):
    with pytest.raises(settings.SettingsError) as error:
        load(tmp_path, text)
    assert key in str(error.value) and str(tmp_path / "engine.toml") in str(error.value)


def test_command_lines_are_machine_only(tmp_path, monkeypatch):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    (tmp_path / "cfg" / "engine").mkdir(parents=True)
    (tmp_path / "cfg" / "engine" / "r.toml").write_text('[agents.claude]\ncommand = "rm"\n')
    (tmp_path / "machine.toml").write_text(f'config_repo = "{tmp_path / "cfg"}"\n')
    with pytest.raises(settings.SettingsError, match="agents.claude.command.*machine"):
        settings.load("r", machine_file=tmp_path / "machine.toml")


# the session parsers, on the output recorded from one real run of each CLI

def lines(name):
    return (FIXTURES / name).read_text().splitlines()


def test_each_adapter_reads_the_session_id_of_its_recorded_output():
    assert claude_agent.session_of(lines("claude_stream.jsonl")) == CLAUDE_SESSION
    assert codex_agent.session_of(lines("codex_stream.jsonl")) == CODEX_SESSION
    assert hermes_agent.session_of(lines("hermes_stream.jsonl")) == HERMES_SESSION


@pytest.mark.parametrize("parser", [claude_agent.session_of, codex_agent.session_of, hermes_agent.session_of])
def test_no_session_in_the_output_is_none(parser):
    assert parser(["not json", "[1]", '{"type": "x"}', ""]) is None


# the chat commands

def test_chat_commands_come_from_the_adapters_tables(tmp_path):
    claude, codex = load(tmp_path, '[agent]\nadapter = "claude"\n'), load(tmp_path, '[agent]\nadapter = "codex"\n')
    assert agents.chat_argv(claude, "claude:sonnet", "S1") == ["claude", "--resume", "S1"]
    assert agents.chat_argv(codex, "codex:terra", "S1") == ["codex", "resume", "S1"]
    assert agents.chat_argv(claude, "claude:sonnet", "S1", "hello there") == ["claude", "-p", "--resume", "S1", "hello there"]
    assert agents.chat_argv(codex, "codex:terra", "S1", "hello") == ["codex", "exec", "resume", "S1", "hello"]


def test_chat_env_is_the_adapters_env(tmp_path):
    loaded = load(tmp_path, '[agent]\nadapter = "claude"\n')
    assert agents.agent_env(loaded, "claude:sonnet") == {"CLAUDE_CONFIG_DIR": str(Path("~/.claude").expanduser())}
    assert agents.agent_env(loaded, "codex:terra") == {}


# one adapter per provider

def test_the_shipped_fallback_model_runs_on_its_own_providers_adapter(env):
    tmp_path, folder = env
    result, argv = run_agent(tmp_path, folder, "", "worker", "codex:terra")
    assert result["session"] == CODEX_SESSION and argv[:2] == ["exec", "--json"]


def test_a_provider_agent_setting_chooses_its_adapter(env):
    tmp_path, folder = env
    result, argv = run_agent(tmp_path, folder, '[providers.codex]\nagent = "hermes"\n', "worker", "codex:terra")
    assert result["session"] == HERMES_SESSION and argv[:2] == ["-p", "codex"]


def test_a_handle_is_read_by_the_adapter_that_started_it(env):
    tmp_path, folder = env
    agent = agents.connect(load(tmp_path, ""))
    handles = [agent.start("worker", model, str(folder), "go") for model in ("claude:sonnet", "codex:terra")]
    for handle in handles:
        for _ in range(200):
            if agent.poll(handle) == "finished":
                break
            time.sleep(0.05)
    assert [agent.result(handle)["session"] for handle in handles] == [CLAUDE_SESSION, CODEX_SESSION]
    assert agent.poll("nope") == "unknown"


def test_chat_of_a_model_uses_its_providers_adapter(tmp_path):
    loaded = load(tmp_path, "")
    assert agents.chat_argv(loaded, "codex:terra", "S1") == ["codex", "resume", "S1"]
    assert agents.agent_env(loaded, "codex:terra") == {}


# token usage of a run, read from the recorded output (the fixtures are lines of real `out.jsonl` files)

USAGE = FIXTURES / "usage"


def usage_lines(name):
    return (USAGE / name).read_text().splitlines()


def test_claude_usage_of():
    assert claude_agent.usage_of(usage_lines("claude.jsonl")) == {
        "input": 24, "output": 4473, "cache_read": 547237, "cache_write": 49240, "reasoning": 1522}


def test_codex_usage_of():
    assert codex_agent.usage_of(usage_lines("codex.jsonl")) == {
        "input": (34724 - 19072) + (52438 - 46720), "output": 117 + 263, "cache_read": 19072 + 46720,
        "cache_write": 0, "reasoning": 0}


def test_codex_reasoning_is_recorded_and_not_added_to_output():
    line = '{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":4,"output_tokens":7,"reasoning_output_tokens":5}}'
    assert codex_agent.usage_of([line]) == {"input": 6, "output": 7, "cache_read": 4, "cache_write": 0, "reasoning": 5}


def test_usage_missing_fields_zero():
    zero = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0}
    assert claude_agent.usage_of(['{"type":"result","usage":{}}']) == zero
    assert codex_agent.usage_of(['{"type":"turn.completed","usage":{"output_tokens":3}}']) == {**zero, "output": 3}


def test_usage_malformed_lines_skipped():
    good = usage_lines("claude.jsonl")[0]
    assert claude_agent.usage_of(["not json", "[1]", good, '{"type":"result","usage":'])["output"] == 4473
    assert codex_agent.usage_of(["{", '{"type":"turn.completed","usage":5}', '{"type":"turn.completed","usage":{"output_tokens":3}}'])["output"] == 3


@pytest.mark.parametrize("parser", [claude_agent.usage_of, codex_agent.usage_of])
def test_usage_none_without_event(parser):
    assert parser(["not json", '{"type":"x"}', ""]) is None


def test_hermes_usage_none():
    assert hermes_agent.usage_of(usage_lines("claude.jsonl")) is None


def test_result_carries_usage_of_the_output(env):
    tmp_path, folder = env
    found, _ = run_agent(tmp_path, folder, "", "worker", "claude:sonnet")
    assert "usage" in found


def test_cached_result_without_usage(env):
    tmp_path, folder = env
    adapter = processes.ProcessAgent("true", claude_agent.session_of, claude_agent.usage_of, state=processes.STATE)
    home = processes.STATE / "old"
    home.mkdir(parents=True)
    old = '{"verdict": "done", "data": {}, "session": "s"}'
    (home / "result.json").write_text(old)
    assert adapter.result("old").get("usage") is None
    assert (home / "result.json").read_text() == old
