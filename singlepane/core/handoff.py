"""What the local delivery (local_delivery.py) asks of a tracker: a neutral port, owned by the harness.

A tracker client hands it out as `handoff_port(project)` (the Forgejo adapter is `forgejo_local.py`; another tracker
implements it on its own data, independently of the others). The strategy sees only the types below: a card's trailer
reference, who holds it, whether it has a live step, and four writes; never a status, a column or an API field.

  look(number) -> Look          the card as it is now (a fresh read, never a cache)
  claim(number, executor)       the executor holds the card when this returns; `Claimed` when another one does
  release(number, executor)     gives a card the strategy took back to the pool, when its start failed
  finish(number, executor)      the work is merged: the card is finished by the tracker's own process; a repeat of
                                the same call finishes a stopped one (`SettlePending`) and writes nothing when done

A failed call is an error of this module, never a guess: the strategy does not turn it into a finished or a free card.
"""
from dataclasses import dataclass


class HandoffError(Exception):
    """The tracker cannot answer or refused: nothing is assumed about what landed."""


class Claimed(HandoffError):
    """Another executor holds the card (`holder`): the strategy does not take it."""

    def __init__(self, message, holder=None):
        super().__init__(message)
        self.holder = holder


class Refused(HandoffError):
    """The tracker's process refuses the call (an idea, a closed card, not the holder): nothing was written."""


class SettlePending(HandoffError):
    """A multi-write change stopped midway; the same call again finishes it and adds nothing twice."""


@dataclass(frozen=True)
class Look:
    number: int
    reference: str          # what a commit's `Task:` line names: "<ID> #<N>"
    title: str              # the card's name, for the merge commit's title
    open: bool
    live: bool              # the card has a step that needs a live check: the delivery runs the step `qa` for it
    holder: str | None      # the executor that holds the card, if any
    takeable: bool          # open and free for the owner's process to take
    settled: bool           # finished by `finish`: nothing is left to write


def build(tracker, project):
    """The handoff port of the project's tracker client, or a `HandoffError` when it has none."""
    make = getattr(tracker, "handoff_port", None)
    if make is None:
        raise HandoffError(f"project {project.name}: its tracker has no handoff port, so it cannot deliver locally")
    return make(project)


# -- a batch (group_delivery.py) ------------------------------------------------------------------------------
#
# What the delivery of a batch asks of a tracker, on top of the port above. A batch is an open epic: its members are the
# epic's subtasks in the order their blockers allow, the last one delivers the batch. Which member is already in the
# batch is read from Git (group_delivery.in_batch), never from a status.
#
#   batch(number) -> BatchView | None   the batch the card belongs to, read fresh; None when the card is in no batch
#   scenario(number) -> str             what the step `qa` is told to do: the «QA» blocks of the epic and its members
#   settle(number, status, executor, hold=False)  the card gets the status; a card the executor holds is released into
#                                       it, unless `hold`: the executor keeps it (a pause its run resumes from)
#                                       (`SettlePending` when a multi-write change stopped; the same call repeats it)
#
# A status is a word of the project's own table; the strategy names only `merged`, and the adapter refuses a word its
# table does not have.


@dataclass(frozen=True)
class Member:
    task_id: str
    number: int
    title: str
    open: bool
    live: bool              # the card has a «QA» block
    holder: str | None

    @property
    def reference(self):
        return f"{self.task_id} #{self.number}"


@dataclass(frozen=True)
class BatchView:
    epic: int               # the epic card whose subtasks the members are
    branch: str
    members: tuple          # of Member, in the order of their blockers; the last delivers the batch
    live: bool              # the epic has a «QA» block of its own
