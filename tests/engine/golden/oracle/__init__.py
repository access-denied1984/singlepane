"""The frozen old decider: `settings()`, `workflow()`, `decide()` and `as_tuple()` (see SOURCE for what is copied)."""
from dataclasses import fields, is_dataclass

from tests.engine.golden.oracle import decide_frozen
from tests.engine.golden.oracle.settings_frozen import FrozenSettings
from tests.engine.golden.oracle.steps_frozen import STEPS


def settings():
    return FrozenSettings()


def workflow(name, repository=None):
    """The frozen `Workflow.from_settings` over the frozen defaults and `STEPS`."""
    return decide_frozen.Workflow.from_settings(settings(), name, STEPS, repository)


def decide(workflow, facts, journal):
    return decide_frozen.decide(workflow, facts, journal)


def as_tuple(decision):
    """`(type name, *fields)`: frozen and live decision classes compare through it."""
    return (type(decision).__name__, *(getattr(decision, f.name) for f in fields(decision))) if is_dataclass(decision) else decision
