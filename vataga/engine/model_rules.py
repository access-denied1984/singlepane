"""Model rules: settings that edit a role's list of models by a condition over the `choice` scope (choice_facts.py).

This module reads and checks the settings; a rule is refused at load through `loaded.fail(path, message)`.
"""
import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path

from . import cel
from .choice_facts import CHOICE_FACTS, ChoiceScope

ACTION_KEYS = {"replace": ("models",), "prepend": ("models",), "append": ("models",), "remove": ("models",),
               "order": ("by",), "share": ("weights",)}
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
                          get("by"), get("direction", "asc"), tuple(loaded.table(f"model_rules.{name}.weights").items()),
                          get("window_hours", 24), get("hold", 0), get("order", 0)))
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
            if f"{base}.{key}" not in loaded.values and not any(path.startswith(f"{base}.{key}.") for path in loaded.values):
                loaded.fail(f"{base}.action", f"{action!r} needs the key {key!r}")
        _models(loaded, f"{base}.models")
        if action == "order":
            fact = CHOICE_FACTS.get(loaded.value(f"{base}.by"))
            if fact is None or fact.type != "int" or fact.args != ("provider",):
                known = [name for name, one in CHOICE_FACTS.items() if one.type == "int" and one.args == ("provider",)]
                loaded.fail(f"{base}.by", f"{loaded.value(f'{base}.by')!r} is not an int fact of one provider (known: {', '.join(known)})")
        for key in loaded.table(f"{base}.weights"):
            if key not in providers:
                loaded.fail(f"{base}.weights.{key}", f"{key!r} is not a provider (known: {', '.join(providers)})")
        for role in loaded.value(f"{base}.roles", []):
            if role != ANY_ROLE and role not in roles:
                loaded.fail(f"{base}.roles", f"names {role!r}, which is not a role (known: {', '.join(roles)})")
        try:
            cel.check(cel.parse(loaded.value(f"{base}.when", "true")), ChoiceScope(loaded))
        except cel.CelError as error:
            loaded.fail(f"{base}.when", f"is not a bool condition of the choice scope: {error}")


def _replace(rule, models, env):
    return list(rule.models)


def _prepend(rule, models, env):
    return [*rule.models, *(model for model in models if model not in rule.models)]


def _append(rule, models, env):
    return [*(model for model in models if model not in rule.models), *rule.models]


def _remove(rule, models, env):
    return [model for model in models if model not in rule.models]


def _provider(model):
    return model.partition(":")[0]


def _order(rule, models, env):
    """`models` sorted by the fact `rule.by` of each model's provider (`asc` or `desc`); no value last; ties keep the list's order."""
    values = {provider: env.call(rule.by, (provider,)) for provider in dict.fromkeys(_provider(model) for model in models)}
    sign = -1 if rule.direction == "desc" else 1

    def key(model):
        value = values[_provider(model)]
        return (value is None, 0 if value is None else sign * value)
    return sorted(models, key=key)


def _share(rule, models, env):
    """Providers grouped in first-occurrence order, the listed ones by runs started over weight (least first, stable), the others after;
    the models of one provider keep their order."""
    groups = {}
    for model in models:
        groups.setdefault(_provider(model), []).append(model)
    weights = dict(rule.weights)
    ratio = {provider: Fraction(env.call("started", (provider, rule.window_hours)) or 0, weights[provider]) for provider in groups if provider in weights}
    ordered = sorted(groups, key=lambda provider: (provider not in weights, ratio.get(provider, 0)))
    return [model for provider in ordered for model in groups[provider]]


APPLY = {"replace": _replace, "prepend": _prepend, "append": _append, "remove": _remove, "order": _order, "share": _share}


@dataclass(frozen=True)
class Edited:
    """A role's list after its rules: `matched` the names of the rules that applied, `notes` why a rule was not evaluated,
    `commits` the held rules newly true, as `(rule name, digest of its settings)`."""
    models: list
    matched: tuple = ()
    notes: tuple = ()
    commits: tuple = ()


class _Unread:
    """`env` that remembers the providers a fact was asked about and answered None for."""

    def __init__(self, env):
        self.env, self.unread = env, []

    def name(self, parts):
        return self.env.name(parts)

    def call(self, name, args):
        value = self.env.call(name, args)
        if value is None and CHOICE_FACTS[name].args[:1] == ("provider",) and args[0] not in self.unread:
            self.unread.append(args[0])
        return value


HOLD_FILE = "model_rules.json"


def digest(rule):
    """A digest of the settings of `rule`: a hold belongs to the rule as it was when the hold began."""
    return hashlib.sha256(json.dumps(asdict(rule), sort_keys=True, default=str).encode()).hexdigest()


def _holds(state):
    """The holds `<state>/model_rules.json` records; a missing or malformed file is no hold."""
    try:
        found = json.loads((Path(state) / HOLD_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _since(held, rule, role, text):
    """When the recorded hold of `rule` for `role` began; None when there is none or it was recorded for other settings of the rule."""
    entry = held.get(f"{rule.name}|{role}")
    try:
        if entry["text"] != text:
            return None
        return datetime.fromisoformat(entry["since"])
    except (KeyError, TypeError, ValueError):
        return None


def commit_holds(state, role, commits, now_):
    """Begin the holds `commits` (`Edited.commits`) of `role` at `now_`: one atomic write (a temp file in the folder, then a rename)."""
    if not commits:
        return
    folder = Path(state)
    folder.mkdir(parents=True, exist_ok=True)
    held = _holds(folder)
    for name, text in commits:
        held[f"{name}|{role}"] = {"since": now_.isoformat(), "text": text}
    handle, temp = tempfile.mkstemp(dir=folder, prefix=HOLD_FILE + ".")
    try:
        with os.fdopen(handle, "w") as out:
            json.dump(held, out, sort_keys=True)
        os.replace(temp, folder / HOLD_FILE)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def evaluate(loaded, role, models, env, state=None):
    """`models` of `role` after each rule that applies to it and whose condition is true, in order, each on the list the previous
    one left. A condition that read a provider with no recorded reading does not match and says so in `notes`. With a `state`, a rule
    with `hold` stays matched for that many seconds after a start began its hold (`commit_holds`); a true condition while a hold
    lasts does not extend it, and one with none (or an expired one) is reported in `commits`. Nothing is written here."""
    matched, notes, commits = [], [], []
    models = list(models)
    held = _holds(state) if state is not None else {}
    for rule in rules(loaded):
        if rule.roles != (ANY_ROLE,) and role not in rule.roles:
            continue
        watched = _Unread(env)
        true = cel.evaluate(cel.parse(rule.when), watched) is True
        holding = False
        if rule.hold > 0 and state is not None:
            text = digest(rule)
            since = _since(held, rule, role, text)
            holding = since is not None and since <= env.now_ < since + timedelta(seconds=rule.hold)
            if true and not holding:
                commits.append((rule.name, text))
        if true or holding:
            models = APPLY[rule.action](rule, models, env)
            matched.append(rule.name)
        else:
            notes.extend(f"{rule.name}: not evaluated: no reading for {provider}" for provider in watched.unread)
    return Edited(models, tuple(matched), tuple(notes), tuple(commits))
