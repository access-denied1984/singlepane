"""`harness kanban next`: start the cards of a project's `auto_cards` list by themselves, in that order.

A card is ready when it is to-do, assigned to the owner of the API key, has no run and no open pull request, and
every card that blocks it is closed or has an open pull request: a blocker's open PR is enough, the card is
stacked on it (`--on-pr`). Nothing waits for a review. At most `limit` runs are active at a time.
"""
import re

CARD_IN_PR = re.compile(r"(?:sc|acme)-(\d+)", re.IGNORECASE)


class StartFailed(Exception):
    """A ready card could not be started (for example its blockers' branches do not merge)."""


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


def ready(tracker, allowed, started, prs, settled=frozenset()):
    """[(card number, [open PR numbers of its blockers])], in the order of `allowed`. A blocker is settled when it is
    closed or sits in a column of `settled` (merged, waiting for the test)."""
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
        if not blocked:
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
        notify(f"▶️ ACME-{number} «{title}» запущена{on}.\nЧто сделать: ничего.")
