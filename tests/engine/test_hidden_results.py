"""The values given to a role (`live_check.env`) never come back in its result: `redact_all`, `hidden.json`, `result(handle, hidden)`."""
import json
import os
import stat
import time

import pytest

from singlepane.engine import agents, processes, run, settings_view
from singlepane.engine.agent import AgentError
from tests.engine import test_live_check as live
from tests.engine import test_run as base

SECRET = "s3cr3t-zq7"
WITHHELD = {"reason": "the live-check values changed before the result was read; the output is withheld"}


def process_agent(tmp_path):
    return processes.ProcessAgent("sh -c {prompt}", lambda lines: None, state=tmp_path / "agents")


def finish(adapter, handle):
    for _ in range(200):
        if adapter.poll(handle) == "finished":
            return
        time.sleep(0.05)
    raise AssertionError("agent did not finish")


def run_script(tmp_path, script, env, adapter=None):
    """Runs the shell `script` as a role in a folder with `env`; returns the adapter, the handle and the folder."""
    adapter = adapter or process_agent(tmp_path)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    handle = adapter.start("worker", "p:m", str(work), script, env=env)
    finish(adapter, handle)
    return adapter, handle, work


def write_result(value):
    """A script that writes `value` (a JSON text) as the role's result."""
    return f"mkdir -p .singlepane && cat > .singlepane/result.json <<'EOF'\n{json.dumps(value)}\nEOF\n"


# redact_all

def test_redact_all_masks_raw_escaped_and_keys():
    secret = 'a"b\\cé'
    obj = {secret: 1, "k": [f"x {secret} y", {"deep": secret}], "n": 2}
    found = settings_view.redact_all(obj, {secret})
    text = json.dumps(found) + json.dumps(found, ensure_ascii=False)
    assert secret not in text and json.dumps(secret)[1:-1] not in text
    assert found["n"] == 2 and "***" in found


def test_redact_all_withholds_when_a_form_remains():
    found = settings_view.redact_all({"port": 4321, "ok": "fine"}, {"4321"})       # a number cannot be masked: the object is withheld
    assert "4321" not in json.dumps(found) and "fine" not in json.dumps(found)


def test_redact_all_text():
    assert settings_view.redact_all(f"line {SECRET}\nnext", {SECRET}) == "line ***\nnext"


# hidden.json

def test_hidden_json_mode_0600_no_plaintext(tmp_path):
    adapter, handle, _ = run_script(tmp_path, "true", {"TOKEN": SECRET})
    path = tmp_path / "agents" / handle / "hidden.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert SECRET not in path.read_text()
    entry = json.loads(path.read_text())["TOKEN"]
    assert set(entry) == {"salt", "sha256"}
    for name in ("agent.json", "out.jsonl", "err.txt"):
        assert SECRET not in (tmp_path / "agents" / handle / name).read_text()


def test_no_hidden_json_without_env(tmp_path):
    _, handle, _ = run_script(tmp_path, "true", None)
    assert not (tmp_path / "agents" / handle / "hidden.json").exists()


# the adapter

def test_result_echoing_secret_redacted(tmp_path):
    echo = write_result({"verdict": "done", "data": {"note": f"token is {SECRET}", "reason": SECRET}})
    adapter, handle, _ = run_script(tmp_path, echo, {"TOKEN": SECRET})
    found = adapter.result(handle, hidden=[SECRET])
    assert SECRET not in json.dumps(found)
    assert SECRET not in (tmp_path / "agents" / handle / "result.json").read_text()


def test_failed_reason_with_error_tail_redacted(tmp_path):
    adapter, handle, _ = run_script(tmp_path, f"echo {SECRET} >&2; exit 3", {"TOKEN": SECRET})
    found = adapter.result(handle, hidden=[SECRET])
    assert found["verdict"] == "failed" and "code 3" in found["data"]["reason"] and SECRET not in json.dumps(found)


def test_result_after_restart_redacted(tmp_path):
    adapter, handle, _ = run_script(tmp_path, write_result({"verdict": "done", "data": {"note": SECRET}}), {"TOKEN": SECRET})
    again = process_agent(tmp_path)          # a new engine: nothing in memory, no result.json yet
    found = again.result(handle, hidden=[SECRET])
    assert found["data"] == {"note": "***"} and SECRET not in (tmp_path / "agents" / handle / "result.json").read_text()


def test_secret_as_result_key(tmp_path):
    adapter, handle, _ = run_script(tmp_path, write_result({"verdict": "done", "data": {SECRET: "x"}}), {"TOKEN": SECRET})
    found = adapter.result(handle, hidden=[SECRET])
    assert SECRET not in json.dumps(found) and list(found["data"].values()) == ["x"]


def test_secret_json_escaped(tmp_path):
    secret = 'pa"ss\\wé'
    text = write_result({"verdict": "done", "data": {"note": f"is {secret}"}})
    adapter, handle, _ = run_script(tmp_path, text, {"TOKEN": secret})
    stored = (tmp_path / "agents" / handle / "agent.json").read_text()
    found = adapter.result(handle, hidden=[secret])
    on_disk = (tmp_path / "agents" / handle / "result.json").read_text()
    for form in (secret, json.dumps(secret)[1:-1]):
        assert form not in json.dumps(found) and form not in on_disk and form not in stored


def test_redaction_after_restart_keys_and_escapes(tmp_path):
    secret = 'k"e\\yé'
    text = write_result({"verdict": "done", "data": {secret: [f"x {secret}"], "reason": secret}})
    adapter, handle, _ = run_script(tmp_path, text, {"TOKEN": secret})
    found = process_agent(tmp_path).result(handle, hidden=[secret])
    on_disk = (tmp_path / "agents" / handle / "result.json").read_text()
    for form in (secret, json.dumps(secret)[1:-1]):
        assert form not in json.dumps(found) and form not in on_disk and form not in json.dumps(found, ensure_ascii=False)
    assert process_agent(tmp_path).result(handle, hidden=[secret]) == found       # the same answer on every call


def test_stored_result_is_redacted_again(tmp_path):
    adapter, handle, _ = run_script(tmp_path, write_result({"verdict": "done", "data": {"note": SECRET}}), {"TOKEN": SECRET})
    assert SECRET in json.dumps(adapter.result(handle))           # read without hidden: stored as it is
    assert SECRET not in json.dumps(adapter.result(handle, hidden=[SECRET]))


# the routed agent

def test_routed_result_redacts(tmp_path):
    seen = []

    class Hides:
        def result(self, handle, hidden=()):
            seen.append((handle, tuple(hidden)))
            return {"verdict": "done", "data": {}, "session": None, "usage": None}

    class Plain:
        def result(self, handle):
            return {"verdict": "done", "data": {}, "session": None, "usage": None}

    routed = agents.RoutedAgent(live.machine(tmp_path, ""), state=tmp_path / "agents")
    (tmp_path / "agents" / "h").mkdir(parents=True)
    (tmp_path / "agents" / "h" / "agent.json").write_text(json.dumps({"model": "claude:sonnet"}))
    routed.built["claude"] = Hides()
    routed.result("h", hidden=[SECRET])
    assert seen == [("h", (SECRET,))]
    routed.built["claude"] = Plain()
    assert routed.result("h")["verdict"] == "done"
    with pytest.raises(AgentError, match="hidden not supported"):
        routed.result("h", hidden=[SECRET])


# the engine

class HidingAgent(live.EnvAgent):
    """The test agent over a state folder: it keeps `hidden.json` as ProcessAgent does and redacts a result with `hidden`."""

    def __init__(self, world, script, state, echo=None):
        super().__init__(world, script)
        self.state, self.echo, self.asked = state, echo, []

    def home(self, handle):
        return self.state / handle

    def start(self, role, model, folder, prompt, effort="medium", handle=None, env=None):
        super().start(role, model, folder, prompt, effort, handle, env)
        self.home(handle).mkdir(parents=True)
        if env:
            processes.write_hidden(self.home(handle), env)
        if self.echo and role == "worker":
            self.done[handle]["data"] = {"note": f"the token is {self.echo}"}
        return handle

    def result(self, handle, hidden=()):
        self.asked.append(tuple(hidden))
        found = dict(self.done[handle])
        return {**found, "data": settings_view.redact_all(found["data"], hidden)} if hidden else found


def hiding_engine(tmp_path, secret_file, echo=None):
    text = live.live(tmp_path, env=f'TOKEN = "{{file:{secret_file}}}"\n')
    world = base.World(tmp_path)
    agent = HidingAgent(world, base.SCRIPT, tmp_path / "agents", echo)
    found = run.Engine(live.machine(tmp_path, text), base.REPOSITORY, base.Tracker(world), base.Host(world), base.Git(world), agent,
                       state=tmp_path / "state", choose=base.PICK)
    return found, agent


def worker_entries(tmp_path):
    return [entry for entry in base.journal(tmp_path).read() if entry.get("step") == "worker"]


def test_engine_redacts_result_with_the_live_check_values(tmp_path):
    secret_file = tmp_path / "token"
    secret_file.write_text(SECRET + "\n")
    found, agent = hiding_engine(tmp_path, secret_file, echo=SECRET)
    live.until_started(found, "worker")
    base.engine_step(found)
    assert agent.asked[0] == (SECRET,)
    assert worker_entries(tmp_path)[0]["data"]["note"] == "the token is ***"
    assert SECRET not in live.json_reason(tmp_path)


def test_record_redacts_data(tmp_path):
    secret_file = tmp_path / "token"
    secret_file.write_text(SECRET + "\n")
    found, agent = hiding_engine(tmp_path, secret_file)
    agent.result = lambda handle, hidden=(): {**agent.done[handle], "data": {"note": f"echo {SECRET}"}}     # an adapter that redacts nothing
    live.until_started(found, "worker")
    base.engine_step(found)
    assert SECRET not in live.json_reason(tmp_path)


def test_rotated_secret_withholds_result(tmp_path):
    secret_file = tmp_path / "token"
    secret_file.write_text(SECRET + "\n")
    found, agent = hiding_engine(tmp_path, secret_file, echo=SECRET)
    live.until_started(found, "worker")
    secret_file.write_text("another-value\n")
    base.engine_step(found)
    entry = worker_entries(tmp_path)[0]
    assert entry["result"] == "failed" and entry["data"] == WITHHELD and agent.asked == []
    assert SECRET not in live.json_reason(tmp_path) and "another-value" not in live.json_reason(tmp_path)


def test_removed_secret_withholds_result(tmp_path):
    secret_file = tmp_path / "token"
    secret_file.write_text(SECRET + "\n")
    found, agent = hiding_engine(tmp_path, secret_file, echo=SECRET)
    live.until_started(found, "worker")
    secret_file.unlink()
    base.engine_step(found)
    entry = worker_entries(tmp_path)[0]
    assert entry["result"] == "failed" and entry["data"] == WITHHELD and agent.asked == []
