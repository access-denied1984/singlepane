"""The agent adapters, chosen by settings: `[agent] adapter` names one of `AGENTS`, and `[agents.<name>]` holds its command lines.

An adapter is a factory `Settings -> Agent` (the port of vataga/engine/agent.py). A later one (an editor extension, a
terminal multiplexer, a process adapter in any language) is one more entry here and one more table in the settings.
"""
import inspect
import json
import os
import re
import shlex
from collections.abc import Callable
from pathlib import Path

from . import machine_file, processes
from .adapters import claude_agent, codex_agent, hermes_agent
from .agent import UNKNOWN, Agent, AgentError

AGENTS: dict[str, Callable[..., Agent]] = {      # the factory takes the settings (and, for tests, a state folder)
    "hermes": hermes_agent.connect,
    "claude": claude_agent.connect,
    "codex": codex_agent.connect,
}


def adapter_name(loaded, provider=None):
    """The adapter that runs `provider`'s models: its own `agent`, else `[agent] adapter`."""
    return (provider and loaded.value(f"providers.{provider}.agent")) or loaded.value("agent.adapter", "claude")


def build(loaded, name, state=None) -> Agent:
    from .settings import SettingsError
    if name not in AGENTS:       # settings.check already refuses it; a Settings built by hand is not checked
        raise SettingsError(f"{loaded.where('agent.adapter')}: agent.adapter must be one of {', '.join(AGENTS)}, not {name!r}")
    return AGENTS[name](loaded, state=state)


class RoutedAgent:
    """The port over several adapters: a model is run by the adapter of its provider; a handle is read by the adapter that
    started it (the state folder names the model). One adapter is built at first use."""

    def __init__(self, loaded, state=None):
        self.loaded, self.state, self.built = loaded, state, {}

    def adapter(self, name):
        if name not in self.built:
            self.built[name] = build(self.loaded, name, self.state)
        return self.built[name]

    def home(self, handle):
        return Path(self.state) / handle if self.state else processes.STATE / handle

    def start(self, role, model, folder, prompt, effort="medium", handle=None, env=None, tools=()):
        name = adapter_name(self.loaded, model.partition(":")[0])
        return self.adapter(name).start(role, model, folder, prompt, effort, handle, env, **({"tools": tuple(tools)} if tools else {}))

    def of(self, handle):
        try:
            info = json.loads((self.home(handle) / "agent.json").read_text())
        except (OSError, ValueError):
            return None
        return self.adapter(adapter_name(self.loaded, info.get("model", "").partition(":")[0]))

    def poll(self, handle):
        agent = self.of(handle)
        return UNKNOWN if agent is None else agent.poll(handle)

    def result(self, handle, hidden=()):
        agent = self.of(handle)
        if agent is None:
            raise RuntimeError(f"agent {handle} was never started")
        if not hidden:
            return agent.result(handle)
        if "hidden" not in inspect.signature(agent.result).parameters:
            raise AgentError("hidden not supported")
        return agent.result(handle, hidden=hidden)

    def scrub(self, handle, hidden=None):
        """The adapter's scrub of the agent folder (see `ProcessAgent.scrub`); an adapter without one has nothing to scrub."""
        agent = self.of(handle)
        scrub = getattr(agent, "scrub", None)
        return True if scrub is None else scrub(handle, hidden)

    def pending_scrubs(self):
        return processes.unscrubbed(Path(self.state) if self.state else processes.STATE)

    def stop(self, handle, force=False):
        agent = self.of(handle)
        return "gone" if agent is None else agent.stop(handle, force)


def connect(loaded, state=None) -> Agent:
    """The agent the settings choose: each provider's models run on its adapter (`[agent] adapter` unless it names one)."""
    return RoutedAgent(loaded, state=state)


def words_of(loaded, model, **more):
    """The words a chat command of the chosen adapter is formatted with: the provider's (`profile` of Hermes, `config_dir`)."""
    provider = model.partition(":")[0]
    name = adapter_name(loaded, provider)
    config_dir = loaded.value(f"providers.{provider}.config_dir")
    return {"provider": provider, "model": model.partition(":")[2],
            "profile": loaded.table("agents.hermes.profiles").get(provider, provider),
            "config_dir": str(Path(config_dir).expanduser()) if config_dir else "", **more}


def chat_argv(loaded, model, session, text=None):
    """The command that opens `session` of the chosen adapter (`chat`), or sends `text` to it (`chat_send`)."""
    command = loaded.value(f"agents.{adapter_name(loaded, model.partition(':')[0])}.{'chat' if text is None else 'chat_send'}")
    words = words_of(loaded, model, session=session, text=text or "")
    return [word.format(**words) for word in shlex.split(command)]


EXTERNAL = re.compile(r"\{(env|file):([^{}]+)\}")      # a value that is exactly `{env:NAME}` or `{file:PATH}`


def env_value(adapter, key, value, words):
    """One `env` value: `{env:NAME}` and `{file:PATH}` give the variable's or the stripped file's text, passed verbatim (braces
    in it stay); any other value is formatted with `words`. A missing variable or file is a `SettingsError` naming the key."""
    found = EXTERNAL.fullmatch(value)
    if found is None:
        return value.format(**words)
    kind, name = found.groups()
    from .settings import SettingsError        # settings imports this module
    path = f"agents.{adapter}.env.{key}"
    toml = machine_file.key_text(("agents", adapter, "env", key))
    if kind == "env":
        if name not in os.environ:
            raise SettingsError(f"{path}: the environment variable {name} is not set", path, toml)
        return os.environ[name]
    try:
        return Path(name).expanduser().read_text().strip()
    except (OSError, UnicodeDecodeError) as error:
        raise SettingsError(f"{path}: cannot read {name}: {error.__class__.__name__}", path, toml) from None


def agent_env(loaded, model):
    """The variables the chosen adapter adds to its environment for `model`'s provider (`env`; empty values left out)."""
    words = words_of(loaded, model)
    adapter = adapter_name(loaded, model.partition(":")[0])
    found = {key: env_value(adapter, key, value, words) for key, value in loaded.table(f"agents.{adapter}.env").items()}
    return {key: value for key, value in found.items() if value}
