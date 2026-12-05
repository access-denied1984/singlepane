"""The skills port: working practices (test first, debugging, verification before "done", review) a role is told to follow.

A skill set is an adapter behind it, chosen by `[skills] adapter` (singlepane/engine/skills.py); the engine names no set.
Each role lists the practices it uses as `roles.<role>.skills`; where an agent keeps the skills it can load is data of the adapter.
"""
from typing import Protocol


class Skills(Protocol):
    def ready(self, agent_adapter: str, names: list[str]) -> list[str]:
        """The `names` the agent adapter (`hermes`, `claude`, `codex`) has no installed skill for, read from where it keeps its set."""
        ...

    def prompt(self, names: list[str]) -> str:
        """The lines added to a role's task text telling it to load and follow `names`; empty when there is nothing to follow."""
        ...

    def install(self, agent_adapter: str) -> str:
        """How the owner installs the set for the agent adapter; empty when the set needs no installing."""
        ...
