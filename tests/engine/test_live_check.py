"""`repositories.<r>.live_check`: the instructions, environment and roles of the live check, handed to the roles that run it."""
from vataga import shipped
import time
from pathlib import Path

import pytest

from vataga.engine import agents, processes, run, settings
from vataga.engine.agent import AgentError
from tests.engine import test_run as base
from tests.engine.test_settings_api import engine_text, folder, put, server      # noqa: F401  (fixtures)

KEY = "repositories.demo.live_check"


class EnvAgent(base.Agent):
    """The test agent that also records the `env` a role was started with."""

    def start(self, role, model, folder, prompt, effort="medium", handle=None, env=None):
        super().start(role, model, folder, prompt, effort, handle)
        self.started[-1]["env"] = env
        return handle

    def result(self, handle, hidden=()):
        return self.done[handle]


def machine(tmp_path, text):
    (tmp_path / "engine.toml").write_text('[skills]\nadapter = "none"\n' + text)
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def engine(tmp_path, text, script=None):
    world = base.World(tmp_path)
    agent = EnvAgent(world, script or base.SCRIPT)
    found = run.Engine(machine(tmp_path, text), base.REPOSITORY, base.Tracker(world), base.Host(world), base.Git(world), agent,
                       state=tmp_path / "state", choose=base.PICK)
    return found, agent


def until_started(found, role):
    for _ in range(12):
        outcome = base.engine_step(found)
        if outcome.decision.name == role and outcome.result in ("started", "failed"):
            return outcome
    raise AssertionError(f"{role} never started")


def live(tmp_path, instructions="live.md", env="", roles='["worker"]'):
    (tmp_path / "live.md").write_text("Open the page and click Buy.\n")
    return f'[repositories.demo.live_check]\ninstructions = "{instructions}"\nroles = {roles}\n[repositories.demo.live_check.env]\n{env}'


def test_live_check_prompt(tmp_path):
    found, agent = engine(tmp_path, live(tmp_path))
    until_started(found, "worker")
    assert "Open the page and click Buy." in agent.started[0]["prompt"]


def test_live_check_prompt_only_for_roles(tmp_path):
    found, agent = engine(tmp_path, live(tmp_path, roles='["reviewer"]'))
    until_started(found, "worker")
    assert "click Buy" not in agent.started[0]["prompt"]


def test_instruction_path_outside_refused(tmp_path):
    outside = tmp_path.parent / "outside-live.md"
    outside.write_text("secret plan\n")
    found, agent = engine(tmp_path, live(tmp_path, instructions=str(outside)))
    outcome = until_started(found, "worker")
    assert outcome.result == "failed" and agent.started == []
    assert "live_check.instructions" in json_reason(tmp_path)


def json_reason(tmp_path):
    return "\n".join(str(entry) for entry in base.journal(tmp_path).read())


def test_live_check_env_only_to_roles(tmp_path):
    secret = tmp_path / "token"
    secret.write_text("s3cret\n")
    found, agent = engine(tmp_path, live(tmp_path, env=f'TOKEN = "{{file:{secret}}}"\n'))
    until_started(found, "worker")
    until_started(found, "reviewer")
    by_role = {entry["role"]: entry for entry in agent.started}
    assert by_role["worker"]["env"] == {"TOKEN": "s3cret"}
    assert not by_role["reviewer"]["env"] and "click Buy" not in by_role["reviewer"]["prompt"]


def test_live_check_env_not_in_prompt_or_journal(tmp_path):
    secret = tmp_path / "token"
    secret.write_text("s3cret-value\n")
    found, agent = engine(tmp_path, live(tmp_path, env=f'TOKEN = "{{file:{secret}}}"\n'))
    until_started(found, "worker")
    assert "s3cret-value" not in agent.started[0]["prompt"] and "s3cret-value" not in json_reason(tmp_path)


def test_value_with_newline_refused(tmp_path):
    secret = tmp_path / "token"
    secret.write_text("first-zq7\nsecond-zq7\n")
    found, agent = engine(tmp_path, live(tmp_path, env=f'TOKEN = "{{file:{secret}}}"\n'))
    outcome = until_started(found, "worker")
    assert outcome.result == "failed" and agent.started == []
    assert "TOKEN" in json_reason(tmp_path) and "first-zq7" not in json_reason(tmp_path)


def test_env_unreadable_names_key(tmp_path):
    found, agent = engine(tmp_path, live(tmp_path, env=f'TOKEN = "{{file:{tmp_path / "missing"}}}"\n'))
    outcome = until_started(found, "worker")
    assert outcome.result == "failed" and agent.started == []
    assert "TOKEN" in json_reason(tmp_path)


def test_env_reference_refused(server, folder, tmp_path):        # noqa: F811
    for value in ("abc", "{env:HOME}"):
        status, answer = put(server, folder, {f"{KEY}.env.TOKEN": value})
        assert status == 400 and "live_check.env.TOKEN" in (answer.get("path") or "") + answer["error"]
    assert put(server, folder, {f"{KEY}.env.TOKEN": "{file:~/t}"})[0] == 200
    (tmp_path / "engine.toml").write_text(f'[{KEY}.env]\nTOKEN = "{{env:HOME}}"\n')
    with pytest.raises(settings.SettingsError, match="TOKEN"):
        settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def test_public_cannot_set_live_check(server, folder):          # noqa: F811
    for key, value in ((f"{KEY}.instructions", "x.md"), (f"{KEY}.roles", ["worker"]), ("repository_defaults.live_check.env.T", "{file:/t}")):
        assert put(server, folder, {key: value}, listener="public")[0] == 403
    assert "x.md" not in engine_text(folder)


def test_live_check_env_reaches_process(tmp_path):
    out = tmp_path / "out"
    adapter = processes.ProcessAgent("sh -c {prompt}", lambda lines: None, state=tmp_path / "agents")
    work = tmp_path / "work"
    work.mkdir()
    handle = adapter.start("worker", "p:m", str(work), f'printf %s "$LC_TOKEN" > {out}', env={"LC_TOKEN": "abc"})
    for _ in range(100):
        if adapter.poll(handle) == "finished":
            break
        time.sleep(0.05)
    assert out.read_text() == "abc"
    assert "abc" not in (tmp_path / "agents" / handle / "agent.json").read_text()


def test_routed_agent_passes_env_and_an_adapter_without_env_refuses(tmp_path, monkeypatch):
    seen = []

    class Plain:
        def start(self, role, model, folder, prompt, effort="medium", handle=None, env=None):
            seen.append(env)
            if env:
                raise AgentError("env not supported")
            return handle

    routed = agents.RoutedAgent(machine(tmp_path, ""))
    routed.built["claude"] = Plain()
    assert routed.start("worker", "claude:sonnet", "/f", "go", handle="h") == "h" and seen == [None]
    with pytest.raises(AgentError, match="env not supported"):
        routed.start("worker", "claude:sonnet", "/f", "go", handle="h", env={"A": "1"})
    assert seen[-1] == {"A": "1"}
