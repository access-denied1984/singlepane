"""The Forgejo adapter of the planning port (planning.py): the cards of an epic, their blocker edges and their
readiness, read from the acme card process (forgejo_workflow.py). Read-only: the issues are read without a cache file
and nothing is written.

An epic is addressed by its issue number (or its card ID); its cards are the issues whose header names it as parent.
A card is takeable when it is open, has the one takeable status, no executor and a valid form; its blockers are all
its open dependencies in the repository, and a blocker is settled when it is closed or its work is already in the
batch branch of its epic (`Workflow.in_batch`, read from Git).
"""
import dataclasses

from .forgejo_issues import Refused
from .forgejo_workflow import NUMBER_RE, header_field
from ...ports.tracker import fallback_order
from ...core.planning import Access, Blocker, Card, Member, PortError

DENIED = (401, 403)


class ForgejoPort:
    def __init__(self, flow, watch=(), checkpoint_passed=None, order_fallback="number"):
        self.flow, self.watch = flow, frozenset(watch)
        self.order_fallback = order_fallback        # `queue.order_fallback`: how equal cards are placed
        self.checkpoint_passed = checkpoint_passed
        self._tasks = None

    def access(self):
        try:
            self.flow.issues.snapshot()          # the issue read itself, not the repository record
        except Exception as failure:
            if getattr(failure, "status", None) in DENIED:
                return Access(False, "scope")
            raise
        return Access(True)

    def tasks(self):
        if self._tasks is None:
            self._tasks = {task.number: task for task in self.flow.tasks()}
        return self._tasks

    def record(self, number):
        found = self.flow.issues.snapshot().get(str(number))
        if found is None:
            raise PortError(f"no card #{number}")
        return found

    def deps(self, number):
        return list(self.record(number).get("deps") or [])

    def tags(self, number):
        return frozenset(label["name"] for label in self.record(number)["labels"]) & self.watch

    def epic(self, ref):
        found = NUMBER_RE.fullmatch(str(ref))
        if found:
            number = int(found.group("number"))
        else:
            ids = [task.number for task in self.tasks().values() if task.task_id == ref]
            if len(ids) != 1:
                raise PortError(f"no single epic {ref!r}")
            number = ids[0]
        if number not in self.tasks():
            raise PortError(f"no epic {ref!r}")
        return [Member(task.number, tuple(self.deps(task.number)), self.tags(task.number),
                       fallback_order(task.number, self.record(task.number).get("created_at"), self.order_fallback))
                for task in self.tasks().values() if task.parent == number]

    def card(self, number):
        return dataclasses.replace(self.checked(number), title=self.title(number))

    def checked(self, number):
        task = self.tasks().get(number)
        if task is None:
            raise PortError(f"no card #{number}")
        form, flow = self.flow.form, self.flow
        if not task.open:
            return Card(number, False, "closed")
        if task.statuses != (flow.takeable_status,):
            return Card(number, False, "not-ready")
        if header_field(task.body, form.executor_prefix) != form.no_executor:
            return Card(number, False, "owned")
        try:
            flow.check_readiness(task.label, task.body)
        except Refused:
            return Card(number, False, "invalid-form")
        deps = self.deps(number)
        tasks = list(self.tasks().values())
        epic = flow.epic_of(task, tasks)
        if any(not flow.checkpoint_satisfied(other, epic, self.checkpoint_passed)
               for dep in deps if (other := self.tasks().get(dep)) is not None):
            return Card(number, False, "qa-checkpoint")
        try:
            order = flow.batch_order(epic, tasks) if epic is not None else []
        except Refused:         # blockers that make a cycle are the planner's own reason; the batch is not asked then
            order = []
        if order and order[-1].number == number:        # the last card delivers the batch: after every other member
            if any(item.open and not flow.in_batch(item, tasks) for item in order[:-1]):
                return Card(number, False, "batch-waiting")
        blockers = []
        for dep in deps:
            other = self.tasks().get(dep)
            settled = other is not None and (not other.open or flow.in_batch(other, tasks))
            blockers.append(Blocker(dep, settled))
        return Card(number, True, None, tuple(blockers), self.tags(number))

    def epics(self):
        """The open cards that have cards: `[{name, title, total, completed}]`; `name` is what a queue entry names."""
        tasks = list(self.tasks().values())
        return [{"name": str(task.number), "title": task.name if task.task_id is None else f"{task.task_id} — {task.name}",
                 "total": len(children), "completed": sum(1 for child in children if not child.open)}
                for task in tasks if task.open and (children := [child for child in tasks if child.parent == task.number])]

    def open_cards(self):
        """Every open card, by number: `[{number, title, status}]`."""
        return [{"number": task.number, "title": self.title(task.number), "status": task.status_text}
                for task in sorted(self.tasks().values(), key=lambda task: task.number) if task.open]

    def title(self, number):
        return self.record(number)["title"]
