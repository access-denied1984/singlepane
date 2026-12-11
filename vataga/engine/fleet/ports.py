"""Placement and lifecycle interface for a fleet of daemons."""
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ..daemon import Daemon


@dataclass(frozen=True)
class Here:
    pass


@dataclass(frozen=True)
class Elsewhere:
    machine: str


@dataclass(frozen=True)
class Hold:
    reason: str


Placement = Here | Elsewhere | Hold


class Fleet(Protocol):
    def place(self, daemon: "Daemon", reference: str, begun: bool) -> Placement: ...
    def send(self, daemon: "Daemon", reference: str, placement: Elsewhere) -> None: ...
    def here(self, reference: str) -> bool: ...
    def discovers(self, repository: str) -> bool: ...
    def root_of(self, reference: str) -> Path | None: ...
    def notifies(self) -> bool: ...
    def tick(self, daemon: "Daemon") -> None: ...
    def start(self, daemon: "Daemon") -> None: ...
    def stop(self) -> None: ...
