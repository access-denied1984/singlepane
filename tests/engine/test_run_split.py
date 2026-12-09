"""`split task` (singlepane/engine/run.py): the parts enter the queue in order and the work waiting on the task waits on its parts."""
from types import SimpleNamespace

from singlepane.engine import run


class Tracker:
    def __init__(self, blocking=(), fail=None):
        self.edges = set()          # (blocked, blocker)
        self.status = {}
        self.closed = {}
        self.dependents = list(blocking)
        self.fail = fail            # a write that raises once: ("add_blocker", (number, blocker)) | ("set_status", number) | ("close", number)
        self.created = []
        self.statuses = {"queue": "Queue", "backlog": "Backlog"}      # event -> the tracker's status name

    def split(self, number, tasks):
        if not self.created:
            self.created = [100 + i for i in range(len(tasks))]
        return list(self.created)

    def _maybe_fail(self, key):
        if self.fail == key:
            self.fail = None
            raise RuntimeError("HTTP 500")

    def add_blocker(self, number, blocker):
        self._maybe_fail(("add_blocker", (number, blocker)))
        new = (number, blocker) not in self.edges
        self.edges.add((number, blocker))
        return new

    def blockers(self, number):
        return sorted(b for n, b in self.edges if n == number)

    def blocking(self, number):
        return list(self.dependents)

    def set_status(self, number, event):
        self._maybe_fail(("set_status", number))
        status = self.statuses[event]
        changed = self.status.get(number) != status
        self.status[number] = status
        return changed

    def close(self, number, reason):
        self._maybe_fail(("close", number))
        self.closed[number] = reason
        return True

    def task(self, number):
        return SimpleNamespace(number=number, status=self.status.get(number), state="closed" if number in self.closed else "open")


def ctx_for(tracker, tasks, close_reason="completed"):
    entries = [{"result": "split", "data": {"tasks": tasks}}]
    loaded = SimpleNamespace(repository_value=lambda repository, name: {"close_reason": close_reason}[name])
    return SimpleNamespace(tracker=tracker, entries=entries, task=SimpleNamespace(number=9), loaded=loaded, engine=SimpleNamespace(repository="r"))


def tasks(*needs):
    return [{"title": f"part {i}", "body": "", **({"needs": list(n)} if n is not None else {})} for i, n in enumerate(needs)]


def test_split_parts_get_needs_edges():
    tracker = Tracker()
    assert run.run_split(ctx_for(tracker, tasks(None, [0], [0, 1])), "split task").result == "ok"
    assert tracker.edges == {(101, 100), (102, 100), (102, 101)}


def test_split_moves_dependents_to_parts():
    tracker = Tracker(blocking=[40, 41])
    run.run_split(ctx_for(tracker, tasks(None, [0])), "split task")
    assert tracker.edges == {(101, 100), (40, 100), (40, 101), (41, 100), (41, 101)}


def test_split_parts_queued_or_held():
    tracker = Tracker()
    run.run_split(ctx_for(tracker, tasks(None, [0], None)), "split task")
    assert tracker.status == {100: "Queue", 101: "Queue", 102: "Queue"}      # a part held by its needs waits in the queue, not in the backlog the owner unqueues to


def test_split_closes_parent_with_parts():
    tracker = Tracker()
    run.run_split(ctx_for(tracker, tasks(None, [0])), "split task")
    assert tracker.closed == {9: "completed"}


def test_split_partial_is_retried():
    tracker = Tracker(blocking=[40], fail=("add_blocker", (40, 101)))
    ctx = ctx_for(tracker, tasks(None, [0]))
    first = run.run_split(ctx, "split task")
    assert first.result == "partial" and first.data["failed"][0]["reason"] == "HTTP 500"
    assert tracker.closed == {}                 # the parent stays open until every part is written
    assert run.run_split(ctx, "split task").result == "ok"
    assert (40, 101) in tracker.edges and tracker.closed == {9: "completed"}


def test_split_without_needs_runs_parts_in_parallel():
    tracker = Tracker()
    run.run_split(ctx_for(tracker, tasks(None, None, None)), "split task")
    assert tracker.edges == set()
    assert set(tracker.status.values()) == {"Queue"}


def test_split_ignores_needs_that_name_no_part():
    tracker = Tracker()
    run.run_split(ctx_for(tracker, tasks([5], [1], [-1])), "split task")
    assert tracker.edges == set()


class GitHubLike(Tracker):
    """Closes as GitHub does: `state_reason` is `completed`, `not_planned` or `reopened`, any other text is HTTP 422."""

    def __init__(self):
        super().__init__()
        self.close_calls = 0

    def close(self, number, reason):
        self.close_calls += 1
        if reason not in ("completed", "not_planned", "reopened"):
            raise RuntimeError("HTTP 422: Validation Failed: state_reason is not included in the list")
        return super().close(number, reason)


def test_split_closes_with_the_setting_and_says_the_split_in_the_note():
    tracker = GitHubLike()
    done = run.run_split(ctx_for(tracker, tasks(None, [0])), "split task")
    assert done.result == "ok" and tracker.closed == {9: "completed"} and tracker.close_calls == 1
    assert "split into #100, #101" in done.note


def test_split_closes_with_the_close_reason_of_the_settings():
    tracker = GitHubLike()
    run.run_split(ctx_for(tracker, tasks(None), close_reason="not_planned"), "split task")
    assert tracker.closed == {9: "not_planned"}
