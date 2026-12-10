"""What `decide` returns: run a step, wait, ask the owner, or end."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Step:
    name: str
    token: str = ""
    via: str = ""             # the interrupt an excursion runs for


@dataclass(frozen=True)
class Wait:
    step: str
    token: str = ""


@dataclass(frozen=True)
class Ask:
    step: str                 # the question: a step, or "<role>: round limit"
    options: dict             # option -> step to go to (empty: the owner answers in the step's own entry)
    token: str = ""


@dataclass(frozen=True)
class End:
    reason: str


Decision = Step | Wait | Ask | End
