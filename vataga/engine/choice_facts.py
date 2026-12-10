"""The `choice` scope of a condition: facts about the provider choice of one role (model rules), read from recorded readings only.

No fact here runs a reader or makes a request: `Recorded` answers from `providers.stored_readings` alone. A null result (`used`)
follows the evaluator (`cel.py:_compare`): `<`, `>`, `<=`, `>=` and `== <value>` are false, `!= <value>` is true; `open`, `on_credits`
and `has_reading` are false, never null. A new need adds a fact here, never syntax.
"""
from dataclasses import dataclass
from datetime import timezone
from typing import Callable

from . import cel, model_use, providers
from .fact_registry import Cost

WINDOWS = ("five_hour", "week")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class Recorded:
    """The recorded readings of one choice; never runs a reader. `stored` is `providers.stored_readings(...)`; None: nothing is recorded."""

    def __init__(self, loaded, now_, stored=None):
        self.loaded, self.now_, self.stored = loaded, now_, stored

    def windows(self, provider):
        """The recorded reading of a subscription (a window that has reset counts as empty), else None."""
        if self.stored is None or self.loaded.value(f"providers.{provider}.kind") != "subscription":
            return None
        client = self.loaded.value(f"providers.{provider}.client")
        return self.stored(provider, client) if client else None

    def verdict(self, provider):
        """Whether the provider's verdict over its recorded reading is open; False without a record."""
        if self.stored is None:
            return False
        return providers.provider_status(self.loaded, provider, self.now_, stored=self.stored).open


def _used(recorded, provider, window):
    found = recorded.windows(provider)
    if found is None:
        return None
    return found[WINDOWS.index(window)].used_pct


def _on_credits(recorded, provider):
    found = recorded.windows(provider)
    credits = getattr(found, "credits", None)
    return bool(credits is not None and credits.out_of_plan and credits.has_credits and not credits.spend_control_reached)


def _group_used(pick):
    def read(recorded, group, window):
        values = [value for member in recorded.loaded.value(f"provider_groups.{group}", []) if (value := _used(recorded, member, window)) is not None]
        return pick(values) if values else None
    return read


def _average(values):
    return (2 * sum(values) + len(values)) // (2 * len(values))         # rounded half up


@dataclass(frozen=True)
class ChoiceFact:
    name: str
    type: str
    args: tuple                     # kinds: "provider" | "group" | "window" | "int"
    read: Callable                  # (recorded, *args) -> value | None
    cost: Cost = Cost()
    rooted: bool = False            # `read` also takes `root=`: the state root the journals are under


def _fact(name, type, args, read, cost=Cost(), rooted=False):
    return name, ChoiceFact(name, type, args, read, cost, rooted)


CHOICE_FACTS = dict([
    _fact("role", "string", (), lambda recorded: None),          # answered by `ChoiceEnv`, which knows the role
    _fact("hour", "int", (), lambda recorded: recorded.now_.astimezone(timezone.utc).hour),
    _fact("weekday", "string", (), lambda recorded: WEEKDAYS[recorded.now_.astimezone(timezone.utc).weekday()]),
    _fact("has_reading", "bool", ("provider",), lambda recorded, provider: recorded.windows(provider) is not None),
    _fact("used", "int", ("provider", "window"), _used),
    _fact("used_min", "int", ("group", "window"), _group_used(min)),
    _fact("used_avg", "int", ("group", "window"), _group_used(_average)),
    _fact("used_max", "int", ("group", "window"), _group_used(max)),
    _fact("open", "bool", ("provider",), lambda recorded, provider: recorded.verdict(provider)),
    _fact("on_credits", "bool", ("provider",), _on_credits),
    _fact("credits_allowed", "bool", ("provider",),
          lambda recorded, provider: recorded.loaded.value(f"providers.{provider}.credits") == "allow"),
    _fact("started", "int", ("provider", "int"), lambda recorded, provider, hours, root=None: model_use.started(root, provider, hours, recorded.now_)
          if root is not None else 0, Cost(rate="per_decision"), rooted=True),
    _fact("running", "int", ("provider",), lambda recorded, provider, root=None: model_use.running(root, provider) if root is not None else 0,
          Cost(rate="per_decision"), rooted=True),
])


class ChoiceScope:
    """`cel.check` scope: the names and calls of a choice, arguments checked against the loaded settings."""

    def __init__(self, loaded):
        self.loaded = loaded

    def name(self, parts):
        if len(parts) != 1:
            return None
        found = CHOICE_FACTS.get(parts[0])
        if found is None or found.args:
            return None
        return cel.Sig(found.type, enum=WEEKDAYS if found.name == "weekday" else ())

    def call(self, name, args):
        found = CHOICE_FACTS.get(name)
        if found is None or not found.args:
            return None
        if len(args) != len(found.args):
            raise cel.CelError(f"{name} takes {len(found.args)} argument(s), got {len(args)}", getattr(args[0], "at", 0) if args else 0)
        for kind, arg in zip(found.args, args):
            self._argument(name, kind, arg)
        return cel.Sig(found.type)

    def _argument(self, name, kind, arg):
        value = arg.value if isinstance(arg, cel.Lit) else None
        if kind == "int":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise cel.CelError(f"{name}: an int literal >= 0 is expected", arg.at)
            return
        if not isinstance(value, str):
            raise cel.CelError(f"{name}: a string literal is expected for the {kind}", arg.at)
        if kind == "window":
            known = WINDOWS
        else:
            known = self.loaded.names("providers" if kind == "provider" else "provider_groups")
        if value not in known:
            raise cel.CelError(f"{name}: {value!r} is not a {kind} (known: {', '.join(known)})", arg.at)


class ChoiceEnv:
    """`cel.evaluate` env of one choice for `role` at `now_`, over `recorded`."""

    def __init__(self, recorded, role, now_, state_root=None):
        self.recorded, self.role, self.now_, self.state_root = recorded, role, now_, state_root

    def name(self, parts):
        if parts == ("role",):
            return self.role
        return CHOICE_FACTS[parts[0]].read(self.recorded)

    def call(self, name, args):
        found = CHOICE_FACTS[name]
        return found.read(self.recorded, *args, **({"root": self.state_root} if found.rooted else {}))
