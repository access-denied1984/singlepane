"""Queue sources: what finds work and adds it to the work queue (queue_store.py) as typed entries.

A source has one method, `detect()`, that returns the `Detection`s it sees now. `feed` adds them through the queue
store, which keeps one entry per id (`kind:project:ref`), so a source may report the same work on every pass. A source
never decides what starts, in which order or how many at once: that is the queue rule's. A new source is one object
with `detect()`; the store's kind registry names the kinds it may add.
"""
from dataclasses import dataclass, field


SELECTS = ("requested_reviewer", "any_open_pr", "team")     # `[colleague_review] select`: which open PRs of colleagues are asked for
HEAD_CHANGES = ("supersede", "keep")                        # `[colleague_review] on_head_change`: what a new head does to the queued entry


@dataclass(frozen=True)
class Detection:
    kind: str
    project: str
    ref: object
    payload: dict = field(default_factory=dict)


class PrFixSource:
    """The pull requests of one project that need a fix; `numbers()` is the project's detection (item_collection)."""

    def __init__(self, project, numbers):
        self.project = project
        self.numbers = numbers

    def detect(self):
        return [Detection("pr_fix", self.project, number) for number in self.numbers()]


class ControlsSource:
    """The cards and epics of the owner's queue in `controls.json` (`controls.load(...)["queue"]`)."""

    def __init__(self, queue):
        self.queue = queue

    def detect(self):
        found = []
        for entry in self.queue:
            if entry["kind"] == "card":
                found.append(Detection("card", entry["project"], entry["number"]))
            elif entry["kind"] == "epic":
                found.append(Detection("epic", entry["project"], entry["name"]))
        return found


class ColleagueReviewSource:
    """The pull requests of colleagues that ask the owner for a review: one `colleague_review` entry per PR head, ref
    `<number>@<full head SHA>`. `prs()` is the project's current selection (`colleague_reviews.selected`), `queued` the
    queued entries of the kind the store holds. `on_head_change` says what a new head does to the queued entry of its PR:
    `supersede` lists only the current head, `keep` also lists the queued entries of heads that moved on (while the PR is
    still selected); the store's sync then drops or keeps them."""

    def __init__(self, project, prs, on_head_change, queued=()):
        if on_head_change not in HEAD_CHANGES:
            raise ValueError(f"unknown on_head_change {on_head_change!r}; known: {', '.join(HEAD_CHANGES)}")
        self.project, self.prs, self.on_head_change, self.queued = project, prs, on_head_change, queued

    def detect(self):
        found = self.prs()
        listed = [Detection("colleague_review", self.project, f"{pr['number']}@{pr['sha']}", dict(pr)) for pr in found]
        if self.on_head_change == "keep":
            current, open_prs = {d.ref for d in listed}, {pr["number"] for pr in found}
            old = [Detection("colleague_review", self.project, e["ref"], e["payload"]) for e in self.queued
                   if e["kind"] == "colleague_review" and e["ref"] not in current and e["payload"].get("number") in open_prs]
            listed = old + listed
        return listed


class CommentReplySource:
    """The comments written to the owner: one `comment_reply` entry per comment. `replies()` is the new ones
    (`comments_to_me.replies`); a queued entry stays listed, as nothing else would keep it through the store's sync."""

    def __init__(self, project, replies, queued=()):
        self.project, self.replies, self.queued = project, replies, queued

    def detect(self):
        found = [Detection("comment_reply", self.project, reply["ref"], reply["payload"]) for reply in self.replies()]
        listed = {d.ref for d in found}
        kept = [Detection("comment_reply", self.project, e["ref"], e["payload"]) for e in self.queued
                if e["kind"] == "comment_reply" and e["ref"] not in listed]
        return kept + found


def feed(store, sources, *, now):
    """Adds what the sources detect to the queue; the entries that were new, in detection order."""
    added = []
    for source in sources:
        for found in source.detect():
            entry = store.add(found.kind, found.project, found.ref, found.payload, now=now)
            if entry is not None:
                added.append(entry)
    return added
