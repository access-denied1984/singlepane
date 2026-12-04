"""The agent port: a role runs as an agent in a folder, and its verdict and session are read when it has finished.

The role writes `.singlepane/result.json` in its folder: `{"verdict": "...", "data": {...}}`. An agent that left no
such file, an invalid one, or ended badly has the verdict `failed`, with the reason in `data["reason"]`.
"""
from typing import Protocol, TypedDict

RESULT_FILE = ".singlepane/result.json"
FAILED = "failed"
RUNNING, FINISHED = "running", "finished"


class AgentResult(TypedDict):
    verdict: str
    data: dict
    session: str | None     # the agent's own session id, as its output reports it; none when the output had none


class Agent(Protocol):
    def start(self, role: str, model: str, folder: str, prompt: str, effort: str = "medium") -> str:
        """Starts `role` on `model` (`provider:model`) with `effort` in `folder`; returns the handle."""
        ...

    def poll(self, handle: str) -> str:
        """`running` or `finished`; it answers after the engine's own restart too."""
        ...

    def result(self, handle: str) -> AgentResult:
        """The result of a finished agent; the same answer on every call."""
        ...
