"""The step `qa`: a live check as a harness step, the same for every project. The harness knows no game, stand or
server by name; a card (an epic or a task) describes the scenario step by step and the criterion of success, and the
project's settings say where resources come from.

What one step is:

1. The harness asks the project's server for an Allocation for the time of the step (`POST <allocations>/allocations`:
   `schemaVersion`, `purpose`, `externalRef`, the project's `allocation_policy`, `allocation_scope` and
   `allocation_resources` as `initialResources`, with an `Idempotency-Key` header), when the project
   has one; what the server hands back (`{allocation: {id, ...}, resources}`) goes into the QA's brief.
2. The harness creates a board task for the role `qa` (roles/qa.md), run by an open pool's profile chosen like the
   reviewer's (`assign.pick_qa`), one that is neither the author nor the reviewer of the run or of its batch when another is open. The QA walks the scenario on the head named in the brief and ends with
   `kanban_complete(metadata={"verdict": "pass" | "fail", "sha": <head>, "evidence": [...]})`.
3. Every pass of the harness while the QA works is a heartbeat of the Allocation
   (`POST <allocations>/allocations/<id>/heartbeat` with `{}`); a server that no longer knows it (its lease ran out) voids the step.
4. When the task is done, the Allocation is closed (`DELETE`; a refusal or a dead server keeps the step open and the
   next pass deletes again, and no result is taken before) and the result is returned as a `Verdict` bound to the
   head the QA reported. A `pass` with no `evidence` in the QA's metadata is no result at all (a summary does not stand in for it). The caller compares that head with the one it asked for; the decision is the caller's
   (the orchestrator's), the step only brings the result.

A step is kept in the run's state under `check`: one per (head, stage). Another head or stage voids it (its Allocation
is closed) and the next call starts a new one: an earlier result is never reused for another head.
"""
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ..settings import config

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


def http_json(method, url, body=None, token=None, headers=None, timeout=30):
    """`(status, parsed body or {})` of one call; a refusal is a status, an unreachable server a `QaError`."""
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {}),
               **(headers or {})}
    request = urllib.request.Request(url, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            status, text = answer.status, answer.read().decode()
    except urllib.error.HTTPError as error:
        status, text = error.code, error.read().decode()
    except (urllib.error.URLError, OSError) as error:
        raise QaError(f"{method} {url}: {error}") from error
    try:
        return status, (json.loads(text) if text.strip() else {})
    except ValueError:
        return status, {}


def evidence_text(value):
    if isinstance(value, (list, tuple)):
        return "\n".join(str(item) for item in value)
    return "" if value is None else str(value)


class BoardQa:
    """`step(head, stage) -> Verdict | None`: `None` while the QA works (the step is started on the first call).
    Raises `LeaseLost` and `QaError`. `taken`: profiles that wrote or reviewed any part of the work. `qa(taken)`:
    the profile (an account) that runs the role `qa` for it; a `QaError` when no pool is open."""

    def __init__(self, project, state_dir, run, *, scenario, qa, link=None, kanban=None, board_task=None,
                 http=http_json, save=None, taken=(), workspace=None, retain=False):
        from . import kanban_run
        self.project, self.run, self.scenario, self.link = project, run, scenario, link
        self.kanban = kanban or kanban_run.kanban
        self.board_task = board_task or kanban_run.board_task
        self.http, self.taken, self.choose_qa = http, tuple(taken), qa
        self.workspace, self.retain = workspace or run["worktree"], retain
        self.save = save or (lambda s: kanban_run.write(state_dir, s))

    # -- the server

    def server(self, method, path, body=None, headers=None):
        base = (self.project.allocations or "").rstrip("/")
        token = None
        if self.project.allocations_token_file:
            try:
                token = Path(self.project.allocations_token_file).read_text().strip()
            except OSError as error:
                raise QaError(f"the allocation token cannot be read: {error}") from error
        return self.http(method, f"{base}{path}", body, token, headers)

    def attempt(self, head, stage):
        """The number of earlier attempts of this (head, stage) that were voided: the Idempotency-Key of a create is
        stable for every repeat of one create (a crash before the record was saved asks for the same Allocation) and
        new after a void, since the server hands back the earlier Allocation, expired or closed, for a key it knows."""
        return sum(1 for old in self.run.get("qa_history", [])
                   if (old.get("sha"), old.get("stage")) == (head, stage) and old.get("allocation"))

    def allocate(self, head, stage):
        """`POST /allocations` as acme's contract has it (`createAllocationSchema`, strict): the answer is
        `{allocation: {id, ...}, resources: [...]}`; the policy, the scope and the resources (`initialResources`: what's
        handed out) are the project's settings. The server refuses a create without an `Idempotency-Key`; the key is the
        step's own (run, stage, head, attempt): a repeat of one create is the same request, a new attempt after a void
        is another, and an empty `initialResources` would be an Allocation with nothing in it."""
        policy, scope = self.project.allocation_policy, self.project.allocation_scope
        resources = list(self.project.allocation_resources or [])
        if not policy or not scope or not resources:
            raise QaError(f"project {self.project.name} has a server for the step but no `allocation_policy`, "
                             "`allocation_scope` or `allocation_resources`: the server's create request needs all three")
        status, answer = self.server("POST", "/allocations", {
            "schemaVersion": 1, "purpose": f"check {self.run['ref']} {stage} {head[:9]}",
            "externalRef": {"namespace": "agent-harness", "key": f"{self.run['id']}:{stage}:{head}"},
            "policyId": policy, "requestedScope": scope, "initialResources": resources},
            {"Idempotency-Key": f"harness:{self.run['id']}:{stage}:{head}:{self.attempt(head, stage)}"})
        found = answer.get("allocation") if isinstance(answer, dict) else None
        if status not in (200, 201) or not isinstance(found, dict) or not found.get("id"):
            raise QaError(f"the server gave no allocation ({status}): {json.dumps(answer, ensure_ascii=False)[:300]}")
        return answer

    def close(self, record):
        """Closes the Allocation of a step (once). Only the server's word counts: `closed` is written after a 2xx or a
        404/410 (it is gone already); a refusal or a server that cannot be reached is a `QaError` and the step stays
        open, so the next pass deletes it again."""
        if record.get("allocation") and not record.get("closed"):
            try:
                status, _ = self.server("DELETE", f"/allocations/{record['allocation']}")
            except QaError as error:
                raise AllocationOpen(f"allocation {record['allocation']} is not closed: {error}") from error
            if status >= 400 and status not in (404, 410):
                raise AllocationOpen(f"allocation {record['allocation']} is not closed: DELETE was refused ({status})")
            record["closed"] = True
            self.save(self.run)

    def finalize(self, record):
        allocation = record.get("allocation")
        if not allocation or record.get("cleanup_verified"):
            return
        path = f"/allocations/{allocation}"
        status, answer = self.server("GET", path)
        if status in (401, 403, 404, 410):
            raise CleanupBlocked(f"allocation {allocation}: no authoritative cleanup evidence ({status})")
        if status != 200 or not isinstance(answer, dict) or not isinstance(answer.get("allocation"), dict):
            raise AllocationOpen(f"allocation {allocation}: cleanup readback unavailable ({status})")
        state = answer["allocation"]
        if state.get("id") != allocation:
            raise AllocationOpen(f"allocation {allocation}: cleanup readback names another allocation")
        if state.get("state") == "active":
            status, _ = self.server("DELETE", path)
            if not 200 <= status < 300:
                raise AllocationOpen(f"allocation {allocation}: cleanup request refused ({status})")
            status, answer = self.server("GET", path)
            if status in (401, 403, 404, 410):
                raise CleanupBlocked(f"allocation {allocation}: no authoritative cleanup evidence ({status})")
            state = (answer.get("allocation") or {}) if status == 200 and isinstance(answer, dict) else {}
        if isinstance(state, dict) and state.get("state") in ("cleanup_blocked", "expired"):
            raise CleanupBlocked(f"allocation {allocation}: cleanup could not be proved ({state['state']})")
        if (not isinstance(state, dict) or state.get("id") != allocation or state.get("state") != "closed"
                or state.get("pendingOperationIds") != [] or state.get("cleanupBlockers") != []):
            label = state.get("state", "unknown") if isinstance(state, dict) else "unknown"
            raise AllocationOpen(f"allocation {allocation}: cleanup has not settled ({label})")
        record["closed"] = record["cleanup_verified"] = True
        self.save(self.run)

    # -- the QA

    def settle(self, record, state, outcome, head=None):
        """The attempt of the QA's task ends with `state` (in the record, the caller stores it)."""
        from . import kanban_run
        if record.get("task"):
            kanban_run.settle_attempt(self.run, role="qa", board_task=record["task"], state=state, outcome=outcome,
                                      pr_head=head or record.get("sha"))

    def qa_profile(self):
        busy = {self.run.get("worker"), self.run.get("reviewer"), *self.taken} - {None}
        return self.choose_qa(busy)

    def brief(self, head, stage, answer):
        from . import kanban_run
        where = {"before": "before the merge: the head is only on its branch", "after": "after the merge into the target",
                 "pre-retirement": "on the batch head, before the old paths are removed"}[stage]
        report_identity = (f'"stage": "{stage}", "allocationId": '
                           f'{json.dumps((answer.get("allocation") or {}).get("id"))}, ' if self.retain else "")
        return "\n".join([
            f"You are the QA of {self.run['ref']} «{self.run['title']}»: follow {config.config_repo() / 'roles' / 'qa.md'}, "
            "its section \"On the Hermes Kanban board\" included. You are neither its author nor its reviewer; "
            "you change no code and merge nothing.",
            "", f"Check the head `{head}` ({where}). The worktree {self.workspace} is on it; if `git rev-parse HEAD` "
                "there is another SHA, stop and report `fail` with that fact.",
            *([f"Allocation (the only server resources you may use): {json.dumps(answer, ensure_ascii=False)}"] if answer else []),
            *([f"Card: {self.link}"] if self.link else []),
            "", "## The scenario and the criterion of success (from the card)", "", self.scenario.strip(), "",
            "## How to finish",
            "Walk the scenario step by step and judge it by the criterion. End with `kanban_complete`, a summary of what you "
            f"saw and `metadata={{\"verdict\": \"pass\" | \"fail\", \"sha\": \"{head}\", {report_identity}"
            "\"evidence\": [<what you saw, "
            "step by step, with paths of screenshots or logs>]}`. A `pass` needs evidence for every step; a doubt is a "
            "`fail`. The orchestrator decides what follows.",
        ])

    def start(self, head, stage):
        profile = self.qa_profile()
        answer = self.allocate(head, stage) if self.project.allocations else {}
        allocation = (answer.get("allocation") or {}).get("id")
        record = {"sha": head, "stage": stage, "profile": profile, **({"allocation": allocation} if allocation else {})}
        try:
            created = json.loads(self.kanban(
                "create", f"{self.run['ref']} check {stage} {head[:9]}", "--body", self.brief(head, stage, answer),
                "--assignee", profile, "--workspace", f"dir:{self.workspace}", "--completion-contract", "local-only",
                "--max-runtime", "2h", "--idempotency-key", f"harness:{self.run['id']}:qa:{stage}:{head}:{allocation or '-'}",
                "--json"))
        except Exception as error:
            try:
                self.close(record)
            except QaError as left:
                raise QaError(f"{error}; {left}") from error
            if record.get("allocation"):        # the closed Allocation is an attempt: the next create has its own key
                self.run.setdefault("qa_history", []).append({**record, "voided": f"the QA's task was not created: {error}"})
                self.save(self.run)
            raise
        record["task"] = created["id"]
        self.run["qa"] = record
        from . import kanban_run
        kanban_run.begin_attempt(self.run, "qa", created["id"])       # the QA's task is an attempt, and the step
        self.save(self.run)
        return record

    # -- one pass

    def void(self, record, why):
        if not self.retain:
            self.close(record)
        self.run.setdefault("qa_history", []).append({**record, "voided": why})
        self.run.pop("qa", None)
        self.settle(record, "failed", why)
        from . import kanban_run
        kanban_run.set_step(self.run, "merge_wait", "a new check of the head")     # not the QA that has ended
        self.save(self.run)

    def __call__(self, head, stage):
        record = self.run.get("qa")
        if record and (record["sha"], record["stage"]) != (head, stage):
            self.void(record, f"superseded by {stage} {head[:9]}")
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
                status, _ = self.server("POST", f"/allocations/{record['allocation']}/heartbeat", {})
                if status in (404, 410):
                    record["expired"] = True
                    self.save(self.run)
                    if record["verdict"]["outcome"] == "pass":
                        self.void(record, "the retained allocation expired before acceptance")
                        raise LeaseLost(f"allocation {record['allocation']} expired")
                elif status >= 400:
                    raise AllocationOpen(f"the retained allocation heartbeat was refused ({status})")
            return Verdict(**record["verdict"])
        shown = self.board_task(record["task"])
        finished = shown["task"]["status"] == "done"
        if record.get("allocation") and not record.get("closed"):
            # a result is taken only on a heartbeat the server answered: a DELETE that succeeds does not show the lease
            # was alive (the server deletes an expired Allocation of the user too). Once the QA is done, a heartbeat
            # that fails is a state that clears by itself (the next pass asks again), not a result and not an owner's matter
            try:
                status, _ = self.server("POST", f"/allocations/{record['allocation']}/heartbeat", {})
            except QaError as error:
                if finished:
                    raise AllocationOpen(f"the lease of allocation {record['allocation']} is not confirmed, the result "
                                         f"is not taken: {error}") from error
                raise
            if status in (404, 410):
                record["closed"] = True             # the server dropped it: nothing is left to delete
                self.void(record, "the lease ran out")
                raise LeaseLost(f"allocation {record['allocation']} of the check of {head[:9]} is gone from the server")
            if status >= 400:
                refused = f"the heartbeat of allocation {record['allocation']} was refused ({status})"
                raise AllocationOpen(f"{refused}: the result is not taken") if finished else QaError(refused)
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
        from . import kanban_run
        if meta["verdict"] != "pass":
            kanban_run.set_step(self.run, "verify", "the fix and a new check")
        elif stage == "before":
            kanban_run.set_step(self.run, "merging", "the merge of the checked head")
        else:
            kanban_run.set_step(self.run, "merge_wait", "the end of the run")
        self.save(self.run)
        return Verdict(**record["verdict"])
