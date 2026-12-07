"""The Hermes adapter of the agent port, against a stand-in `hermes` that replays one recorded real run."""
import json
import os
import signal
import time
from pathlib import Path

import pytest

from singlepane.engine.adapters.hermes_agent import HermesAgent

FIXTURES = Path(__file__).parent / "fixtures"
SESSION = "local-9ec31811bbfe6f737a0a00fc43e36993ffa817b2195aa9797ef0ad4a0751ac62"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", f"{FIXTURES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log"))
    folder = tmp_path / "folder"
    folder.mkdir()
    return tmp_path, folder


def agent(tmp_path):
    return HermesAgent(profile_of=lambda provider: f"profile-of-{provider}", state=tmp_path / "state")


def wait_finished(adapter, handle):
    for _ in range(200):
        if adapter.poll(handle) == "finished":
            return
        time.sleep(0.05)
    raise AssertionError("agent did not finish")


def test_verdict_and_session_are_read(env, monkeypatch):
    tmp_path, folder = env
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "go", "data": {"n": 1}}')
    adapter = agent(tmp_path)
    handle = adapter.start("reviewer", "claude-personal:sonnet", str(folder), "say go", effort="high")
    wait_finished(adapter, handle)
    assert adapter.result(handle) == {"verdict": "go", "data": {"n": 1}, "session": SESSION, "usage": None}
    argv = (tmp_path / "log").read_text().split()
    assert argv == ["-p", "profile-of-claude-personal", "chat", "-Q", "--in", str(folder), "--format", "stream-json",
                    "-m", "sonnet", "--reasoning", "high", "-q", "say", "go"]


def test_prompt_with_spaces_and_quotes_is_one_argument(env, monkeypatch):
    tmp_path, folder = env
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "go"}')
    adapter = agent(tmp_path)
    handle = adapter.start("reviewer", "p:m", str(folder), 'a "b" $(c) d')
    wait_finished(adapter, handle)
    assert (tmp_path / "log").read_text().strip().endswith('-q a "b" $(c) d')
    assert adapter.result(handle)["data"] == {}


def test_missing_result_file_is_failed(env):
    tmp_path, folder = env
    adapter = agent(tmp_path)
    handle = adapter.start("reviewer", "p:m", str(folder), "x")
    wait_finished(adapter, handle)
    result = adapter.result(handle)
    assert result["verdict"] == "failed" and "result.json" in result["data"]["reason"]
    assert result["session"] == SESSION


@pytest.mark.parametrize("text", ["not json", "[1]", '{"data": {}}', '{"verdict": ""}', '{"verdict": "go", "data": 3}'])
def test_invalid_result_file_is_failed(env, monkeypatch, text):
    tmp_path, folder = env
    monkeypatch.setenv("FAKE_RESULT", text)
    adapter = agent(tmp_path)
    handle = adapter.start("reviewer", "p:m", str(folder), "x")
    wait_finished(adapter, handle)
    assert adapter.result(handle)["verdict"] == "failed"


def test_old_result_file_is_not_this_runs_answer(env):
    tmp_path, folder = env
    (folder / ".singlepane").mkdir()
    (folder / ".singlepane" / "result.json").write_text('{"verdict": "go"}')
    adapter = agent(tmp_path)
    handle = adapter.start("reviewer", "p:m", str(folder), "x")
    wait_finished(adapter, handle)
    assert adapter.result(handle)["verdict"] == "failed"


def test_killed_agent_is_failed(env, monkeypatch):
    tmp_path, folder = env
    monkeypatch.setenv("FAKE_WAIT", str(tmp_path / "never"))
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "go"}')
    adapter = agent(tmp_path)
    handle = adapter.start("reviewer", "p:m", str(folder), "x")
    assert adapter.poll(handle) == "running"
    os.killpg(adapter.children[handle].pid, signal.SIGKILL)       # the wrapper and the agent both die
    wait_finished(adapter, handle)
    result = adapter.result(handle)
    assert result["verdict"] == "failed" and "killed" in result["data"]["reason"]


def test_agent_exiting_with_error_is_failed(env, monkeypatch):
    tmp_path, folder = env
    adapter = HermesAgent(command="false {prompt}", state=tmp_path / "state")
    handle = adapter.start("reviewer", "p:m", str(folder), "x")
    wait_finished(adapter, handle)
    assert "code 1" in adapter.result(handle)["data"]["reason"]


def test_engine_restart_mid_run_reads_the_result_once(env, monkeypatch):
    tmp_path, folder = env
    go = tmp_path / "go"
    monkeypatch.setenv("FAKE_WAIT", str(go))
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "no_go", "data": {"why": "x"}}')
    handle = agent(tmp_path).start("reviewer", "p:m", str(folder), "x")
    restarted = agent(tmp_path)                    # a new engine: no memory of the process
    assert restarted.poll(handle) == "running"
    go.write_text("")
    wait_finished(restarted, handle)
    first = restarted.result(handle)
    assert first == {"verdict": "no_go", "data": {"why": "x"}, "session": SESSION, "usage": None}
    (folder / ".singlepane" / "result.json").unlink()      # the stored answer does not depend on the file any more
    assert agent(tmp_path).result(handle) == first
    assert len((tmp_path / "log").read_text().splitlines()) == 1     # the agent ran once


def test_default_command_comes_from_settings():
    from singlepane.engine.adapters.hermes_agent import default_command
    assert default_command() == ("hermes -p {profile} chat -Q --in {folder} --format stream-json -m {model} "
                                  "--reasoning {effort} -q {prompt}")


def test_the_engine_names_the_handle_and_the_adapter_keeps_state_under_it(env, monkeypatch):
    tmp_path, folder = env
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "go"}')
    adapter = agent(tmp_path)
    assert adapter.start("reviewer", "p:m", str(folder), "x", handle="chosen") == "chosen"
    assert (tmp_path / "state" / "chosen" / "agent.json").exists()
    wait_finished(adapter, "chosen")
    with pytest.raises(FileExistsError):
        adapter.start("reviewer", "p:m", str(folder), "x", handle="chosen")


def test_a_handle_the_adapter_never_saw_is_unknown(env):
    tmp_path, folder = env
    assert agent(tmp_path).poll("never-started") == "unknown"


def test_a_start_cut_off_before_the_process_was_recorded_is_a_lost_agent_not_a_running_one(env):
    tmp_path, folder = env
    home = tmp_path / "state" / "cut"
    home.mkdir(parents=True)
    (home / "out.jsonl").write_text("")
    (home / "err.txt").write_text("")
    (home / "agent.json").write_text(json.dumps({"pid": None, "started": None, "folder": str(folder)}))
    adapter = agent(tmp_path)
    assert adapter.poll("cut") == "finished"
    assert adapter.result("cut")["verdict"] == "failed"
