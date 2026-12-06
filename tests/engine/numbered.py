"""A fake tracker written for tasks by number, given the typed port (ports.py C1): the queue, the epics and their writes come from `queue_candidates`,
`epic_tasks` (an id is the number as text), `epic_of`, `task`, `set_status` and `close` of the fake, which stay as they were."""
from functools import wraps

from singlepane.engine.ports import Epic, QueueEntry


def _by_number(method):
    @wraps(method)
    def call(self, id, *rest):
        return method(self, int(id), *rest)
    return call


def _as_id(method):
    @wraps(method)
    def call(self, number):
        found = method(self, number)
        return None if found is None else str(found)
    return call


class Numbered:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if "epic_tasks" in cls.__dict__:
            cls.epic_tasks = _by_number(cls.__dict__["epic_tasks"])
        if "epic_of" in cls.__dict__:
            cls.epic_of = _as_id(cls.__dict__["epic_of"])

    def queue(self):
        return [QueueEntry("epic", epic=self.epic(str(task.number))) if self.epic_tasks(str(task.number)) else QueueEntry("task", task=task)
                for task in self.queue_candidates()]

    def epic(self, id):
        task = self.task(int(id))
        return Epic(id, task.title, task.state, task.status, task.url, task.body, task.updated)

    def set_epic_status(self, id, event):
        return self.set_status(int(id), event)

    def close_epic(self, id, reason):
        return self.close(int(id), reason)
