"""The input blocks a role is told at its start (`roles.<r>.inputs`): a registry of named blocks, each read from the tracker when the role starts."""
from dataclasses import dataclass
from typing import Callable

from .fact_registry import Cost
from ..ports.tracker import TrackerError


class InputUnavailable(Exception):
    """A read a block needs failed: the role is not started, the step is tried again."""


@dataclass(frozen=True)
class Input:
    name: str
    text: Callable           # (ctx) -> the block; raises InputUnavailable(reason) when a read fails
    cost: Cost               # calls per role start


def origin_number(ctx):
    """The task the reference is about: its own, else the one it came from."""
    return ctx.facts.task.number if ctx.facts.task else ctx.facts.origin


def open_cards(ctx):
    number = origin_number(ctx)
    try:
        epic = ctx.tracker.epic_of(number) if number is not None else None
        members = ctx.tracker.epic_members(epic) if epic else []
    except TrackerError as error:
        raise InputUnavailable(str(error)) from None
    if not epic:
        return "(the task is in no epic)"
    lines = [f"#{task.number} {task.title} ({task.status})" for task in members if task.state == "open"]
    return "\n".join(lines) if lines else "(the epic has no open cards)"


INPUTS = {"open_cards": Input("open_cards", open_cards, Cost(2, "per_decision"))}


def blocks(ctx, role):
    """The blocks of `roles.<role>.inputs` in list order, each `## <name>` and its text."""
    found = []
    for name in ctx.loaded.value(f"roles.{role}.inputs", []):
        try:
            found.append(f"## {name}\n{INPUTS[name].text(ctx)}\n")
        except InputUnavailable as error:
            raise InputUnavailable(f"input {name}: {error}") from None
    return "".join(found)
