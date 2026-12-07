"""Engine providers and limits: for a role, the first model of its settings whose provider is within its limits.

What each kind of provider is checked by (all of it settings, `[providers.<name>]`):
  subscription  the limit windows, read by `accounts/usage.py` for its `client` (claude: under `config_dir`; codex), judged by
                `accounts/governor.py` against `limits` (`five_hour_max`, `weekly_max`, `weekly_buffer`); a codex
                account past its plan goes on only if `credits` is "allow" (shipped: deny)
  local         its `url` answers (`accounts/endpoint.py`)
  api_key       `spent` is under `budget`; `spent` is entered by hand until a spend reader exists: nothing measures it
`[models] banned` lists models that are never used. When no model is open the result is a `Wait` until the earliest
moment a closed provider reopens.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace

from ..accounts import endpoint, usage
from ..accounts.governor import Limits, _blocking_window, pool_verdict
from .settings import SettingsError

READERS = {"claude": usage.claude_usage, "codex": usage.codex_usage, "local": endpoint.check}


def now():
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Verdict:
    """One model of a role: open or closed, why, and when a closed one reopens (None: unknown or never)."""
    model: str
    open: bool
    reason: str
    reopens: datetime | None = None


@dataclass(frozen=True)
class Pick:
    model: str


@dataclass(frozen=True)
class Wait:
    until: datetime | None       # the earliest reopening of a closed provider; None when none is known
    reasons: tuple               # one line per model: why it is closed


def _need(loaded, provider, key, what):
    path = f"providers.{provider}.{key}"
    value = loaded.value(path)
    if value is None:
        raise SettingsError(f"{loaded.where(f'providers.{provider}.kind')}: {path} is not set ({what})")
    return value


def _limits(loaded, provider):
    keys = ("five_hour_max", "weekly_max", "weekly_buffer")
    return Limits(**{key: _need(loaded, provider, f"limits.{key}", "a subscription needs its limits") for key in keys})


def _over(window, maximum):
    return window.used_pct >= maximum


def _reopening(windows, limits):
    """When a subscription closed by `windows` is open again: the later reset of the windows over their maximum
    (the blocking window when it is closed by its credits); None if a reset time is unknown."""
    five, week = windows
    over = [w for w, maximum in ((five, limits.five_hour_max), (week, limits.weekly_max)) if _over(w, maximum)]
    over = over or [_blocking_window(five, week)]
    if any(w.resets_at is None for w in over):
        return None
    return max(w.resets_at for w in over)


def _subscription(loaded, provider, now_, read):
    client = _need(loaded, provider, "client", "a subscription says whether it is claude or codex")
    limits = _limits(loaded, provider)
    if client == "claude":
        reading = read(provider, client, _need(loaded, provider, "config_dir", "where the Claude account's files are"))
    else:
        reading = read(provider, client).under(_need(loaded, provider, "credits", "whether a codex account may draw paid credits past its plan"))
    is_open, reason = pool_verdict(reading, now_, limits)
    return is_open, reason, None if is_open else _reopening(reading, limits)


def _local(loaded, provider, read):
    pool = SimpleNamespace(check_url=_need(loaded, provider, "url", "where the local model answers"),
                           check_key_file=loaded.value(f"providers.{provider}.key_file"),
                           check_timeout=_need(loaded, provider, "timeout", "seconds the endpoint check may take"))
    reading = read(provider, "local", pool)
    return reading.up, reading.reason, None


def _api_key(loaded, provider):
    budget = _need(loaded, provider, "budget", "an api_key provider needs a spend budget")
    spent = _need(loaded, provider, "spent", "the spend so far, entered by hand")
    if spent >= budget:
        return False, f"spend {spent} reached the budget {budget}", None
    return True, f"spend {spent} of {budget}", None


def _reader(readers):
    """`read(provider, client, *args)`: the reading of a provider through `readers`, once per provider."""
    readers = READERS if readers is None else readers
    cache = {}

    def read(provider, client, *args):
        if provider not in cache:
            cache[provider] = readers[client](*args)
        return cache[provider]
    return read


def _verdict(model, loaded, provider, kind, now_, read):
    try:
        if kind == "subscription":
            is_open, reason, reopens = _subscription(loaded, provider, now_, read)
        elif kind == "local":
            is_open, reason, reopens = _local(loaded, provider, read)
        else:
            is_open, reason, reopens = _api_key(loaded, provider)
    except (usage.UsageError, OSError, ValueError) as error:
        is_open, reason, reopens = False, f"unreadable: {error}", None
    return Verdict(model, is_open, reason, reopens)


def provider_status(loaded, name, now_, readers=None):
    """The `Verdict` of provider `name` alone (its `model` is the name): a missing field closes it as `incomplete: ...`, a reader
    that fails as `unreadable: ...`."""
    kind = loaded.value(f"providers.{name}.kind")
    if kind is None:
        return Verdict(name, False, f"incomplete: providers.{name}.kind is not set")
    try:
        return _verdict(name, loaded, name, kind, now_, _reader(readers))
    except SettingsError as error:
        return Verdict(name, False, f"incomplete: {error}")


def status(role, loaded, now_, readers=None):
    """A `Verdict` for each model of `role`, in the order of its settings. Each provider is read once."""
    if role not in loaded.names("roles"):
        raise SettingsError(f"no role {role!r} in the settings (known: {', '.join(loaded.names('roles'))})")
    read = _reader(readers)
    banned = loaded.value("models.banned")
    found = []
    for model in loaded.value(f"roles.{role}.models", []):
        provider = model.partition(":")[0]
        if model in banned:
            found.append(Verdict(model, False, "banned"))
            continue
        kind = loaded.value(f"providers.{provider}.kind")
        if kind is None:
            raise SettingsError(f"no provider {provider!r} in the settings (known: {', '.join(loaded.names('providers'))})")
        found.append(_verdict(model, loaded, provider, kind, now_, read))
    return found


def choose(role, loaded, now_, readers=None):
    """`Pick(model)` of the first open model of `role`, else `Wait` until the earliest reopening."""
    verdicts = status(role, loaded, now_, readers)
    for verdict in verdicts:
        if verdict.open:
            return Pick(verdict.model)
    known = [v.reopens for v in verdicts if v.reopens is not None]
    return Wait(min(known) if known else None, tuple(f"{v.model}: {v.reason}" for v in verdicts))


def when(moment):
    return f"{moment:%Y-%m-%d %H:%M} UTC"


def report(roles, loaded, out=print, readers=None):
    """Print each model of `roles` with its state and the choice; 0 when every role has a pick, else 1."""
    code, now_ = 0, now()
    for role in roles:
        for verdict in status(role, loaded, now_, readers):
            again = f", reopens {when(verdict.reopens)}" if verdict.reopens else ""
            out(f"  {verdict.model}  {'open' if verdict.open else 'closed'}  {verdict.reason}{again}")
        result = choose(role, loaded, now_, readers)
        if isinstance(result, Pick):
            out(f"{role}: {result.model}")
        else:
            out(f"{role}: wait " + (f"until {when(result.until)}" if result.until else "(no reopening time known)"))
            code = 1
    return code
