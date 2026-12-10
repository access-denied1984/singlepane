"""Who writes and who reviews a card: any open pool may do either, the card goes to the least busy one.

A pool is one subscription account with one Hermes profile (`profile` in `harness.toml`). A `by_name_only` pool
is chosen only by its explicit profile name. The writer is the open
pool under the least pressure; the reviewer is the least busy open pool of another client family, so the two
never share a model family, or else of another pool of the same family (the role's `pool_rule` `other_account`; the rule
`least_busy` takes the least busy open pool whatever the other role's). When no other pool is open, the setting
`review.other_account` decides: "prefer" (the default) gives the reviewer the writer's own pool, "require" refuses.
The limit gate holds for every pool, the writer's included.
"""
from collections import Counter

from . import endpoint
from .governor import pool_verdict, pressure
from ..settings.roles import POOL_RULES


OTHER_ACCOUNT = ("prefer", "require")
OTHER_ACCOUNT_DEFAULT = "prefer"


class AssignError(Exception):
    pass


def check_other_account(value):
    """The value of `review.other_account`, or a ValueError naming the allowed ones."""
    if value not in OTHER_ACCOUNT:
        raise ValueError(f"review.other_account must be one of {', '.join(map(repr, OTHER_ACCOUNT))}, not {value!r}")
    return value


def _verdict(reading, now, limits):
    """(open, reason) of a pool from what it reported: its windows, or whether its endpoint answered."""
    if isinstance(reading, endpoint.Reading):
        return reading.up, reading.reason
    return pool_verdict(reading, now, limits)


def _pressure(reading, now, limits):
    """A pool without windows has none to spend: it is as free as an idle one."""
    return 0.0 if isinstance(reading, endpoint.Reading) else pressure(*reading, now, limits)


def _free_of(pools, order, busy):
    """The pools below their `concurrency`; `busy` lists the profile of every task running now."""
    held = Counter(busy)
    return [name for name in order if pools[name].concurrency is None or held[pools[name].profile] < pools[name].concurrency]


def _may(pool, role):
    return pool.roles is None or role in pool.roles


def pick_pair(pools, usage, now, limits, worker=None, reviewer=None, other_account=OTHER_ACCOUNT_DEFAULT, busy=(),
              reviewer_rule="other_account"):
    """(worker profile, reviewer profile). `usage` maps a pool to its (five_hour, week), or to an `endpoint.Reading`;
    a pool missing from it is unreadable and not chosen. A named profile is kept; the other is chosen around it.
    `busy` lists the profile of every running task: a pool at its `concurrency` is not chosen; a pool's `roles`
    keep it from the roles it is not listed for. `reviewer_rule` is the `pool_rule` of the reviewer role
    (settings/roles.py), which relates the pair: `other_account` puts the two on different pools, `least_busy` lets
    each be the least busy open pool whatever the other is. The worker role is the first of its chain and has no
    predecessor to differ from: its own rule has nothing to decide."""
    check_other_account(other_account)
    if reviewer_rule not in POOL_RULES:
        raise AssignError(f"pool_rule of the reviewer is one of {', '.join(POOL_RULES)}, not {reviewer_rule!r}")
    order = [name for name, pool in pools.items() if pool.profile and not pool.by_name_only]
    by_profile = {pool.profile: name for name, pool in pools.items() if pool.profile}
    for role, named in (("worker", worker), ("reviewer", reviewer)):
        if named in by_profile and not _may(pools[by_profile[named]], role):
            raise AssignError(f"{named} may not work as the {role} (roles: {', '.join(pools[by_profile[named]].roles)})")
    if worker and reviewer:
        return worker, reviewer
    for named in (worker, reviewer):
        if named is not None and named not in by_profile:
            raise AssignError(f"no pool runs the profile {named!r}; profiles: {', '.join(by_profile) or 'none'}")

    reasons = {name: _verdict(usage[name], now, limits) for name in order if name in usage}
    free = _free_of(pools, order, busy)
    reasons.update({name: (False, f"at its concurrency of {pools[name].concurrency}")
                    for name in order if name in reasons and reasons[name][0] and name not in free})
    open_pools = [name for name in order if reasons.get(name, (False,))[0]]

    def least(names):
        return min(names, key=lambda name: (round(_pressure(usage[name], now, limits), 6), order.index(name)))

    def closed():
        return "; ".join(f"{name}: {reason}" for name, (_, reason) in reasons.items() if name not in open_pools) \
            or "no pool could be read"

    def partner(role, fixed):
        """The least busy open pool for `role` next to the pool `fixed` (or none): another family first."""
        if reviewer_rule == "least_busy":
            anyone = [name for name in open_pools if _may(pools[name], role)]
            if not anyone:
                raise AssignError(f"no open pool for the {role} ({closed()})")
            return least(anyone)
        others = [name for name in open_pools if name != fixed and _may(pools[name], role)]
        if fixed:
            others = [name for name in others if pools[name].client != pools[fixed].client] or others
        if not others and other_account == "prefer" and fixed in open_pools and _may(pools[fixed], role):
            others = [fixed]        # no other pool is open: the same account does both, its gate already passed
        if not others:
            raise AssignError(f"no open pool for the {role}" + (f" besides {fixed}" if fixed else "")
                              + f" ({closed()})")
        return least(others)

    if worker:
        return worker, pools[partner("reviewer", by_profile[worker])].profile
    if reviewer:
        return pools[partner("worker", by_profile[reviewer])].profile, reviewer
    writers = [name for name in open_pools if _may(pools[name], "worker")]
    writer = least(writers) if writers else partner("worker", None)
    return pools[writer].profile, pools[partner("reviewer", writer)].profile


def pick_qa(pools, usage, now, limits, taken=(), busy=(), role="qa"):
    """The profile of the QA of the step `qa`: the QA is a role, an account only runs it. The least busy open pool
    among those whose profile wrote or reviewed nothing of the work (`taken`); when every open pool did, the least busy
    of them: the task is a session of its own, neither the author's nor the reviewer's. `role` names another role of the
    project's roles that is run the same way: a pool's `roles` keep it from the roles it is not listed for."""
    order = [name for name, pool in pools.items() if pool.profile and not pool.by_name_only]
    reasons = {name: _verdict(usage[name], now, limits) for name in order if name in usage}
    free = _free_of(pools, order, busy)
    reasons.update({name: (False, f"at its concurrency of {pools[name].concurrency}")
                    for name in order if name in reasons and reasons[name][0] and name not in free})
    open_pools = [name for name in order if reasons.get(name, (False,))[0] and _may(pools[name], role)]
    if not open_pools:
        closed = "; ".join(f"{name}: {reason}" for name, (_, reason) in reasons.items()) or "no pool could be read"
        raise AssignError(f"no open pool for the {'QA' if role == 'qa' else role} ({closed})")
    free = [name for name in open_pools if pools[name].profile not in set(taken)] or open_pools
    best = min(free, key=lambda name: (round(_pressure(usage[name], now, limits), 6), order.index(name)))
    return pools[best].profile


def pick_one(pools, usage, now, limits, role="worker", named=None, busy=()):
    """The profile of a run that needs one account and no partner (a review of a colleague's PR). The least busy open
    pool whose `roles` allow `role`; or, when `named`, that pool's profile, kept only if it too may take the role, its
    limit gate is open and it is below its `concurrency` (an explicit choice skips the choosing, not the gates)."""
    order = [name for name, pool in pools.items() if pool.profile and not pool.by_name_only]
    by_profile = {pool.profile: name for name, pool in pools.items() if pool.profile}
    if named is not None:
        if named not in by_profile:
            raise AssignError(f"no pool runs the profile {named!r}; profiles: {', '.join(by_profile) or 'none'}")
        name = by_profile[named]
        if not _may(pools[name], role):
            raise AssignError(f"{named} may not work as the {role} (roles: {', '.join(pools[name].roles)})")
        if name not in usage:
            raise AssignError(f"{named}: its limits were not read")
        is_open, reason = _verdict(usage[name], now, limits)
        if not is_open:
            raise AssignError(f"{named} is closed: {reason}")
        if name not in _free_of(pools, [name], busy):
            raise AssignError(f"{named} is at its concurrency of {pools[name].concurrency}")
        return named
    reasons = {name: _verdict(usage[name], now, limits) for name in order if name in usage}
    free = _free_of(pools, order, busy)
    open_pools = [name for name in order if reasons.get(name, (False,))[0] and name in free and _may(pools[name], role)]
    if not open_pools:
        closed = "; ".join(f"{name}: {reason}" for name, (_, reason) in reasons.items()) or "no pool could be read"
        raise AssignError(f"no open pool for the {role} ({closed})")
    best = min(open_pools, key=lambda name: (round(_pressure(usage[name], now, limits), 6), order.index(name)))
    return pools[best].profile
