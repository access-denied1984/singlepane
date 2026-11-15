"""The budget governor: no window of any pool may be exceeded, the week is spent evenly."""
from dataclasses import dataclass
from datetime import timedelta

WEEK = timedelta(days=7)


@dataclass(frozen=True)
class Limits:
    five_hour_max: int = 85   # a turn that starts here can still finish before 100%
    weekly_max: int = 95
    weekly_buffer: int = 10   # percentage points ahead of an even pace


def verdict(five_hour, week, now, limits):
    """(open, reason) for one pool's windows."""
    if five_hour.used_pct >= limits.five_hour_max:
        return False, f"5h window at {five_hour.used_pct}% (max {limits.five_hour_max}%)"
    if week.used_pct >= limits.weekly_max:
        return False, f"week at {week.used_pct}% (max {limits.weekly_max}%)"
    if week.resets_at is not None:
        elapsed = min(max((now - (week.resets_at - WEEK)) / WEEK, 0.0), 1.0)
        allowed = elapsed * 100 + limits.weekly_buffer
        if week.used_pct > allowed:
            return False, f"week at {week.used_pct}%, ahead of pace ({allowed:.0f}% allowed now)"
    return True, "ok"


def choose(candidates, usage, now, limits, avoid_client=None, clients=None):
    """The first open (pool, model) of the tier's candidates; one of another client than `avoid_client` first.

    `usage` maps a pool to its (five_hour, week); a pool missing from it is unknown and never chosen.
    """
    def open_pool(pool):
        if pool not in usage:
            return False
        five_hour, week = usage[pool]
        return verdict(five_hour, week, now, limits)[0]

    ordered = candidates
    if avoid_client and clients:
        ordered = ([c for c in candidates if clients.get(c[0]) != avoid_client] +
                   [c for c in candidates if clients.get(c[0]) == avoid_client])
    return next((c for c in ordered if open_pool(c[0])), None)


def opens_at(five_hour, week, now, limits):
    """When a closed pool opens again: the later of its closing windows' reopening; None when open or unknown."""
    times = []
    if five_hour.used_pct >= limits.five_hour_max:
        times.append(five_hour.resets_at)
    if week.used_pct >= limits.weekly_max:
        times.append(week.resets_at)
    elif week.resets_at is not None:
        start = week.resets_at - WEEK
        elapsed = min(max((now - start) / WEEK, 0.0), 1.0)
        if week.used_pct > elapsed * 100 + limits.weekly_buffer:
            times.append(start + WEEK * ((week.used_pct - limits.weekly_buffer) / 100))
    if not times or None in times:
        return None
    return max(times)
