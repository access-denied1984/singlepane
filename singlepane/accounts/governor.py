"""The budget governor: no window of any pool may be exceeded; the week is spent roughly evenly because the least
busy pool takes the card (`pressure`), not because a pool ahead of pace is shut."""
from dataclasses import dataclass
from datetime import timedelta

WEEK = timedelta(days=7)


CREDITS = ("deny", "allow")   # may a pool go on drawing paid credits past its plan's windows
CREDITS_DEFAULT = "deny"


def check_credits(where, value):
    """The value of a `credits` setting, or a ValueError naming where it is and the allowed ones."""
    if value not in CREDITS:
        raise ValueError(f"{where}: credits must be one of {', '.join(map(repr, CREDITS))}, not {value!r}")
    return value


@dataclass(frozen=True)
class Limits:
    five_hour_max: int = 85   # a turn that starts here can still finish before 100%
    weekly_max: int = 95
    weekly_buffer: int = 10   # percentage points ahead of an even pace
    queue_reservation_expiry: int = 600   # seconds before a reservation with no run is released
    queue_max_retries: int = 0            # times a failed queue entry is retried before it waits for the owner
    credits: str = CREDITS_DEFAULT        # the machine's default of a pool's `credits`: "deny" | "allow"


def verdict(five_hour, week, now, limits):
    """(open, reason) for one pool's windows: closed only at a hard maximum, never for being ahead of an even pace."""
    if five_hour.used_pct >= limits.five_hour_max:
        return False, f"5h window at {five_hour.used_pct}% (max {limits.five_hour_max}%)"
    if week.used_pct >= limits.weekly_max:
        return False, f"week at {week.used_pct}% (max {limits.weekly_max}%)"
    return True, "ok"


def _reset_text(window, now):
    if window.resets_at is None:
        return "reset time unknown"
    at = window.resets_at
    return f"resets {at:%H:%M} UTC" if at - now < timedelta(days=1) else f"resets {at:%a %H:%M} UTC"


def _blocking_window(five_hour, week):
    """The window the pool waits for: the exhausted one; of two exhausted, the later reset (unknown counts as latest)."""
    full = [w for w in (five_hour, week) if w.used_pct >= 100] or [five_hour, week]
    unknown = [w for w in full if w.resets_at is None]
    return unknown[0] if unknown else max(full, key=lambda w: w.resets_at)


def pool_verdict(reading, now, limits):
    """(open, reason) of a pool's windows read from its provider. A Codex account past its plan draws paid credits:
    the pool's `credits` setting ("deny" | "allow") decides whether it stays open; a reached spend control closes it
    under both. The reason is plain words, the same in `status`, the widget and the pool choice."""
    five_hour, week = reading
    credits = getattr(reading, "credits", None)
    if credits is not None and credits.spend_control_reached:
        return False, "spend control reached, no paid credits may be drawn"
    if credits is not None and credits.out_of_plan:
        if getattr(reading, "policy", "deny") == "allow":
            return (True, "on credits") if credits.has_credits else (False, "plan limit used; no credits left")
        used = _blocking_window(five_hour, week)
        return False, f"plan limit used, {_reset_text(used, now)}; credits not allowed"
    return verdict(five_hour, week, now, limits)


FIVE_HOURS = timedelta(hours=5)


def pressure(five_hour, week, now, limits):
    """How busy an open pool is, 0..1; cards are spread by it so no account hits its wall first.

    The larger of: the 5h window's use, discounted by the share of the window still to run (a window about
    to reset counts as nearly empty, its remainder burns anyway), against its max; and the week's use against
    what an even pace allows now.
    """
    left = 1.0
    if five_hour.resets_at is not None:
        left = min(max((five_hour.resets_at - now) / FIVE_HOURS, 0.0), 1.0)
    window = five_hour.used_pct * left / limits.five_hour_max
    allowed = limits.weekly_max
    if week.resets_at is not None:
        elapsed = min(max((now - (week.resets_at - WEEK)) / WEEK, 0.0), 1.0)
        allowed = min(elapsed * 100 + limits.weekly_buffer, limits.weekly_max)
    return max(window, week.used_pct / allowed if allowed > 0 else 1.0)
