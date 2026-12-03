"""The budget governor: no window of any pool may be exceeded; the week is spent roughly evenly because the least
busy pool takes the card (`pressure`), not because a pool ahead of pace is shut."""
from dataclasses import dataclass
from datetime import timedelta

WEEK = timedelta(days=7)


@dataclass(frozen=True)
class Limits:
    five_hour_max: int = 85   # a turn that starts here can still finish before 100%
    weekly_max: int = 95
    weekly_buffer: int = 10   # percentage points ahead of an even pace
    queue_reservation_expiry: int = 600   # seconds before a reservation with no run is released
    queue_max_retries: int = 0            # times a failed queue entry is retried before it waits for the owner


def verdict(five_hour, week, now, limits):
    """(open, reason) for one pool's windows: closed only at a hard maximum, never for being ahead of an even pace."""
    if five_hour.used_pct >= limits.five_hour_max:
        return False, f"5h window at {five_hour.used_pct}% (max {limits.five_hour_max}%)"
    if week.used_pct >= limits.weekly_max:
        return False, f"week at {week.used_pct}% (max {limits.weekly_max}%)"
    return True, "ok"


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
