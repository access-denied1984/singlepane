"""Model client port contract."""
from typing import Literal, Protocol, TypedDict


class UsageWindow(TypedDict):
    window: str
    used_pct: int
    resets_at: str | None


class SubagentFile(TypedDict):
    path: str
    content: str


class Capabilities(TypedDict):
    models: list[str]
    efforts: list[str]


class ModelClient(Protocol):
    def usage(self) -> list[UsageWindow]: ...
    def subagent_file(self, role: str, model: str, effort: Literal["low", "medium", "high", "xhigh"], text: str) -> SubagentFile: ...
    def capabilities(self) -> Capabilities: ...
