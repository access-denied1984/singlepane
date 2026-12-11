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
import fcntl
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from ..accounts import endpoint, usage
from ..accounts.governor import Limits, _blocking_window, pool_verdict
from .journal import state_root
from .settings import SettingsError

READERS = {"claude": usage.claude_usage, "codex": usage.codex_usage, "local": endpoint.check}


def now():
    return datetime.now(timezone.utc)


READINGS = "providers.jsonl"
CHECKS = "local_checks.json"          # not a line of READINGS: those are subscription windows


def _iso(moment):
    return moment.isoformat() if moment is not None else None


def _lines(path):
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    found = []
    for line in text.splitlines():
        try:
            found.append(json.loads(line))
        except ValueError:
            continue
    return found


def record_reading(state, provider, reading, at, interval=300, keep=120):
    """Append the windows of a subscription's `reading` to `<state>/providers.jsonl`, at most once per `interval` seconds per provider;
    lines older than `keep` days are cut."""
    path = Path(state) / READINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    # Several readers record at once (one per provider of a choice): the read, the append and the replace are one step
    # under the file's lock, so no line is lost and no writer renames another's temporary file.
    with open(path.with_name(READINGS + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lines = _lines(path)
        last = max((datetime.fromisoformat(r["at"]) for r in lines if r.get("provider") == provider), default=None)
        if last is not None and timedelta(0) <= at - last < timedelta(seconds=interval):
            return
        five, week = reading
        line = {"at": at.isoformat(), "provider": provider, "five_hour": five.used_pct, "week": week.used_pct,
                "five_hour_resets": _iso(five.resets_at), "week_resets": _iso(week.resets_at)}
        if getattr(reading, "credits", None) is not None:
            line["credits"] = asdict(reading.credits)
        lines.append(line)
        cut = at - timedelta(days=keep)
        text = "".join(json.dumps(r) + "\n" for r in lines if datetime.fromisoformat(r["at"]) >= cut)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=READINGS + ".", suffix=".tmp", delete=False) as temporary:
            temporary.write(text)
        os.replace(temporary.name, path)


def _recorded(state):
    """Every line of `<state>/providers.jsonl` as written; `state` None: the default state folder."""
    return _lines((Path(state) if state is not None else state_root()) / READINGS)


def readings(state):
    """Every line of `<state>/providers.jsonl`, oldest first."""
    return sorted(_recorded(state), key=lambda line: line.get("at", ""))


def latest_readings(state):
    """`{provider: its latest line of providers.jsonl}`."""
    found = {}
    for line in _recorded(state):
        found[line.get("provider")] = line
    return found


def _checks(state):
    """`{provider: its latest check}` of `<state>/local_checks.json`; empty when there is no readable one."""
    try:
        found = json.loads(((Path(state) if state is not None else state_root()) / CHECKS).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def record_check(state, provider, url, reading, at):
    """Keep the check of a local provider's `url` as its latest in `<state>/local_checks.json`."""
    found = _checks(state) | {provider: {"at": at.isoformat(), "url": url, "up": reading.up, "reason": reading.reason}}
    path = Path(state) / CHECKS
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=CHECKS, delete=False) as temporary:
        json.dump(found, temporary)
    os.replace(temporary.name, path)


def _moment(text):
    return datetime.fromisoformat(text) if text is not None else None


def cached_reading(state, provider, client, now_, reuse):
    """The reading of `provider` from its latest line of `<state>/providers.jsonl` when it is younger than `reuse` seconds and none of
    its windows has reset since; None otherwise (absent, older, unparsable, `reuse` 0: the reader runs)."""
    line = latest_readings(state).get(provider)
    if not reuse or not line:
        return None
    try:
        age = now_ - datetime.fromisoformat(line["at"])
        found = _windows(line, client)
        if found is None or not timedelta(0) <= age < timedelta(seconds=reuse):
            return None
        if any(w.resets_at is not None and w.resets_at <= now_ for w in found):
            return None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return found


def _windows(line, client):
    """The `Windows` a line of `providers.jsonl` holds; None for a codex line without its credits."""
    five = usage.Window(int(line["five_hour"]), _moment(line.get("five_hour_resets")))
    week = usage.Window(int(line["week"]), _moment(line.get("week_resets")))
    if client != "codex":
        return usage.Windows(five, week)
    if "credits" not in line:
        return None
    return usage.Windows(five, week, credits=usage.Credits(**line["credits"]))


def stored_readings(state, now_):
    """`stored(provider, client, *args)`: the latest recorded reading of a subscription, or check of a local provider's current url,
    however old, or None; no reader runs. A window that has reset since counts as empty, and with it the codex credits state of
    before (a reached spend control stays)."""
    lines, checks = latest_readings(state), _checks(state)

    def stored(provider, client, *args):
        try:
            if client == "local":
                check = checks[provider]
                return endpoint.Reading(check["up"], check["reason"]) if check["url"] == args[0].check_url else None
            found = _windows(lines[provider], client)
            if found is None:
                return None
            windows = [usage.Window(0, None) if w.resets_at is not None and w.resets_at <= now_ else w for w in found]
            credits = found.credits
            if windows != list(found) and credits is not None and not credits.spend_control_reached:
                credits = None
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        return usage.Windows(*windows, credits=credits)
    return stored


class NotRead(Exception):
    """No stored reading answers for a provider, and none may be taken."""


def _only(stored):
    """`read(provider, client, *args)` that answers from `stored` alone: `NotRead` when it holds nothing."""
    def read(provider, client, *args):
        found = stored(provider, client, *args)
        if found is None:
            raise NotRead
        return found
    return read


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
    rules: tuple = ()            # the model rules that edited the role's list
    commits: tuple = ()          # held rules newly true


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


def _subscription(loaded, provider, now_, read, record=None, reuse=None):
    client = _need(loaded, provider, "client", "a subscription says whether it is claude or codex")
    limits = _limits(loaded, provider)
    credits = _need(loaded, provider, "credits", "whether a codex account may draw paid credits past its plan") if client != "claude" else None
    config_dir = _need(loaded, provider, "config_dir", "where the Claude account's files are") if client == "claude" else None
    reading = reuse(provider, client) if reuse else None
    if reading is None:
        reading = read(provider, client, config_dir) if client == "claude" else read(provider, client)
        if record:
            record(provider, reading if client == "claude" else reading.under(credits))
    if client != "claude":
        reading = reading.under(credits)
    is_open, reason = pool_verdict(reading, now_, limits)
    return is_open, reason, None if is_open else _reopening(reading, limits)


def _local(loaded, provider, read, record=None):
    pool = SimpleNamespace(check_url=_need(loaded, provider, "url", "where the local model answers"),
                           check_key_file=loaded.value(f"providers.{provider}.key_file"),
                           check_timeout=_need(loaded, provider, "timeout", "seconds the endpoint check may take"))
    reading = read(provider, "local", pool)
    if record:
        record(provider, reading, pool.check_url)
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


def _recorder(loaded, now_, state):
    """`record(provider, reading, url=None)` into `state`: a subscription's windows as the settings say (`report.reading_interval`,
    `report.readings_keep`), with a `url` the check of a local provider; None without a state."""
    if state is None:
        return None
    interval, keep = loaded.value("report.reading_interval"), loaded.value("report.readings_keep")

    def record(provider, reading, url=None):
        if url is None:
            record_reading(state, provider, reading, now_, interval, keep)
        else:
            record_check(state, provider, url, reading, now_)
    return record


def _reuse(loaded, now_, state):
    """`reuse(provider, client)`: the reading `report.reading_reuse` seconds young in `state` (`cached_reading`); None without a state."""
    if state is None:
        return None
    seconds = loaded.value("report.reading_reuse")
    return lambda provider, client: cached_reading(state, provider, client, now_, seconds)


def _verdict(model, loaded, provider, kind, now_, read, record=None, reuse=None):
    try:
        if kind == "subscription":
            is_open, reason, reopens = _subscription(loaded, provider, now_, read, record, reuse)
        elif kind == "local":
            is_open, reason, reopens = _local(loaded, provider, read, record)
        else:
            is_open, reason, reopens = _api_key(loaded, provider)
    except NotRead:
        is_open, reason, reopens = False, "not read yet", None
    except (usage.UsageError, OSError, ValueError) as error:
        is_open, reason, reopens = False, f"unreadable: {error}", None
    return Verdict(model, is_open, reason, reopens)


def provider_status(loaded, name, now_, readers=None, stored=None):
    """The `Verdict` of provider `name` alone (its `model` is the name): a missing field closes it as `incomplete: ...`, a reader
    that fails as `unreadable: ...`. With `stored` (`stored_readings`) no reader runs: what it does not hold is `not read yet`."""
    kind = loaded.value(f"providers.{name}.kind")
    if kind is None:
        return Verdict(name, False, f"incomplete: providers.{name}.kind is not set")
    try:
        read = _only(stored) if stored else _reader(readers)
        return _verdict(name, loaded, name, kind, now_, read, reuse=stored)
    except SettingsError as error:
        return Verdict(name, False, f"incomplete: {error}")


def plan(role, loaded, now_, state=None, stored=None):
    """The `model_rules.Edited` list of `role`: its settings' models after the rules that match. No reader runs: a rule reads `stored`
    or, with a `state`, `stored_readings(state, now_)`, else nothing is recorded."""
    from . import choice_facts, model_rules
    if stored is None and state is not None:
        stored = stored_readings(state, now_)
    env = choice_facts.ChoiceEnv(choice_facts.Recorded(loaded, now_, stored), role, now_, state)
    return model_rules.evaluate(loaded, role, loaded.value(f"roles.{role}.models", []), env, state)


def status(role, loaded, now_, readers=None, state=None, stored=None, edited=None, lacks=None):
    """A `Verdict` for each model of `role` (after its model rules), in order. Each provider is read once; with a `state`, each
    subscription's reading is recorded there (`record_reading`), and a recorded one younger than `report.reading_reuse` seconds
    is taken instead of running its reader (`cached_reading`). With `stored` (`stored_readings`) no reader runs. `edited` is a
    result of `plan`; None: it is computed here. A model with `lacks(model)` not None is closed with that reason, its provider unread."""
    if role not in loaded.names("roles"):
        raise SettingsError(f"no role {role!r} in the settings (known: {', '.join(loaded.names('roles'))})")
    if edited is None:
        edited = plan(role, loaded, now_, state, stored)
    read, record, reuse = _reader(readers), _recorder(loaded, now_, state), _reuse(loaded, now_, state)
    if stored:
        read, record, reuse = _only(stored), None, stored
    banned = loaded.value("models.banned")
    found = []
    for model in edited.models:
        provider = model.partition(":")[0]
        if model in banned:
            found.append(Verdict(model, False, "banned"))
            continue
        if lacks is not None and (reason := lacks(model)) is not None:
            found.append(Verdict(model, False, reason))
            continue
        kind = loaded.value(f"providers.{provider}.kind")
        if kind is None:
            raise SettingsError(f"no provider {provider!r} in the settings (known: {', '.join(loaded.names('providers'))})")
        found.append(_verdict(model, loaded, provider, kind, now_, read, record, reuse))
    return found


def choose(role, loaded, now_, readers=None, state=None, stored=None, edited=None, lacks=None):
    """`Pick(model)` of the first open model of `role` (after its model rules), else `Wait` until the earliest reopening."""
    if role not in loaded.names("roles"):
        raise SettingsError(f"no role {role!r} in the settings (known: {', '.join(loaded.names('roles'))})")
    if edited is None:
        edited = plan(role, loaded, now_, state, stored)
    verdicts = status(role, loaded, now_, readers, state, stored, edited, lacks)
    for verdict in verdicts:
        if verdict.open:
            return Pick(verdict.model, edited.matched, edited.commits)
    known = [v.reopens for v in verdicts if v.reopens is not None]
    reasons = tuple(f"{v.model}: {v.reason}" for v in verdicts)
    if not verdicts and edited.matched:
        reasons = (f"no model left after the model rules {', '.join(edited.matched)}",)
    return Wait(min(known) if known else None, reasons)


def when(moment):
    return f"{moment:%Y-%m-%d %H:%M} UTC"


def report(roles, loaded, out=print, readers=None, state=None):
    """Print each model of `roles` with its state and the choice; 0 when every role has a pick, else 1. The model rules of a role are
    evaluated once, over the readings recorded in `state` (none without one); they, and a line per note, are printed before the models."""
    code, now_ = 0, now()
    stored = stored_readings(state, now_) if state else None
    for role in roles:
        edited = plan(role, loaded, now_, state, stored)
        if edited.matched:
            out(f"rules: {', '.join(edited.matched)}")
        for note in edited.notes:
            out(f"  {note}")
        for verdict in status(role, loaded, now_, readers, edited=edited):
            again = f", reopens {when(verdict.reopens)}" if verdict.reopens else ""
            out(f"  {verdict.model}  {'open' if verdict.open else 'closed'}  {verdict.reason}{again}")
        result = choose(role, loaded, now_, readers, edited=edited)
        if isinstance(result, Pick):
            out(f"{role}: {result.model}")
        else:
            out(f"{role}: wait " + (f"until {when(result.until)}" if result.until else "(no reopening time known)"))
            code = 1
    return code
