"""Work modes: when `singlepane tick` may start new cards. The owner switches them with buttons in the desktop tab
(the singlepane plugin calls `singlepane mode set`) or by asking in a chat.

- `nonstop`: every free slot (up to `max_active` runs at once) is filled at once.
- `window`: between `start` and `end` (local time) one card at a time, at least `every_min` minutes apart.
- `pause`: no new card. Started cards always finish, in every mode.

A mode set "for today" carries `until` (the next local midnight) and then falls back to `default`. The mode lives
in a file on the machine (`mode.json` beside the machine config), not in git; `last_start` beside it is the time
`tick` last started a card. Stdlib only.
"""
import json
import re
from datetime import datetime, time, timedelta
from pathlib import Path

from .language import DEFAULT_OWNER, render, say

KINDS = ("nonstop", "window", "pause")
DEFAULT = {"kind": "nonstop", "max_active": 2}
MAX_ACTIVE = 4
CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class ModeError(Exception):
    pass


def _clock(text):
    hour, minute = text.split(":")
    return time(int(hour), int(minute))


def build(kind, *, max_active, now, start=None, end=None, every_min=None, today=False, default=None):
    """A validated mode; `today` makes it last until the next local midnight, then `default` applies."""
    if kind not in KINDS:
        raise ModeError(f"mode must be one of {', '.join(KINDS)}, not {kind!r}")
    if not 1 <= int(max_active) <= MAX_ACTIVE:
        raise ModeError(f"cards at once must be 1..{MAX_ACTIVE}, not {max_active}")
    mode = {"kind": kind, "max_active": int(max_active)}
    if kind == "window":
        if not (start and end and CLOCK.match(start) and CLOCK.match(end)) or _clock(start) >= _clock(end):
            raise ModeError(f"a window needs start < end as HH:MM, not {start!r}..{end!r}")
        if not every_min or not 15 <= int(every_min) <= 600:
            raise ModeError(f"the interval must be 15..600 minutes, not {every_min!r}")
        mode.update(start=start, end=end, every_min=int(every_min))
    if today:
        midnight = datetime.combine(now.date() + timedelta(days=1), time(0), tzinfo=now.tzinfo)
        mode.update(until=midnight.isoformat(), default=dict(default or DEFAULT))
    return mode


def effective(mode, now):
    """The mode in force: a mode for today past its midnight is replaced by its default."""
    until = mode.get("until")
    if until and now >= datetime.fromisoformat(until):
        return dict(mode.get("default") or DEFAULT)
    return {k: v for k, v in mode.items() if k != "last_start"}


def allowed(mode, now, active, last_start):
    """`(cards that may start now, why not more)` for the mode in force."""
    mode = effective(mode, now)
    free = max(0, mode["max_active"] - active)
    if mode["kind"] == "pause":
        return 0, say("mode_pause")
    if mode["kind"] == "nonstop":
        return free, "" if free else say("mode_busy", active=active, max=mode["max_active"])
    start, end = _clock(mode["start"]), _clock(mode["end"])
    if not start <= now.time() < end:
        return 0, say("mode_outside", start=mode["start"], end=mode["end"])
    if last_start is not None:
        next_at = last_start + timedelta(minutes=mode["every_min"])
        if now < next_at:
            return 0, say("mode_next", at=f"{next_at.astimezone(now.tzinfo):%H:%M}")
    return min(1, free), "" if free else say("mode_busy", active=active, max=mode["max_active"])


def describe(mode, now, active, last_start, language=DEFAULT_OWNER):
    """One line in the owner's language: the mode, until when, what runs, when the next card may start."""
    in_force = effective(mode, now)
    kind = in_force["kind"]
    text = {"nonstop": say("mode_nonstop"), "pause": say("mode_pause")}.get(kind) or say(
        "mode_window", start=in_force["start"], end=in_force["end"], every=in_force["every_min"])
    line = render(text, language)
    if mode.get("until") and now < datetime.fromisoformat(mode["until"]):
        line += render(say("mode_until"), language)
    line += render(say("mode_running", active=active, max=in_force["max_active"]), language)
    count, why = allowed(mode, now, active, last_start)
    if why and not count and why.key not in ("mode_busy", "mode_pause"):
        line += render(say("mode_why", why=why), language)
    return line


def load(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return dict(DEFAULT)


def save(path, mode):
    """Writes a new mode; the time of the last start is kept."""
    previous = load(path).get("last_start")
    out = dict(mode, **({"last_start": previous} if previous else {}))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2))
    tmp.replace(path)


def started(path, when):
    """Records that `tick` started a card now."""
    mode = load(path)
    mode["last_start"] = when.isoformat()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(mode, ensure_ascii=False, indent=2))
    tmp.replace(path)


def last_start(mode):
    return datetime.fromisoformat(mode["last_start"]) if mode.get("last_start") else None
