"""The Forgejo adapter of the handoff port (handoff.py): what the local delivery needs of the acme card process.

Every read is a fresh read of the card, and every write goes through the workflow's guards (forgejo_workflow.py):
a claim is the journal marker plus the working status, the finish is the release of the executor into the `merged`
event's status. Nothing here is shared with the planning adapter (forgejo_plan.py) except the workflow it is handed.
Errors of the workflow layer leave as the neutral errors of handoff.py: the strategy never sees a Forgejo type.
"""
import dataclasses
from contextlib import contextmanager

from ...core import handoff
from .forgejo_issues import Refused
from .forgejo_relations import ClaimLost, ClaimUnconfirmed, PartialRelations, RelationsUnconfirmed
from .forgejo_workflow import PartialTransition, header_field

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
            line = bool(flow.qa_scenario(task))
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
    The owner's Yes to a merge is not here: it is an `approvals.gate` question (controls.json), not a card comment."""

    def __init__(self, flow, *, checkpoint_passed=None):
        super().__init__(flow)
        self.checkpoint_passed = checkpoint_passed

    def look(self, number):
        """As the single-card port, except that a card of an open batch has no live step of its own: its live check is
        the batch's, the step `qa` of the batch delivery."""
        look = super().look(number)
        return dataclasses.replace(look, live=False) if look.live and self.batch(number) is not None else look

    def batch(self, number):
        with neutral(f"batch of #{number}"):
            flow = self.flow
            tasks = flow.tasks()
            task = next((item for item in tasks if item.number == number), None)
            epic = flow.epic_of(task, tasks) if task is not None else None
            if epic is None:
                return None
            ordered = flow.batch_order(epic, tasks)
            if any(item.task_id is None for item in ordered):
                raise handoff.Refused(f"{epic.reference}: a subtask has no card ID, so no `Task:` line can name it")
            head = self.delivering_head(ordered)
            members = tuple(handoff.Member(item.task_id, item.number, item.name, item.open,
                                           (item is head or not flow.qa_checkpoint(item)) and bool(flow.qa_scenario(item)),
                                           flow.claims.holder(item.number))
                            for item in ordered)
            return handoff.BatchView(epic.number, flow.batch_branch(epic), members, bool(flow.qa_scenario(epic)))

    @staticmethod
    def delivering_head(ordered):
        """The last open card of the batch order delivers the group (`group_delivery.checker_of`)."""
        return next((item for item in reversed(ordered) if item.open), ordered[-1] if ordered else None)

    def checkpoint_dependencies(self, number):
        with neutral(f"checkpoint dependencies of #{number}"):
            flow = self.flow
            task = flow.task(number)
            return tuple(sorted(blocker.number for blocker in flow.dependencies(task)
                                if blocker.parent != task.number and flow.qa_checkpoint(blocker)))

    def checkpoint_blockers(self, number, *, head=None):
        with neutral(f"checkpoint blockers of #{number}"):
            flow = self.flow
            task = flow.task(number)
            batch = flow.epic_of(task)
            reader = self.checkpoint_passed
            accepted = (lambda n, branch, scenario: reader(n, branch, scenario, head=head)) if head and reader else reader
            return tuple(sorted(blocker.number for blocker in flow.dependencies(task)
                                if blocker.parent != task.number
                                and not flow.checkpoint_satisfied(blocker, batch, accepted)))

    def checkpoint(self, number):
        with neutral(f"checkpoint of #{number}"):
            task = self.flow.task(number)
            result = self.flow.checkpoint_scenario(task)
            if self.flow.qa_checkpoint(task) and not result:
                raise handoff.Refused(f"#{number}: checkpoint requires pre-retirement and a filled QA section")
            return result

    def scenario(self, number):
        """Final QA uses the epic and member scenarios in batch order, except scenarios assigned to a member's checkpoint:
        the group head runs no checkpoint of its own, so its scenario stays in the final QA."""
        with neutral(f"scenario of #{number}"):
            flow = self.flow
            tasks = flow.tasks()
            task = next((item for item in tasks if item.number == number), None)
            if task is None:
                raise handoff.Refused(f"no card #{number}")
            epic = flow.epic_of(task, tasks)
            ordered = flow.batch_order(epic, tasks) if epic is not None else []
            cards = [epic, *ordered] if epic is not None else [task]
            head = self.delivering_head(ordered)
            return "\n\n".join(f"### {card.label}\n" + "\n".join(flow.qa_scenario(card))
                                for card in cards if (epic is None or card is head or not flow.qa_checkpoint(card))
                                and flow.qa_scenario(card))

    def settle(self, number, status, executor, hold=False):
        """`hold`: the executor keeps the card (a pause the run resumes from), else a held card is released into it."""
        with neutral(f"settle #{number} as {status}"):
            flow = self.flow
            status = self.merged if status == "merged" else status
            task = flow.task(number)
            if task.statuses == (status,):
                return
            if flow.claims.holder(number) == executor and not hold:
                flow.release(number, executor, status)
            else:
                flow.set_status(number, status)
