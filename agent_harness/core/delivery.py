"""The delivery boundary of a project: what it may start and deliver, and what it prepares for a start.

The planner (planning.py) knows no pull request and no `gh`: for a card that is otherwise ready it asks the delivery
`admit(number, held)`, where `held` are the numbers of its blockers that are not settled, and gets an `Admission`.
A delivery by pull requests admits a card whose open blockers each have an open PR that form one stack, and hands
back the PR to stack the card on (`prepared`); it keeps the PR metadata, the planner and the tracker never see it.

What a project may do is its own setting, `delivery` in its project table (config.py): `pr` and `push` start and
deliver cards (a tick has always applied the PR stack rules to both), `local` takes one card at a time and merges it
into the local target branch (local_delivery.py; enabled only by a machine file), `preview` only shows the plan.
Anything else is not acted on: no PR is no permission.
"""
import re

from .planning import Admission, Free

ACTS = ("push", "pr", "local")
PULL_REQUESTS = ("push", "pr")      # the deliveries a tick applies the PR stack rules to (and that have `gh`)


def acts(project):
    """Whether a tick may sweep, start or write for this project. Fail-closed: only a delivery that says so."""
    return project.delivery in ACTS


def uses_prs(project):
    """Whether the project delivers through pull requests (`gh`, a pushed branch): `local` merges into the local
    target branch and has none, `preview` does nothing."""
    return project.delivery in PULL_REQUESTS


def card_in_pr(key):
    """The pattern for a card of the project whose issue key is `key` (`<key>-<number>`, in a branch or a title)."""
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(key)}-(\d+)", re.IGNORECASE)


def pr_cards(prs, key):
    """card number -> number of its open PR, from the card `<key>-<number>` named in a PR's branch or title."""
    card = card_in_pr(key)
    out = {}
    for pr in prs:
        for text in (pr.get("headRefName") or "", pr.get("title") or ""):
            found = card.search(text)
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


class Preview(Free):
    """Shows the plan, starts nothing: a card is admitted when nothing holds it."""

    def busy(self):
        return frozenset()


class Local(Free):
    """The local delivery (local_delivery.py): a card is admitted when nothing holds it, as by `Free`; a card with a
    live step is taken like any other (its live check is the step `qa`); no pull request and no stack."""

    def busy(self):
        return frozenset()


class PullRequests:
    """`prs`: the open pull requests `[{number, title, headRefName, baseRefName}]`, read by the caller."""
    def __init__(self, prs, key):
        self.prs, self.with_pr = list(prs), pr_cards(prs, key)

    def busy(self):
        """Cards that already have a PR of their own."""
        return frozenset(self.with_pr)

    def admit(self, number, held):
        if not held:
            return Admission(True, [])
        if any(blocker not in self.with_pr for blocker in held):
            return Admission(False)          # a blocker without a PR: the card waits for the blocker itself
        stack = sorted({self.with_pr[blocker] for blocker in held})
        if len(stack) > 1:
            top = top_of_chain(stack, self.prs)
            if top is None:
                return Admission(False, reason="stack")      # side by side: wait until enough of them are merged
            stack = [top]
        return Admission(True, stack)


def for_project(project, prs=()):
    if project.delivery == "local":
        return Local()
    return PullRequests(prs, project.key) if acts(project) else Preview()
