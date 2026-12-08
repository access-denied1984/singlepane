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


# ---- stopping a running task: the launch protocol and ownership (C5)

import json
import signal
import subprocess

from singlepane.engine.adapters.command_check import CommandCheck


def until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if found := condition():
            return found
        time.sleep(0.03)
    raise AssertionError("the condition did not come true")


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now


@pytest.fixture
def runner(tmp_path):
    """A `ProcessAgent` running `sh -c <prompt>`, and a `CommandCheck`, on a state folder of the test; every process is killed at the end."""
    folder = tmp_path / "work"
    folder.mkdir()
    made = []

    def make(kind="agent", **options):
        found = (processes.ProcessAgent("sh -c {prompt}", lambda lines: None, state=tmp_path / "agents", **options) if kind == "agent"
                 else CommandCheck(state=tmp_path / "checks", **options))
        made.append(found)
        return found

    make.folder, make.tmp = folder, tmp_path
    yield make
    for found in made:
        for home in found.state.glob("*"):
            info = json.loads(next(home.glob("*.json")).read_text()) if list(home.glob("*.json")) else {}
            if info.get("run_token"):
                owned = processes.owned(info["run_token"])
                for fd in owned.fds:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                owned.close()


def start(found, handle, command, folder):
    if isinstance(found, CommandCheck):
        return found.start(handle, folder, command)
    return found.start("worker", "p:m", str(folder), command, handle=handle)


def info_of(found, handle):
    return json.loads(next((found.state / handle).glob("*.json")).read_text())


def crash_after_spawn(monkeypatch):
    def die(*args, **kwargs):
        raise KeyboardInterrupt("the engine died between the process and its record")
    monkeypatch.setattr(processes, "record_started", die)


@pytest.mark.parametrize("kind", ["agent", "check"])
def test_agent_crash_between_spawn_and_pid(runner, monkeypatch, kind):           # also the check's: `test_check_crash_between_spawn_and_pid`
    clock = Clock()
    found = runner(kind, launch_wait=1, launch_grace=1, clock=clock)
    marker = runner.tmp / "ran"
    crash_after_spawn(monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        start(found, "h", f"touch {marker}", runner.folder)
    monkeypatch.undo()
    token = info_of(found, "h")["run_token"]
    assert info_of(found, "h")["pid"] is None and found.poll("h") == "running"
    assert found.stop("h") == "signalled"                       # in the window a Stop waits it out, never `gone`
    until(lambda: not processes.owned(token).fds)               # the wrapper saw no `go` and exited by itself
    assert not marker.exists()                                  # without running the command
    clock.now += 1.9
    assert found.poll("h") == "running" and found.stop("h") == "signalled"
    clock.now += 0.2
    assert found.poll("h") == "finished" and found.stop("h") == "gone"


def test_check_crash_between_spawn_and_pid(runner, monkeypatch):
    test_agent_crash_between_spawn_and_pid(runner, monkeypatch, "check")


def test_launch_deadline_is_settings(env):
    tmp_path, _ = env
    loaded = load(tmp_path, "[daemon]\nlaunch_wait = 2\nlaunch_grace = 1\n")
    agent = agents.connect(loaded).adapter("claude")
    assert (agent.launch_wait, agent.launch_grace) == (2, 1)
    assert (agents.connect(load(tmp_path, "")).adapter("claude").launch_wait, agents.connect(load(tmp_path, "")).adapter("claude").launch_grace) == (30, 5)
    clock = Clock()
    agent.clock = clock
    home = agent.state / "h"
    home.mkdir(parents=True)
    processes.write_json(home / "agent.json", {"pid": None, "started": None, "folder": "/x", "created": clock(), "run_token": "t",
                                               "launch_wait": 2, "launch_grace": 1})
    clock.now += 2.9
    assert agent.poll("h") == "running"
    clock.now += 0.2
    assert agent.poll("h") == "finished"        # after launch_wait + launch_grace, with no exit: lost, a retry is safe


def test_launch_env_kept(runner, monkeypatch):
    monkeypatch.setenv("FROM_DAEMON", "d")
    agent = runner("agent", env={"AGENT_VAR": "{role}"})
    out = runner.tmp / "env.txt"
    handle = start(agent, "a", f'echo "$AGENT_VAR $AGENT_DIR $FROM_DAEMON $SINGLEPANE_RUN" > {out}', runner.folder)
    until(lambda: agent.poll(handle) == "finished")
    token = info_of(agent, "a")["run_token"]
    assert out.read_text().split() == ["worker", str(agent.state / "a"), "d", token]
    assert (agent.state / "a" / "exit").read_text() == "0"
    assert agent.result("a")["verdict"] == "failed"       # it left no result.json, as before: only the exit file is read
    check = runner("check")
    out2 = runner.tmp / "env2.txt"
    start(check, "c", f'echo "$RUN_DIR $SINGLEPANE_RUN" > {out2}', runner.folder)
    until(lambda: check.poll("c") == "finished")
    assert out2.read_text().split() == [str(check.state / "c"), info_of(check, "c")["run_token"]]
    assert check.result("c")["exit"] == 0
    other = processes.ProcessAgent("sh -c {prompt}", lambda lines: None, state=agent.state)       # a new engine reads the same run
    assert other.poll(handle) == "finished" and other.stop(handle) == "gone"


def test_wrapper_owned_while_waiting_for_go_and_between_children(runner, monkeypatch):    # `test_wrapper_owned_while_waiting_for_go` and `..._between_children`
    seen = {}

    def without_go(home, info, process, name):
        processes.write_json(home / name, {**info, "pid": process.pid, "pgid": process.pid, "started": processes.process_start(process.pid)})
    monkeypatch.setattr(processes, "record_started", without_go)
    agent = runner("agent", launch_wait=30)
    start(agent, "w", "true", runner.folder)
    token = info_of(agent, "w")["run_token"]
    wrapper_pid = info_of(agent, "w")["pid"]
    assert b"SINGLEPANE_RUN=" + token.encode() in Path(f"/proc/{wrapper_pid}/environ").read_bytes()      # in /proc while it waits for `go`
    assert agent.stop("w") == "signalled"
    until(lambda: agent.stop("w") == "gone")
    monkeypatch.undo()
    handle = start(agent, "b", "sleep 0.4; sleep 60", runner.folder)       # between two child commands the shell is still the owner
    token = info_of(agent, "b")["run_token"]
    time.sleep(0.2)
    pids = {Path(f"/proc/{pid}").name for pid in [info_of(agent, "b")["pid"]]}
    assert any(str(info_of(agent, "b")["pid"]) in pids for _ in [0]) and processes.owned(token).fds
    assert agent.stop(handle) == "signalled"
    until(lambda: agent.stop(handle) == "gone")
    assert not processes.owned(token).fds


def test_signal_never_hits_reused_pid(runner, monkeypatch):
    agent = runner("agent")
    handle = start(agent, "r", "sleep 60", runner.folder)
    sent = []
    real = signal.pidfd_send_signal

    def spy(fd, sig, *rest):
        sent.append(sig)
        return real(fd, sig, *rest)
    monkeypatch.setattr(signal, "pidfd_send_signal", spy)
    monkeypatch.setattr(os, "kill", lambda *a: pytest.fail("a signal by pid number"))
    monkeypatch.setattr(os, "killpg", lambda *a: pytest.fail("a signal to a group"))
    token = info_of(agent, "r")["run_token"]
    found = processes.owned(token)               # discovered
    process = agent.children[handle]
    real(found.fds[0], signal.SIGKILL)           # it exits between discovery and the signal
    process.wait()
    for fd in found.fds:
        with pytest.raises(ProcessLookupError):
            signal.pidfd_send_signal(fd, signal.SIGTERM)       # the pidfd names that very process: no other one can get it
    found.close()
    assert agent.stop(handle) in ("gone", "signalled") and all(sig in (signal.SIGTERM, signal.SIGKILL) for sig in sent)


def test_setsid_child_owned(runner):
    for kind in ("agent", "check"):
        found = runner(kind)
        marker = runner.tmp / f"pid-{kind}"
        handle = start(found, kind, f"setsid sh -c 'echo $$ > {marker}; exec sleep 60' &", runner.folder)
        until(lambda: marker.exists() and marker.read_text().strip())
        until(lambda: found.poll(handle) == "finished")      # the leader is gone, the setsid child lives on
        child = int(marker.read_text())
        assert processes.process_start(child) is not None
        assert found.stop(handle) == "signalled"
        until(lambda: processes.process_start(child) is None or found.stop(handle) == "gone")
        assert found.stop(handle) == "gone"
        # after a restart: a new adapter object reads the same state
        marker2 = runner.tmp / f"pid2-{kind}"
        handle = start(found, kind + "2", f"setsid sh -c 'echo $$ > {marker2}; exec sleep 60' &", runner.folder)
        until(lambda: marker2.exists() and marker2.read_text().strip())
        again = runner(kind)
        again.state = found.state
        assert again.stop(handle) == "signalled"
        until(lambda: again.stop(handle) == "gone")


def test_stop_signals_group_and_forces_after_grace(runner):
    agent = runner("agent")
    handle = start(agent, "g", "sleep 60 & sleep 60", runner.folder)
    token = info_of(agent, "g")["run_token"]
    until(lambda: len(processes.owned(token).fds) >= 3)
    assert agent.stop(handle) == "signalled"
    until(lambda: agent.stop(handle) == "gone")
    handle = start(agent, "f", "trap '' TERM; sleep 60 & wait", runner.folder)       # a child that ignores SIGTERM
    token = info_of(agent, "f")["run_token"]
    time.sleep(0.3)
    assert agent.stop(handle) == "signalled"
    time.sleep(0.3)
    assert processes.owned(token).fds                                   # SIGTERM did not end the shell
    assert agent.stop(handle, force=True) == "signalled"
    until(lambda: agent.stop(handle) == "gone")


def test_stop_dead_leader_child_survives(runner):
    agent = runner("agent")
    handle = start(agent, "d", "sleep 60 &", runner.folder)          # the leader exits at once, its child lives
    until(lambda: agent.poll(handle) == "finished")
    token = info_of(agent, "d")["run_token"]
    assert processes.owned(token).fds
    assert agent.stop(handle) == "signalled"
    until(lambda: agent.stop(handle) == "gone")


def test_stop_unknown_ownership(runner, monkeypatch):
    agent = runner("agent")
    handle = start(agent, "u", "sleep 60", runner.folder)
    token = info_of(agent, "u")["run_token"]
    real = processes.environ_of
    leader = info_of(agent, "u")["pid"]

    def unreadable(pid):
        if pid == leader:
            raise PermissionError(pid)
        return real(pid)
    monkeypatch.setattr(processes, "environ_of", unreadable)
    assert agent.stop(handle) == "unknown"
    monkeypatch.undo()
    assert processes.owned(token).fds                  # nothing was signalled
    assert agent.stop(handle) == "signalled"


def test_stop_after_pgid_reused(runner):
    agent = runner("agent")
    handle = start(agent, "p", "true", runner.folder)
    until(lambda: agent.poll(handle) == "finished")
    pgid = info_of(agent, "p")["pgid"]
    stranger = subprocess.Popen(["sleep", "60"], start_new_session=True)       # an unrelated process
    try:
        info = info_of(agent, "p")
        processes.write_json(agent.state / "p" / "agent.json", {**info, "pgid": stranger.pid, "pid": stranger.pid})
        assert pgid != stranger.pid
        assert agent.stop(handle) == "gone"
        assert stranger.poll() is None                 # not signalled
    finally:
        stranger.kill()
        stranger.wait()


@pytest.fixture(autouse=True)
def no_real_cgroup(tmp_path, monkeypatch):
    """No test reads the engine's real service cgroup (where other runs live): by default there is none; `fake_cgroup` makes one."""
    monkeypatch.setattr(processes, "SELF_CGROUP", tmp_path / "no-self-cgroup")
    monkeypatch.setattr(processes, "CGROUP_ROOT", tmp_path / "no-cgroup-root")


def fake_cgroup(tmp_path, monkeypatch, pids):
    own = tmp_path / "self-cgroup"
    own.write_text("0::/user.slice/user@1000.service/app.slice/singlepane-engine.service\n")
    procs = tmp_path / "root" / "user.slice/user@1000.service/app.slice/singlepane-engine.service"
    procs.mkdir(parents=True)
    monkeypatch.setattr(processes, "SELF_CGROUP", own)
    monkeypatch.setattr(processes, "CGROUP_ROOT", tmp_path / "root")
    file = procs / "cgroup.procs"
    file.write_text("".join(f"{pid}\n" for pid in [os.getpid(), *pids]))        # the format read from the live service: one pid a line
    return file


def old_handle(agent, name, pid):
    home = agent.state / name
    home.mkdir(parents=True, exist_ok=True)
    processes.write_json(home / "agent.json", {"pid": pid, "started": processes.process_start(pid), "folder": "/x", "role": "worker", "model": "p:m"})


def test_old_handle_drained(runner, monkeypatch):                # and `test_old_handle_setsid_child`
    agent = runner("agent")
    env = {k: v for k, v in os.environ.items() if k != processes.TOKEN_ENV}
    survivor = runner.tmp / "survivor"
    leader = subprocess.Popen(["sh", "-c", f"sleep 0.8 & setsid sh -c 'echo $$ > {survivor}; exec sleep 60' & wait"], env=env, start_new_session=True)
    old_handle(agent, "o", leader.pid)
    time.sleep(0.3)
    stray = subprocess.Popen(["sleep", "60"], env=env, start_new_session=True)       # an old child in another session
    cgroup = fake_cgroup(runner.tmp, monkeypatch, [leader.pid, stray.pid])
    try:
        assert agent.stop("o") == "signalled" and leader.poll() is None and stray.poll() is None       # drained, nothing signalled
        leader.kill()
        leader.wait()
        assert agent.stop("o") == "unknown"                  # the leader is gone but an old process of the service lives
        assert stray.poll() is None
        stray.kill()
        stray.wait()
        cgroup.write_text(f"{os.getpid()}\n")
        assert agent.stop("o") == "gone"                     # only the daemon in the cgroup: every old process is gone
        token_child = subprocess.Popen(["sleep", "5"], env={**env, processes.TOKEN_ENV: "x"})
        cgroup.write_text(f"{os.getpid()}\n{token_child.pid}\n")
        assert agent.stop("o") == "gone"                     # a token process is a launch of the new kind: not an old one
        token_child.kill()
        token_child.wait()
        monkeypatch.setattr(processes, "SELF_CGROUP", runner.tmp / "missing")
        assert agent.stop("o") == "unknown"                  # no readable service cgroup
    finally:
        for process in (leader, stray):
            process.kill()
            process.wait()
        if survivor.exists() and survivor.read_text().strip():
            try:
                os.kill(int(survivor.read_text()), signal.SIGKILL)       # the one process this test started itself
            except ProcessLookupError:
                pass


def test_old_handle_of_a_check_is_the_same(runner, monkeypatch):
    check = runner("check")
    env = {k: v for k, v in os.environ.items() if k != processes.TOKEN_ENV}
    leader = subprocess.Popen(["sleep", "60"], env=env, start_new_session=True)
    home = check.state / "o"
    home.mkdir(parents=True)
    processes.write_json(home / "run.json", {"pid": leader.pid, "started": processes.process_start(leader.pid), "folder": "/x", "command": "x"})
    fake_cgroup(runner.tmp, monkeypatch, [leader.pid])
    try:
        assert check.stop("o") == "signalled" and leader.poll() is None
    finally:
        leader.kill()
        leader.wait()
    assert check.stop("o") == "gone"


def output_of(found, handle):
    home = found.state / handle
    deadline = time.time() + 10
    while not (home / "exit").exists() and time.time() < deadline:
        found.poll(handle)
        time.sleep(0.05)
    return (home / ("out.jsonl" if (home / "out.jsonl").exists() else "out.txt")).read_text().strip()


def test_role_gets_tmpdir_in_its_folder(runner):
    found = runner()
    start(found, "h", "echo $TMPDIR", runner.folder)
    wanted = runner.folder.resolve() / ".singlepane" / "tmp"
    assert output_of(found, "h") == str(wanted)
    assert wanted.is_dir()


def test_adapter_env_tmpdir_wins(runner):
    found = runner(env={"TMPDIR": "/var/custom"})
    start(found, "h", "echo $TMPDIR", runner.folder)
    assert output_of(found, "h") == "/var/custom"


def test_check_command_gets_tmpdir(runner):
    found = runner("check")
    start(found, "h", "echo $TMPDIR", runner.folder)
    assert output_of(found, "h") == str(runner.folder / ".singlepane" / "tmp")


def test_tmpdir_is_ignored_by_git(runner):
    import subprocess
    subprocess.run(["git", "init", "-q", str(runner.folder)], check=True)
    found = runner()
    start(found, "h", "touch $TMPDIR/x", runner.folder)
    output_of(found, "h")
    (runner.folder / "tracked").write_text("x")
    exclude = runner.folder / ".git" / "info" / "exclude"
    exclude.write_text(exclude.read_text() + "\n.singlepane/\n")
    status = subprocess.run(["git", "-C", str(runner.folder), "status", "--porcelain"], capture_output=True, text=True).stdout
    assert ".singlepane" not in status and "tracked" in status
