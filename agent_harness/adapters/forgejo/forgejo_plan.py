"""The Forgejo adapter of the planning port (planning.py): the cards of an epic, their blocker edges and their
readiness, read from the acme card process (forgejo_workflow.py). Read-only: the issues are read without a cache file
and nothing is written.

An epic is addressed by its issue number (or its card ID); its cards are the issues whose header names it as parent.
A card is takeable when it is open, has the one takeable status, no executor and a valid form; its blockers are all
its open dependencies in the repository, and a blocker is settled when it is closed or is an in-batch card of the
same batch (`Workflow.batch_mates`).
"""
import dataclasses

from .forgejo_issues import Refused
from .forgejo_workflow import NUMBER_RE, header_field
from .planning import Access, Blocker, Card, Member, PortError

DENIED = (401, 403)


class ForgejoPort:
    def __init__(self, flow, watch=()):
        self.flow, self.watch = flow, frozenset(watch)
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
        return [Member(task.number, tuple(self.deps(task.number)), self.tags(task.number))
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
        tasks = list(self.tasks().values())
        batch = next((order for _, _, order in flow.batches(tasks) if task.task_id in order), None)
        if batch is not None and task.task_id == batch[-1]:     # the check task goes last: after every other member
            by_id = {item.task_id: item for item in tasks if item.task_id}
            if any(by_id[member].open and by_id[member].statuses != (flow.batch_status,)
                   for member in batch[:-1] if member in by_id):
                return Card(number, False, "batch-waiting")
        mates = flow.batch_mates(task, tasks)
        blockers = []
        for dep in self.deps(number):
            other = self.tasks().get(dep)
            settled = other is not None and (not other.open or (dep in mates and other.statuses == (flow.batch_status,)))
            blockers.append(Blocker(dep, settled))
        return Card(number, True, None, tuple(blockers), self.tags(number), live=flow.live_line(task),
                    batch=batch is not None)

    def epics(self):
        """The cards that have cards: `[{name, title, total, completed}]`; `name` is what a queue entry names."""
        tasks = list(self.tasks().values())
        return [{"name": str(task.number), "title": task.name if task.task_id is None else f"{task.task_id} — {task.name}",
                 "total": len(children), "completed": sum(1 for child in children if not child.open)}
                for task in tasks if (children := [child for child in tasks if child.parent == task.number])]

    def open_cards(self):
        """Every open card, by number: `[{number, title, status}]`."""
        return [{"number": task.number, "title": self.title(task.number), "status": task.status_text}
                for task in sorted(self.tasks().values(), key=lambda task: task.number) if task.open]

    def title(self, number):
        return self.record(number)["title"]
