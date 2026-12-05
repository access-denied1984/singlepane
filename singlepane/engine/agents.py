"""The agent adapters, chosen by settings: `[agent] adapter` names one of `AGENTS`, and `[agents.<name>]` holds its command lines.

An adapter is a factory `Settings -> Agent` (the port of singlepane/engine/agent.py). A later one (an editor extension, a
terminal multiplexer, a process adapter in any language) is one more entry here and one more table in the settings.
"""
import shlex
from collections.abc import Callable
from pathlib import Path

from .adapters import claude_agent, codex_agent, hermes_agent
from .agent import Agent

AGENTS: dict[str, Callable[..., Agent]] = {      # the factory takes the settings (and, for tests, a state folder)
    "hermes": hermes_agent.connect,
    "claude": claude_agent.connect,
    "codex": codex_agent.connect,
}


def adapter_name(loaded):
    return loaded.value("agent.adapter", "claude")


def connect(loaded, state=None) -> Agent:
    """The agent adapter the settings choose."""
    from .settings import SettingsError
    name = adapter_name(loaded)
    if name not in AGENTS:       # settings.check already refuses it; a Settings built by hand is not checked
        raise SettingsError(f"{loaded.where('agent.adapter')}: agent.adapter must be one of {', '.join(AGENTS)}, not {name!r}")
    return AGENTS[name](loaded, state=state)


def words_of(loaded, model, **more):
    """The words a chat command of the chosen adapter is formatted with: the provider's (`profile` of Hermes, `config_dir`)."""
    provider = model.partition(":")[0]
    name = adapter_name(loaded)
    config_dir = loaded.value(f"providers.{provider}.config_dir")
    return {"provider": provider, "model": model.partition(":")[2],
            "profile": loaded.table("agents.hermes.profiles").get(provider, provider),
            "config_dir": str(Path(config_dir).expanduser()) if config_dir else "", **more}


def chat_argv(loaded, model, session, text=None):
    """The command that opens `session` of the chosen adapter (`chat`), or sends `text` to it (`chat_send`)."""
    command = loaded.value(f"agents.{adapter_name(loaded)}.{'chat' if text is None else 'chat_send'}")
    words = words_of(loaded, model, session=session, text=text or "")
    return [word.format(**words) for word in shlex.split(command)]


def agent_env(loaded, model):
    """The variables the chosen adapter adds to its environment for `model`'s provider (`env`; empty values left out)."""
    words = words_of(loaded, model)
    found = {key: value.format(**words) for key, value in loaded.table(f"agents.{adapter_name(loaded)}.env").items()}
    return {key: value for key, value in found.items() if value}
