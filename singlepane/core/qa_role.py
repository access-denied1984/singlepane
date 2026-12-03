"""The roles that hold a stand (`stand = true` in settings/roles.py): `qa` in the shipped `default` preset.

A role of this kind is not a step inside the core: it is a role of the project's graph like any other (its `on` says where
`pass` and `fail` lead, `[merge] requires` says whether its `pass` gates the merge). What it adds to a role is the stand:
its board task is made by `qa_step.BoardQa`, which takes the lease from port `stand` (lease store, recovery after a
restart, release read back from the stand), so the lease is stored before the task exists and released when the task
ends, with a `pass`, a `fail` or an error. The result belongs to one head: a result for another head is dropped and the
check starts again on the head asked for.

`advance` is one pass of the role: `None` while it works, else `(result, board task)` where the result is shaped like a
board completion (`metadata.verdict`, `metadata.head`, `summary`), so that the roles' routing reads it like any other.
"""
from . import alarms, kanban_run, qa_step

QaError, AllocationOpen, CleanupBlocked, LeaseLost = qa_step.QaError, qa_step.AllocationOpen, qa_step.CleanupBlocked, qa_step.LeaseLost
Verdict, evidence_text = qa_step.Verdict, qa_step.evidence_text


class RoleQa(qa_step.BoardQa):
    """The check of a role that holds a stand: its brief is the role's own and it reports the head as `head` (what
    `merge_condition` reads), and as `sha`."""

    def __init__(self, *args, role, **kwargs):
        self.role = role
        super().__init__(*args, **kwargs)

    def brief_file(self):
        return kanban_run.brief_file(self.role)

    def stamp(self):
        return {"role": self.role.name}

    def head_fields(self, head):
        return f'"head": "{head}", "sha": "{head}", '


def scenario_of(tracker, project, s):
    """What the check walks: the QA block of the card when the tracker has a handoff port that reads one, else the card
    as the worker was given it."""
    from . import handoff
    try:
        found = handoff.build(tracker, project).scenario(s["number"])
    except (handoff.HandoffError, AttributeError, KeyError, TypeError, OSError):
        found = ""
    if found and found.strip():
        return found
    return (f"No scenario block is written on the card. Read the card {s['ref']} «{s['title']}» (the brief of board "
            f"task {s['tasks'][0]}), walk what its goal and its acceptance say a user meets, and judge the head by them.")


def step_of(project, state_dir, s, tracker, role, pick, workspace=None):
    """The check of `role` for this run. `pick(taken, role=name)` chooses its profile (default: an open pool of the machine)."""
    from . import local_delivery
    choose = pick or local_delivery.choose_qa
    link = getattr(tracker, "url", lambda number: None)(s["number"]) if tracker is not None else None
    return RoleQa(project, state_dir, s, role=role, scenario=scenario_of(tracker, project, s), link=link,
                  qa=lambda taken: choose(taken, role=role.name), workspace=workspace)


def advance(project, state_dir, s, tracker, role, head, stage, pick, workspace=None):
    """One pass of the role's check of `head`. A check that ended with no verdict (or a pass with no evidence) is a failed
    attempt of the role: a result with no verdict. A lease the stand lost voids the check and it starts again; a release
    the stand did not confirm, or a stand that cannot be reached while the QA works, is tried again by the next pass."""
    step = step_of(project, state_dir, s, tracker, role, pick, workspace)
    try:
        verdict = step(head, stage)
        if verdict is not None and verdict.sha != head:
            verdict = step(head, stage)     # a result for another head is never taken: this call voids it and starts again
    except LeaseLost:
        return None
    except AllocationOpen as error:      # `CleanupBlocked` too: the release is read back again by the next pass
        alarms.report(f"{s['id']}: the check by {role.name} of {head[:9]} is not closed: {error}")
        return None
    except QaError as error:
        record = s.get("qa")
        if record and record.get("allocation") and not record.get("closed"):
            alarms.report(f"{s['id']}: the check by {role.name} of {head[:9]} could not be followed: {error}")
            return None
        task = (record or {}).get("task")
        if record and record.get("task"):
            step.void(record, str(error))
        return {"metadata": {}, "summary": str(error)}, task or f"stand:{role.name}:{head}"
    if verdict is None:
        return None
    meta = {"verdict": verdict.outcome, "head": verdict.sha}
    if verdict.outcome != "pass":
        meta["findings"] = [verdict.evidence]
    return {"metadata": meta, "summary": verdict.evidence}, s["qa"]["task"]
