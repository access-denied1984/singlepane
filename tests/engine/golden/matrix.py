"""The facts a journal prefix is decided under: the calm profile, every single deviation, then every pair of the common ones.

`VARIES[workflow]` lists the `Facts` attributes the workflow's facts reader (`works_on.*_facts`, `ports.read_facts`/`local_facts`)
can set to anything but their default. An attribute a reader never sets is not varied: it would test a state the engine cannot be in
(a local workflow reads no code host, so no `pr` and no `checks`; a mention reads only whether its comment is gone; an epic reads
no blockers, no threads and no review). `reviewed` and `needs_work` are the facts of the PR workflows and of a task that waits on
threads; `members_open`/`members_in` those of an epic. The calm profile always has no PR: it is the one fixed starting point.
"""
from dataclasses import replace

from singlepane.engine.ports import Facts, Task

CAP = 64            # profiles per prefix; reported in the summary

VARIES = {
    "task": ("closed", "blocked", "pr", "wanted", "base_ahead", "conflict", "checks", "needs_work", "earlier_members_pending",
             "checkout_busy", "in_epic_branch", "epic_branch_ready", "head", "commit"),
    "task local": ("closed", "blocked", "wanted", "base_ahead", "conflict", "earlier_members_pending", "checkout_busy",
                   "in_epic_branch", "epic_branch_ready", "head", "commit"),
    "epic": ("closed", "pr", "checks", "base_ahead", "conflict", "checkout_busy", "epic_branch_ready", "members_open",
             "members_in", "head", "commit"),
    "epic local": ("closed", "base_ahead", "conflict", "checkout_busy", "epic_branch_ready", "members_open", "members_in",
                   "head", "commit"),
    "pr review": ("closed", "base_ahead", "conflict", "needs_work", "reviewed", "head", "commit"),
    "pr comments": ("closed", "base_ahead", "conflict", "needs_work", "reviewed", "head", "commit"),
    "mention": ("closed",),
}

# (attribute, label, value) in the order the deviations are listed; `head`/`commit` move to a value built from the calm one
SINGLE = (
    ("closed", "closed", True), ("blocked", "blocked", (2,)), ("pr", "pr", 7), ("wanted", "wanted", "other"),
    ("base_ahead", "base_ahead", 1), ("conflict", "conflict", True), ("checks", "checks pending", "pending"),
    ("checks", "checks passed", "passed"), ("checks", "checks failed", "failed"),
    ("needs_work", "needs_work", (("t1", "c1", "u1"),)), ("earlier_members_pending", "earlier_members_pending", True),
    ("members_open", "members_open", (2,)), ("members_in", "members_in", (3,)), ("checkout_busy", "checkout_busy", True),
    ("in_epic_branch", "in_epic_branch", True), ("epic_branch_ready", "epic_branch_ready", True), ("reviewed", "reviewed", True),
    ("head", "head moved", None), ("commit", "commit moved", None),
)
PAIRED = ("closed", "conflict", "base_ahead", "pr", "checks pending", "needs_work", "head moved")


def last(entries: list[dict], key: str, default: str) -> str:
    return next((entry[key] for entry in reversed(entries) if entry.get(key)), default)


def profiles(entries: list[dict], workflow: str, cap: int = CAP) -> list[Facts]:
    head, commit = last(entries, "head", "h1"), last(entries, "commit", "c1")
    calm = Facts(task=Task(1, "a task", "open", None), head=head, base="master", pr=None, checks="none", closed=False, commit=commit)
    moved = {"head": f"{head}-moved", "commit": f"{commit}-moved"}
    varies = VARIES[workflow]
    singles = [(label, {attribute: moved.get(attribute, value) if value is None else value})
               for attribute, label, value in SINGLE if attribute in varies]
    found = [calm] + [replace(calm, **change) for _, change in singles]
    kept = [(label, change) for label, change in singles if label in PAIRED]
    for i, (_, first) in enumerate(kept):
        for _, second in kept[i + 1:]:
            if first.keys().isdisjoint(second):
                found.append(replace(calm, **first, **second))
    return found[:cap]
