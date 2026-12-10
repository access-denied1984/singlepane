"""Model rules: settings that edit a role's list of models by a condition over the `choice` scope (choice_facts.py).

This module reads and checks the settings; a rule is refused at load through `loaded.fail(path, message)`.
"""
from dataclasses import dataclass

from . import cel
from .choice_facts import ChoiceScope

ACTION_KEYS = {"replace": ("models",), "prepend": ("models",), "append": ("models",), "remove": ("models",)}
ANY_ROLE = "*"


@dataclass(frozen=True)
class Rule:
    name: str
    when: str
    roles: tuple
    action: str
    models: tuple
    by: str | None = None
    direction: str = "asc"
    weights: tuple = ()
    window_hours: int = 24
    hold: int = 0
    order: int = 0


def rules(loaded):
    """The rules of the settings, sorted by (`order`, name)."""
    found = []
    for name in loaded.names("model_rules"):
        def get(key, default=None, name=name):
            return loaded.value(f"model_rules.{name}.{key}", default)
        found.append(Rule(name, get("when", "true"), tuple(get("roles", [ANY_ROLE])), get("action"), tuple(get("models", [])),
                          order=get("order", 0)))
    return sorted(found, key=lambda rule: (rule.order, rule.name))


def _models(loaded, path):
    providers = loaded.names("providers")
    for model in loaded.value(path, []):
        provider, _, name = model.partition(":")
        if not name:
            loaded.fail(path, f"{model!r} is not provider:model")
        if provider not in providers:
            loaded.fail(path, f"{model!r}: unknown provider {provider!r} (known: {', '.join(providers)})")


def check(loaded):
    """Refuse a group member that is no provider, and a rule with an unknown action, a missing key, a bad model, an unknown role
    or a condition that does not parse, is not bool or names a fact outside the `choice` scope."""
    providers = loaded.names("providers")
    for group in loaded.names("provider_groups"):
        path = f"provider_groups.{group}"
        for member in loaded.value(path, []):
            if member not in providers:
                loaded.fail(path, f"names {member!r}, which is not a provider (known: {', '.join(providers)})")
    roles = loaded.names("roles")
    for name in loaded.names("model_rules"):
        base = f"model_rules.{name}"
        action = loaded.value(f"{base}.action")
        if action is None:
            loaded.fail(next(path for path in loaded.values if path.startswith(f"{base}.")), "needs an action")
        if action not in ACTION_KEYS:
            loaded.fail(f"{base}.action", f"{action!r} is not an action (known: {', '.join(ACTION_KEYS)})")
        for key in ACTION_KEYS[action]:
            if f"{base}.{key}" not in loaded.values:
                loaded.fail(f"{base}.action", f"{action!r} needs the key {key!r}")
        _models(loaded, f"{base}.models")
        for role in loaded.value(f"{base}.roles", []):
            if role != ANY_ROLE and role not in roles:
                loaded.fail(f"{base}.roles", f"names {role!r}, which is not a role (known: {', '.join(roles)})")
        try:
            cel.check(cel.parse(loaded.value(f"{base}.when", "true")), ChoiceScope(loaded))
        except cel.CelError as error:
            loaded.fail(f"{base}.when", f"is not a bool condition of the choice scope: {error}")
