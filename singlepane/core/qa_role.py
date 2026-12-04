"""The roles that hold a stand (`stand = true` in settings/roles.py): `qa` in the shipped `default` preset, and the live
check of the delivery modes, which is the check of that role.

A role of this kind is a role of the project's graph like any other (its `on` says where `pass` and `fail` lead,
`[merge] requires` says whether its `pass` gates the merge). What it adds is the stand. One check is a step kept in the
run's state under `qa`, one per (head, stage); a record names the role that made it:

1. The check asks the project's stand (port `stand`, the adapter the project's `stand` settings name) for a lease for
   the time of the step, under an idempotency key of its own; what the stand hands out goes into the QA's brief. The
   lease is stored on the step by the port's lease store (ports/stand_leases.py): the key and `requested` before the
   request, the answer (id, `lease_until`) after it. A restart in between repeats an unanswered request under the same
   key, or asks the stand for the lease's status instead of allocating again.
2. It creates a board task for the role, run by an open pool's profile chosen like the reviewer's (`assign.pick_qa`),
   one that is neither the author nor the reviewer of the run or of its batch when another is open. The QA walks the
   scenario on the head named in the brief and ends with
   `kanban_complete(metadata={"verdict": "pass" | "fail", "head": <head>, "evidence": [...]})`.
3. Every pass while the QA works extends the lease; a stand that no longer knows it (its lease ran out) voids the step.
4. When the task is done, the lease is released (only the stand's read-back confirms it; an unconfirmed release keeps
   the step open and the next pass releases again, and no result is taken before) and the result is returned as a
   `Verdict` bound to the head the QA reported. A `pass` with no `evidence` is no result at all. The caller compares
   that head with the one it asked for; the decision is the caller's, the step only brings the result.

Another head or stage voids the step (its lease is released) and the next call starts a new one: an earlier result is
never reused for another head.

`advance` is one pass of the role: `None` while it works, else `(result, board task)` where the result is shaped like a
board completion (`metadata.verdict`, `metadata.head`, `summary`), so that the roles' routing reads it like any other.
"""
import json
from dataclasses import dataclass

from ..ports import stand as stand_port
from ..ports import stand_leases
from ..settings import config
from . import alarms, kanban_run, stand_route

TTL = 1800            # seconds an Allocation lives without a heartbeat: longer than the pause between two passes


class QaError(Exception):
    """The step cannot be made or answered: no QA, a server that refuses, a task that ended without a verdict."""


class AllocationOpen(QaError):
    """The server did not confirm the close of the step's Allocation (a refused or unreachable DELETE). The step stays
    open and the next pass deletes again: a state that clears by itself, not one for the owner."""


class CleanupBlocked(AllocationOpen):
    pass


class LeaseLost(QaError):
    """The server no longer knows the Allocation of the step: the step and its result are void."""


@dataclass(frozen=True)
class Verdict:
    sha: str            # the head the QA says it checked
    stage: str          # `before` the merge or `after` it
    outcome: str        # `pass` or `fail`
    evidence: str


def evidence_text(value):
    if isinstance(value, (list, tuple)):
        return "\n".join(str(item) for item in value)
    return "" if value is None else str(value)


class RoleQa:
    """The check of a role that holds a stand: its brief is the role's own and it reports the head as `head` (what
    `merge_condition` reads), and as `sha`.

    `step(head, stage) -> Verdict | None`: `None` while the QA works (the step is started on the first call).
    Raises `LeaseLost` and `QaError`. `taken`: profiles that wrote or reviewed any part of the work. `qa(taken)`:
    the profile (an account) that runs the role `qa` for it; a `QaError` when no pool is open."""

    def __init__(self, project, state_dir, run, *, role, scenario, qa, link=None, kanban=None, board_task=None,
                 http=None, save=None, taken=(), workspace=None, retain=False, stand=None):
        self.project, self.run, self.scenario, self.link = project, run, scenario, link
        self.role = role
        self.kanban = kanban or kanban_run.kanban
        self.board_task = board_task or kanban_run.board_task
        self.taken, self.choose_qa = tuple(taken), qa
        self.workspace, self.retain = workspace or run["worktree"], retain
        self.save = save or (lambda s: kanban_run.write(state_dir, s))
        adapter, options, self.resources = config.stand_settings(project)
        self.stand = stand or stand_port.build(adapter, {**options, **({"http": http} if http else {})})
        self.leases = stand_leases.Leases(self.stand, lambda: self.save(self.run),
                                          stand_route.route_for(project, state_dir, run))

    # -- the stand

    def attempt(self, head, stage):
        """The number of earlier attempts of this (head, stage) that were voided: the idempotency key of an allocate is
        stable for every repeat of one allocate (a crash before the record was saved asks for the same lease) and
        new after a void, since the stand hands back the earlier lease, expired or closed, for a key it knows."""
        return sum(1 for old in self.run.get("qa_history", [])
                   if (old.get("sha"), old.get("stage")) == (head, stage) and (old.get("allocation") or old.get("lease")))

    def run_of(self, stage):
        return {**self.run, "stage": stage}

    def allocate(self, record, head, stage):
        """The lease the stand gives for this step, stored on `record` (`None`: the project has no stand). An outcome
        the stand leaves unknown (it did not answer, or answered with a server error) is asked again under the same
        key, and again after a restart: the stand hands back the lease it made. A refusal is final."""
        key = f"harness:{self.run['id']}:{stage}:{head}:{self.attempt(head, stage)}"
        return self.request(lambda: self.leases.acquire(record, self.run_of(stage), head, self.resources, key))

    def request(self, ask):
        try:
            return ask()
        except stand_port.StandError as error:
            raise QaError(f"project {self.project.name}: {error}") from error

    def beat(self, record):
        """Extends the lease of a step: True while the stand knows it, False once it is gone. A refusal or an
        unreachable stand raises `StandError`."""
        try:
            self.stand.extend(record["allocation"])
        except stand_port.StandError as error:
            if error.kind == "refused" and self.stand.status(record["allocation"]) == "gone":
                return False
            raise
        return True

    def release(self, record):
        """`released` once the stand confirms the release; the stand's word, never a request's status, closes a lease.
        `unconfirmed` clears by itself (settling, unreadable); `blocked` names cleanup blockers."""
        return self.leases.release(record, self.run_of(record["stage"]), self.resources)

    def confirm(self, record):
        """Raises unless the stand confirmed the release: `AllocationOpen` for what clears by itself (retried by the
        next pass), `CleanupBlocked` for cleanup blockers the stand names."""
        outcome = self.release(record)
        name = record.get("allocation") or record["lease"]["idempotency_key"]
        if outcome == "blocked":
            raise CleanupBlocked(f"allocation {name}: the stand names cleanup blockers")
        if outcome != "released":
            raise AllocationOpen(f"allocation {name} is not closed: the release is not confirmed")

    def upgrade(self, record):
        """A step stored before leases were recorded holds its allocation in the step's own fields: the lease record
        is made from them, so recovery and release treat it like any other (no other migration here)."""
        if record.get("allocation") and "lease" not in record:
            sha = record.get("sha") or ""
            record["lease"] = {"idempotency_key": record.get("idempotency_key")
                                                  or f"harness:{self.run['id']}:{record.get('stage')}:{sha}:stored",
                               "state": "released" if record.get("closed") else "allocated",
                               "lease_id": record["allocation"], "lease_until": record.get("lease_until"), "head": sha,
                               "offer": record.get("answer") or {}}
        return record

    def mark(self, record, **fields):
        """Sets `fields` on the step. The lease store saves the run while a release is confirmed, and a save may replace
        the run's own copy of the step: the flags go on that copy too, or the saved step would stay open."""
        record.update(fields)
        live = self.run.get("qa")
        if live is not None and live is not record and (live.get("sha"), live.get("stage"), live.get("task")) == (
                record.get("sha"), record.get("stage"), record.get("task")):
            live.update(fields)

    def close(self, record):
        """Releases the lease of a step (once). `closed` is written only after the stand confirmed the release; an
        unconfirmed one is `AllocationOpen` and the step stays open, so the next pass releases again."""
        if self.upgrade(record).get("lease") and not record.get("closed"):
            self.confirm(record)
            self.mark(record, closed=True)
            self.save(self.run)

    def finalize(self, record):
        if not self.upgrade(record).get("lease") or record.get("cleanup_verified"):
            return
        self.confirm(record)
        self.mark(record, closed=True, cleanup_verified=True)
        self.save(self.run)

    # -- the QA

    def settle(self, record, state, outcome, head=None):
        """The attempt of the QA's task ends with `state` (in the record, the caller stores it)."""
        if record.get("task"):
            kanban_run.settle_attempt(self.run, role="qa", board_task=record["task"], state=state, outcome=outcome,
                                      pr_head=head or record.get("sha"))

    def qa_profile(self):
        busy = {self.run.get("worker"), self.run.get("reviewer"), *self.taken} - {None}
        return self.choose_qa(busy)

    def brief_file(self):
        return kanban_run.brief_file(self.role)

    def stamp(self):
        """The fields that tell who made the step: the role's name (`doctor` lists the open steps without it)."""
        return {"role": self.role.name}

    def head_fields(self, head):
        """The fields of the QA's metadata that name the head it checked."""
        return f'"head": "{head}", "sha": "{head}", '

    def brief(self, head, stage, answer):
        where = {"before": "before the merge: the head is only on its branch", "after": "after the merge into the target",
                 "pre-retirement": "on the batch head, before the old paths are removed"}[stage]
        report_identity = (f'"stage": "{stage}", "allocationId": '
                           f'{json.dumps((answer.get("allocation") or {}).get("id"))}, ' if self.retain else "")
        return "\n".join([
            f"You are the QA of {self.run['ref']} «{self.run['title']}»: follow {self.brief_file()}, "
            "its section \"On the Hermes Kanban board\" included. You are neither its author nor its reviewer; "
            "you change no code and merge nothing.",
            "", f"Check the head `{head}` ({where}). The worktree {self.workspace} is on it; if `git rev-parse HEAD` "
                "there is another SHA, stop and report `fail` with that fact.",
            *([f"Allocation (the only server resources you may use): {json.dumps(answer, ensure_ascii=False)}"] if answer else []),
            *([f"Card: {self.link}"] if self.link else []),
            "", "## The scenario and the criterion of success (from the card)", "", self.scenario.strip(), "",
            "## How to finish",
            "Walk the scenario step by step and judge it by the criterion. End with `kanban_complete`, a summary of what you "
            f"saw and `metadata={{\"verdict\": \"pass\" | \"fail\", {self.head_fields(head)}{report_identity}"
            "\"evidence\": [<what you saw, "
            "step by step, with paths of screenshots or logs>]}`. A `pass` needs evidence for every step; a doubt is a "
            "`fail`. The orchestrator decides what follows.",
        ])

    def start(self, head, stage):
        profile = self.qa_profile()
        record = {"sha": head, "stage": stage, "profile": profile, **self.stamp()}
        self.run["qa"] = record        # the lease is written on it before the request goes out
        try:
            offer = self.allocate(record, head, stage)
        except QaError:
            if "lease" not in record:  # a refusal leaves nothing to find again
                self.run.pop("qa", None)
                self.save(self.run)
            raise
        self.adopt(record, offer)
        return self.launch(record, head, stage)

    def adopt(self, record, offer):
        """The brief and the checkpoint read the lease from the step's own fields."""
        if offer:
            lease = record["lease"]
            record.update(allocation=lease["lease_id"], idempotency_key=lease["idempotency_key"],
                          lease_until=lease["lease_until"],
                          answer={"allocation": offer.get("allocation") or {"id": offer["id"]},
                                  "resources": offer.get("resources", [])})
            self.run["qa"] = record
            self.save(self.run)

    def launch(self, record, head, stage):
        """Creates the QA's task for a step that holds its lease (or needs none)."""
        allocation = record.get("allocation")
        try:
            created = json.loads(self.kanban(
                "create", f"{self.run['ref']} check {stage} {head[:9]}", "--body",
                self.brief(head, stage, record.get("answer") or {}),
                "--assignee", record["profile"], "--workspace", f"dir:{self.workspace}", "--completion-contract", "local-only",
                "--max-runtime", "2h", "--idempotency-key", f"harness:{self.run['id']}:qa:{stage}:{head}:{allocation or '-'}",
                "--json"))
        except Exception as error:
            try:
                self.close(record)
            except QaError as left:
                raise QaError(f"{error}; {left}") from error
            if allocation:        # the closed lease is an attempt: the next allocate has its own key
                self.run.setdefault("qa_history", []).append({**record, "voided": f"the QA's task was not created: {error}"})
                self.run.pop("qa", None)
                self.save(self.run)
            raise
        record["task"] = created["id"]
        self.run["qa"] = record
        kanban_run.begin_attempt(self.run, "qa", created["id"])       # the QA's task is an attempt, and the step
        self.save(self.run)
        return record

    def recover(self, record, head, stage):
        """A step that holds a lease and no task: the run stopped between the two. The port decides on the stand's
        word: an unanswered request is repeated under its key, an active lease is used again (nothing is allocated
        twice), a gone one is released and replaced under a new key, an unreadable one is neither."""
        try:
            action, offer = self.leases.recover(record, self.run_of(stage), head, self.resources)
        except stand_leases.ReleaseOpen as error:
            raise (CleanupBlocked if error.outcome == "blocked" else AllocationOpen)(str(error)) from error
        except stand_port.StandError as error:
            raise QaError(str(error)) from error
        if action == "reuse":
            self.adopt(record, offer)
            self.launch(record, head, stage)
            return
        record["closed"] = True
        self.run.setdefault("qa_history", []).append({**record, "voided": "the lease was gone after a restart"})
        self.run.pop("qa", None)
        self.save(self.run)
        self.start(head, stage)

    # -- one pass

    def void(self, record, why):
        if not self.retain:
            self.close(record)
        self.run.setdefault("qa_history", []).append({**record, "voided": why})
        self.run.pop("qa", None)
        self.settle(record, "failed", why)
        kanban_run.set_step(self.run, "merge_wait", "a new check of the head")     # not the QA that has ended
        self.save(self.run)

    def __call__(self, head, stage):
        record = self.run.get("qa")
        if record:
            self.upgrade(record)
        if record and (record["sha"], record["stage"]) != (head, stage):
            self.void(record, f"superseded by {stage} {head[:9]}")
            record = None
        if record is not None and not record.get("task"):
            if record.get("lease"):
                self.recover(record, head, stage)
                return None
            self.run.pop("qa", None)
            record = None
        if record is None:
            self.start(head, stage)
            return None
        if record.get("verdict"):
            if record["verdict"]["sha"] != head:    # a result for another head is returned once (the caller refuses it)
                self.void(record, f"the QA reported {record['verdict']['sha'][:9]}, not {head[:9]}")
                self.start(head, stage)             # and is never kept: a new step for this head
                return None
            if self.retain and record.get("allocation") and not record.get("closed"):
                try:
                    alive = self.beat(record)
                except stand_port.StandError as error:
                    raise (QaError if error.kind == "unreachable" else AllocationOpen)(
                        f"the retained allocation heartbeat was refused ({error})") from error
                if not alive:
                    record["expired"] = True
                    self.save(self.run)
                    if record["verdict"]["outcome"] == "pass":
                        self.close(record)
                        self.void(record, "the retained allocation expired before acceptance")
                        raise LeaseLost(f"allocation {record['allocation']} expired")
            return Verdict(**record["verdict"])
        shown = self.board_task(record["task"])
        finished = shown["task"]["status"] in ("done", "archived")      # an archived task is an end with no verdict
        if record.get("allocation") and not record.get("closed"):
            # a result is taken only on a heartbeat the server answered: a DELETE that succeeds does not show the lease
            # was alive (the server deletes an expired Allocation of the user too). Once the QA is done, a heartbeat
            # that fails is a state that clears by itself (the next pass asks again), not a result and not an owner's matter
            try:
                alive = self.beat(record)
            except (stand_port.StandError, QaError) as error:
                if finished:
                    raise AllocationOpen(f"the lease of allocation {record['allocation']} is not confirmed, the result "
                                         f"is not taken: {error}") from error
                if isinstance(error, QaError):
                    raise
                raise QaError(f"the heartbeat of allocation {record['allocation']} was refused ({error})") from error
            if not alive:
                self.close(record)                  # a lost lease is not a cleaned one, even for a retained step
                self.void(record, "the lease ran out")
                raise LeaseLost(f"allocation {record['allocation']} of the check of {head[:9]} is gone from the server")
        if not finished:
            return None
        runs = [r for r in shown.get("runs", []) if r.get("outcome") == "completed"]
        meta = (runs[-1].get("metadata") if runs else None) or {}
        if meta.get("verdict") not in ("pass", "fail"):
            if not self.retain:
                self.close(record)
            self.save(self.run)
            raise QaError(f"the QA's task {record['task']} ended without a verdict (`pass` or `fail`): a missing "
                             "result is never a pass")
        if self.retain and (not record.get("allocation") or meta.get("allocationId") != record["allocation"]
                            or meta.get("stage") != stage):
            raise QaError(f"the QA's task {record['task']} did not report the assigned stage and Allocation")
        evidence = evidence_text(meta.get("evidence")).strip()      # a pass stands on the QA's evidence only
        if meta["verdict"] == "pass" and not evidence:
            if not self.retain:
                self.close(record)
            self.save(self.run)
            raise QaError(f"the QA's task {record['task']} passed the check without any evidence: a pass with "
                             "nothing seen is never a pass")
        if not self.retain:
            self.close(record)
        record["verdict"] = {"sha": str(meta.get("sha") or ""), "stage": stage, "outcome": meta["verdict"],
                             "evidence": evidence or (runs[-1].get("summary") or "").strip() or "no evidence given"}
        self.settle(record, "done" if meta["verdict"] == "pass" else "changes", meta["verdict"], head)
        if meta["verdict"] != "pass":
            kanban_run.set_step(self.run, "verify", "the fix and a new check")
        elif stage == "before":
            kanban_run.set_step(self.run, "merging", "the merge of the checked head")
        else:
            kanban_run.set_step(self.run, "merge_wait", "the end of the run")
        self.save(self.run)
        return Verdict(**record["verdict"])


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
