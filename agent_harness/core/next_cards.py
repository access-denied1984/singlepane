"""Which cards `harness tick` starts by themselves: the owner's queue (controls.py), epics and single cards.

The order is the queue's; inside an epic every card comes after the cards that block it (ties by number), from the
tracker. A cycle in an epic's relations leaves its cards out and is reported. A card is ready
when it is to-do, assigned to the owner of the API key, has no run and no open pull request, and every card that
blocks it is closed or has an open pull request: a blocker's open PR is enough, the card is stacked on it
(`--on-pr`). Nothing waits for a review. At most `limit` runs are active at a time.
"""
import re

CARD_IN_PR = re.compile(r"(?:sc|acme)-(\d+)", re.IGNORECASE)


class StartFailed(Exception):
    """A ready card could not be started (for example its blockers' branches do not merge)."""


def order(cards):
    """`([numbers in dependency order], [numbers caught in a cycle])` for `[{number, deps}]`; deps outside the list
    are the tracker's to check later (`ready`), not an order constraint here."""
    numbers = {c["number"] for c in cards}
    deps = {c["number"]: {d for d in c["deps"] if d in numbers} for c in cards}
    done, out = set(), []
    while True:
        free = sorted(n for n in numbers - done if deps[n] <= done)
        if not free:
            break
        out.append(free[0])
        done.add(free[0])
    return out, sorted(numbers - done)


def plan(tracker, queue):
    """`([card numbers to try, in order], {epic: [cards in a cycle]})` for one project's queue entries (controls.py):
    an epic gives its cards in dependency order, a card itself; a card listed twice is tried at its first place."""
    out, cycles = [], {}
    for entry in queue:
        if entry["kind"] == "card":
            numbers, cycle = [entry["number"]], []
        else:
            numbers, cycle = order(tracker.epic_cards(entry["name"]))
            if cycle:
                cycles[entry["name"]] = cycle
        out += [n for n in numbers if n not in out]
    return out, cycles


def report_cycles(cycles, told, notify):
    """Tells the owner once about each epic whose relations form a cycle (its cards cannot start); `told` is the
    caller's memory between ticks, `{epic: [cards]}`, and drops a cycle that is gone."""
    for name in list(told):
        if name not in cycles:
            del told[name]
    for name, cards in cycles.items():
        if told.get(name) == cards:
            continue
        told[name] = cards
        listed = ", ".join(f"ACME-{n}" for n in cards)
        notify(f"⚠️ Эпик «{name}»: связи «блокирует» образуют цикл, эти карточки не стартуют: {listed}.\n"
               "Что сделать: скажи architect, какую связь убрать.")


def pr_cards(prs):
    """card number -> number of its open PR, from the card named in a PR's branch or title."""
    out = {}
    for pr in prs:
        for text in (pr.get("headRefName") or "", pr.get("title") or ""):
            found = CARD_IN_PR.search(text)
            if found:
                out.setdefault(int(found.group(1)), pr["number"])
                break
    return out


def top_of_chain(numbers, prs):
    """The PR whose branch holds all of `numbers`: they are one stack on GitHub (each one's base is the next one's
    branch), and this is its top. None when they sit side by side: a PR on any of them would show another one's
    code in its diff, so the card waits until enough of them are merged."""
    by_number = {pr["number"]: pr for pr in prs}
    by_head = {pr.get("headRefName"): pr for pr in prs}
    for top in numbers:
        below, pr = set(), by_number.get(top)
        while pr is not None and pr["number"] not in below:
            below.add(pr["number"])
            pr = by_head.get(pr.get("baseRefName"))
        if set(numbers) <= below:
            return top
    return None


def ready(tracker, allowed, started, prs, settled=frozenset()):
    """[(card number, [the open PR it stacks on])], in the order of `allowed`. A blocker is settled when it is
    closed or sits in a column of `settled` (merged, waiting for the test). Open blockers must have PRs that form
    one stack (top_of_chain); the card branches from its top, so its own PR shows only its own work."""
    with_pr = pr_cards(prs)
    out = []
    for number in allowed:
        if number in started or number in with_pr:
            continue
        if tracker.status(number) != "to-do" or not tracker.is_mine(number):
            continue
        stack, blocked = [], False
        for blocker in tracker.blockers(number):
            if blocker["closed"] or blocker.get("status") in settled:
                continue
            if blocker["number"] in with_pr:
                stack.append(with_pr[blocker["number"]])
            else:
                blocked = True
                break
        if blocked:
            continue
        if len(set(stack)) > 1:
            top = top_of_chain(sorted(set(stack)), prs)
            if top is None:
                continue
            stack = [top]
        out.append((number, sorted(set(stack))))
    return out


def run(tracker, allowed, started, prs, active, limit, start, notify, skipped, settled=frozenset()):
    """Starts the ready cards while there is capacity. `start(number, on_prs)` makes the run; a `StartFailed` is told
    to the owner once and the card goes into `skipped` (the caller keeps that set between calls)."""
    free = limit - active
    for number, stack in ready(tracker, [n for n in allowed if n not in skipped], started, prs, settled):
        if free <= 0:
            break
        title = tracker.issue(number)["title"]
        try:
            start(number, stack)
        except StartFailed as error:
            skipped.add(number)
            notify(f"⚠️ ACME-{number} «{title}» не запустилась сама: {error}\n"
                   f"Что сделать: скажи Hermes, как её запустить (например, только на части PR).")
            continue
        free -= 1
        on = f", стопкой на PR {', '.join('#' + str(n) for n in stack)}" if stack else ""
        notify(f"▶️ ACME-{number} «{title}» запущена{on}.")
