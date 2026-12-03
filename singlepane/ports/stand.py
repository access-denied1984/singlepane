"""Stand allocation port and adapter registry."""

import importlib
from typing import Any, Literal, Protocol, TypedDict


class Lease(TypedDict):
    id: str
    lease_until: str | None


class Stand(Protocol):
    def allocate(self, run: dict[str, Any], head: str, resources: list) -> Lease | None: ...
    def extend(self, id: str) -> None: ...
    def release(self, id: str) -> Literal["released", "unconfirmed"]: ...
    def status(self, id: str) -> Literal["active", "gone", "unknown"]: ...


class StandError(Exception):
    def __init__(self, kind: Literal["refused", "unreachable", "unknown"], message: str):
        super().__init__(message)
        self.kind = kind


FACTORIES = {}
BUILTIN = {"none": "singlepane.adapters.stand_none",
           "allocation_server": "singlepane.adapters.allocation_server"}


def register(name):
    def decorate(factory):
        FACTORIES[name] = factory
        return factory
    return decorate


def build(name, options):
    if name not in FACTORIES and name in BUILTIN:
        importlib.import_module(BUILTIN[name])
    if name not in FACTORIES:
        raise StandError("refused", f"stand adapter {name!r} is not registered")
    return FACTORIES[name](options)
