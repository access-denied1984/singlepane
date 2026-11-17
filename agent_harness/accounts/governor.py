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


FIVE_HOURS = timedelta(hours=5)


def pressure(five_hour, week, now, limits):
    """How busy an open pool is, 0..1; the picker spreads turns by it so no account hits its wall first.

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


ROTATION_MAX_PRESSURE = 0.75      # a pool busier than this is not taken just because it is the client's turn


def choose(candidates, usage, now, limits, avoid_client=None, clients=None, avoid_pool=None, prefer_client=None):
    """The open (pool, model) of the tier's candidates under the least pressure; ties keep the tier order.

    One of another client than `avoid_client`, or of another pool than `avoid_pool`, first if any is
    open. `usage` maps a pool to its
    (five_hour, week); a pool missing from it is unknown and never chosen.
    """
    open_ones = [c for c in candidates if c[0] in usage and verdict(*usage[c[0]], now, limits)[0]]
    if prefer_client and clients:      # the client's turn (a rotation), only while its pool has room to spare
        turn = [c for c in open_ones if clients.get(c[0]) == prefer_client
                and pressure(*usage[c[0]], now, limits) <= ROTATION_MAX_PRESSURE]
        open_ones = turn or open_ones
    if avoid_client and clients:
        others = [c for c in open_ones if clients.get(c[0]) != avoid_client]
        open_ones = others or open_ones
    if avoid_pool:
        open_ones = [c for c in open_ones if c[0] != avoid_pool] or open_ones
    if not open_ones:
        return None
    return min(open_ones, key=lambda c: (round(pressure(*usage[c[0]], now, limits), 6), candidates.index(c)))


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
