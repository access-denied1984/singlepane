"""The CASES of the old `tests/engine/test_decide.py`, copied: facts and journals with the decision the old decider gave.

The decision classes are the frozen ones (`oracle.decide_frozen`), the facts types those of `ports`."""
from singlepane.engine.ports import Facts, Task

from tests.engine.golden.oracle.decide_frozen import Ask, End, Step, Wait

ROUND_LIMIT = {"one more round": "worker", "accept": "checks", "stop": "end"}


def facts(**kw):
    base = dict(task=Task(1, "a task", "open", None), head="h1", base="master", pr=None, checks="none", closed=False)
    return Facts(**{**base, **kw})


def e(step, result, head=None, source="role", **extra):
    return {"step": step, "result": result, "head": head, "source": source, **extra}


EARLY = [e("take task", "ok"), e("branch", "ok"), e("merge base", "ok"), e("worker", "done", "h1"), e("push", "ok", "h1")]
REVIEWED = EARLY + [e("reviewer", "go", "h1")]
CHECKED = REVIEWED + [e("checks", "passed", "h1")]
PR = dict(pr=7)

CASES = {
    "fresh task": (facts(head=None), [], Step("take task")),
    "worker next after the actions": (facts(head=None), EARLY[:3], Step("worker")),
    "push next after the worker": (facts(head=None), EARLY[:4], Step("push")),
    "review next": (facts(), EARLY, Step("reviewer")),
    "review go then checks": (facts(), REVIEWED, Step("checks")),
    "checks running": (facts(checks="pending"), REVIEWED, Wait("checks: checks_pending")),
    "checks passed then open PR": (facts(), CHECKED, Step("open PR")),
    "pr exists skips open PR, waits for the owner": (facts(**PR), CHECKED, Wait("owner yes on merge")),
    "owner yes present": (facts(**PR), CHECKED + [e("owner yes on merge", "yes", "h1", "owner")], Step("merge")),
    "owner yes for an older head does not count": (
        facts(head="h2", **PR), CHECKED + [e("owner yes on merge", "yes", "h1", "owner")], Step("reviewer")),
    "review no_go goes back to the worker": (facts(), EARLY + [e("reviewer", "no_go", "h1")], Step("worker")),
    "worker again then review again": (
        facts(head="h2"), EARLY + [e("reviewer", "no_go", "h1"), e("worker", "done", "h2"), e("push", "ok", "h2")], Step("reviewer")),
    "new head after go: back to the review": (facts(head="h2"), CHECKED, Step("reviewer")),
    "go recorded by the owner counts": (
        facts(), EARLY + [e("reviewer", "go", "h1", "owner")], Step("checks")),
    "go for another head does not count": (
        facts(head="h2"), EARLY + [e("reviewer", "go", "h1", "owner")], Step("reviewer")),
    "checks failed goes back to the worker": (
        facts(), REVIEWED + [e("checks", "failed", "h1")], Step("worker")),
    "checks result of an old head": (facts(head="h2"), REVIEWED + [e("checks", "passed", "h1")], Step("reviewer")),
    "base conflict goes to the worker, who resolves it": (facts(conflict=True), CHECKED, Step("worker")),
    "round limit asks the owner": (
        facts(head="h3"),
        EARLY + [e("reviewer", "no_go", "h1"), e("worker", "done", "h2"), e("reviewer", "no_go", "h2"),
                 e("worker", "done", "h3"), e("reviewer", "no_go", "h3")],
        Ask("reviewer: round limit", ROUND_LIMIT)),
    "owner: one more round": (
        facts(head="h3"),
        EARLY + [e("reviewer", "no_go", "h1")] * 3
        + [e("reviewer", "round limit", "h3", "owner", answer="one more round")], Step("worker")),
    "owner: accept goes on to checks": (
        facts(head="h3"),
        EARLY + [e("reviewer", "no_go", "h1")] * 3
        + [e("reviewer", "round limit", "h3", "owner", answer="accept")], Step("checks")),
    "owner: stop ends": (
        facts(head="h3"),
        EARLY + [e("reviewer", "no_go", "h1")] * 3
        + [e("reviewer", "round limit", "h3", "owner", answer="stop")], End("stop")),
    "rounds restart after the owner's answer": (
        facts(head="h4"),
        EARLY + [e("reviewer", "no_go", "h1")] * 3
        + [e("reviewer", "round limit", "h3", "owner", answer="one more round"),
           e("worker", "done", "h4"), e("reviewer", "no_go", "h4")], Step("worker")),
    "a role that needs the owner asks": (
        facts(), EARLY + [e("reviewer", "escalate", "h1")], Ask("reviewer", {})),
    "owner declined the merge": (
        facts(**PR), CHECKED + [e("owner yes on merge", "no", "h1", "owner")], Step("worker")),
    "owner stopped the task at the merge question": (
        facts(**PR), CHECKED + [e("owner yes on merge", "stop", "h1", "owner")], End("owner yes on merge: stop")),
    "owner retried a failed worker": (
        facts(), EARLY + [e("worker", "failed", "h1"), e("worker", "retry", "h1", "owner", action="retry")], Step("worker")),
    "owner retried a role that went to the owner": (
        facts(), EARLY + [e("reviewer", "escalate", "h1"), e("reviewer", "retry", "h1", "owner", action="retry")], Step("reviewer")),
    "owner stopped a task": (
        facts(), EARLY + [e("reviewer", "escalate", "h1"), e("reviewer", "stop", "h1", "owner", action="stop")], End("stopped by the owner")),
    "owner stopped a base conflict": (
        facts(conflict=True), EARLY + [e("base conflict", "stop", "h1", "owner", action="stop")], End("stopped by the owner")),
    "all steps done": (
        facts(**PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1"),
                   e("task status: done", "ok", "h1"), e("close task", "ok", "h1")], End("done")),
    "the task's status is set, then the task closed": (
        facts(**PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1"),
                   e("task status: done", "ok", "h1")], Step("close task")),
    "closed by its PR's merge: the status is set": (
        facts(closed=True, **PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1")], Step("task status: done")),
    "closed by its PR's merge: the task is closed": (
        facts(closed=True, **PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1"),
                   e("task status: done", "ok", "h1")], Step("close task")),
    "closed by its PR's merge: all steps done": (
        facts(closed=True, **PR),
        CHECKED + [e("owner yes on merge", "yes", "h1", "owner"), e("merge", "ok", "h1"),
                   e("task status: done", "ok", "h1"), e("close task", "ok", "h1")], End("done")),
    "task closed": (facts(closed=True), [], End("task closed")),
    "task closed beats a pending step": (facts(closed=True), EARLY, End("task closed")),
}
