"""The Forgejo adapter of the handoff port (handoff.py): what the local delivery needs of the acme card process.

Every read is a fresh read of the card, and every write goes through the workflow's guards (forgejo_workflow.py):
a claim is the journal marker plus the working status, the finish is the release of the executor into the `merged`
event's status. Nothing here is shared with the planning adapter (forgejo_plan.py) except the workflow it is handed.
Errors of the workflow layer leave as the neutral errors of handoff.py: the strategy never sees a Forgejo type.
"""
import dataclasses
from contextlib import contextmanager

from . import handoff
from .forgejo_issues import Refused
from .forgejo_relations import ClaimLost, ClaimUnconfirmed, PartialRelations, RelationsUnconfirmed
from .forgejo_workflow import PartialTransition, header_end, header_field

UNFINISHED = (PartialTransition, ClaimUnconfirmed, PartialRelations, RelationsUnconfirmed)


@contextmanager
def neutral(what):
    """The workflow layer's errors as the port's: a lost claim, a refusal, a change that stopped midway, anything else."""
    try:
        yield
    except handoff.HandoffError:
        raise
    except ClaimLost as lost:
        raise handoff.Claimed(str(lost), lost.params.get("holder")) from lost
    except UNFINISHED as stopped:
        raise handoff.SettlePending(f"{what}: {stopped}") from stopped
    except Refused as refusal:
        raise handoff.Refused(f"{what}: {refusal}") from refusal
    except Exception as failure:
        raise handoff.HandoffError(f"{what}: {failure}") from failure


class ForgejoHandoff:
    def __init__(self, flow):
        self.flow = flow
        self.merged = flow.statuses.events.get("merged")
        if not self.merged:
            raise handoff.HandoffError("the project's statuses name no `merged` event: the local delivery has no "
                                       "status to finish a card in")

    def finished(self, task):
        """Closed as merged with the executor line cleared: the last write of a finish is done."""
        return (not task.open and task.statuses == (self.merged,)
                and header_field(task.body, self.flow.form.executor_prefix) == self.flow.form.no_executor)

    def look(self, number):
        with neutral(f"#{number}"):
            flow = self.flow
            task = flow.task(number)
            if task.task_id is None:
                raise handoff.Refused(f"#{number}: the title has no card ID, so no `Task:` line can name it")
            holder = flow.claims.holder(number)
            line = flow.live_line(task)
            takeable = (task.open and task.statuses == (flow.takeable_status,) and holder is None
                        and header_field(task.body, flow.form.executor_prefix) == flow.form.no_executor)
            if takeable:
                try:
                    flow.check_readiness(task.label, task.body)
                except Refused:
                    takeable = False
            return handoff.Look(number, f"{task.task_id} #{number}", task.name, task.open, line, holder, takeable,
                                self.finished(task))

    def claim(self, number, executor):
        with neutral(f"claim #{number}"):
            self.flow.claim(number, executor)

    def release(self, number, executor):
        with neutral(f"release #{number}"):
            self.flow.release(number, executor, self.flow.takeable_status)

    def finish(self, number, executor):
        with neutral(f"finish #{number}"):
            if self.finished(self.flow.task(number)):
                return
            self.flow.release(number, executor, self.merged)


class ForgejoBatch(ForgejoHandoff):
    """The batch port (handoff.py) over the same workflow: every write goes through its guards, every read is fresh.
    `owners`: the tracker logins whose `Слово владельца:` comment is the owner's word; with none, no word counts."""

    def __init__(self, flow, owners=()):
        super().__init__(flow)
        self.owners = {login.lower() for login in owners}

    def look(self, number):
        """As the single-card port, except that a card of an open batch has no live step of its own: its live check is
        the batch's, which the batch delivery blocks or waits for itself."""
        look = super().look(number)
        return dataclasses.replace(look, live=False) if look.live and self.batch(number) is not None else look

    def batch(self, number):
        with neutral(f"batch of #{number}"):
            flow = self.flow
            tasks = flow.tasks()
            task = next((item for item in tasks if item.number == number), None)
            if task is None:
                return None
            for holder, branch, order in flow.batches(tasks):
                if task.task_id not in order:
                    continue
                by_id = {item.task_id: item for item in tasks if item.task_id}
                members = []
                for task_id in order:
                    item = by_id.get(task_id)
                    if item is None:
                        raise handoff.Refused(f"the queue of #{holder} names {task_id}, which has no card")
                    members.append(handoff.Member(task_id, item.number, item.name,
                                                  item.statuses[0] if len(item.statuses) == 1 else None, item.open,
                                                  flow.live_line(item), flow.claims.holder(item.number)))
                return handoff.BatchView(holder.number, branch, tuple(members))
            return None

    def settle(self, number, status, executor, hold=False):
        """`hold`: the executor keeps the card (a pause the run resumes from), else a held card is released into it."""
        with neutral(f"settle #{number} as {status}"):
            flow = self.flow
            task = flow.task(number)
            if task.statuses == (status,):
                return
            if flow.claims.holder(number) == executor and not hold:
                flow.release(number, executor, status)
            else:
                flow.set_status(number, status)

    def drop_batch(self, holder):
        with neutral(f"drop the batch line of #{holder}"):
            flow = self.flow
            task = flow.task(holder)
            prefix = flow.form.batch_prefix
            if header_field(task.body, prefix) == "—":
                return
            lines = task.body.splitlines()
            end = header_end(lines)
            lines = [f"{prefix} —" if i < end and line.startswith(prefix) else line for i, line in enumerate(lines)]
            flow.set_body(holder, "\n".join(lines) + ("\n" if task.body.endswith("\n") else ""))

    ASK = "Жду слова владельца на вливание, голова партии: "

    def asked(self, number):
        """`(head or None, word)` events of the journal in order: an ask of this module, or a comment that starts as the
        owner's word does."""
        flow = self.flow
        for comment in flow.claims.journal(number):
            text = (comment.get("body") or "").strip()
            if text.startswith(self.ASK):
                yield "ask", text.removeprefix(self.ASK).strip()
            elif text.startswith(flow.form.owner_word_prefix.strip()) \
                    and str((comment.get("user") or {}).get("login", "")).lower() in self.owners:
                yield "word", text

    def ask_word(self, number, head):
        """Asks the owner, on the card, for the word to merge `head`; once per head, a newer ask replaces the older."""
        with neutral(f"ask the owner about #{number}"):
            events = list(self.asked(number))
            asks = [value for kind, value in events if kind == "ask"]
            if asks and asks[-1] == head:
                return
            self.flow.issues.comment(number, self.ASK + head)

    def owner_word(self, number, head):
        """The owner's word written after the latest ask and before any newer one, for exactly this head; else None.
        A word is a comment of one of the configured owner logins that starts with the card form's owner-word prefix
        (the harness never writes one: the client refuses such a comment)."""
        with neutral(f"owner word of #{number}"):
            current, found = None, None
            for kind, value in self.asked(number):
                if kind == "ask":
                    current, found = value, None
                elif current == head:
                    found = value
            return found
