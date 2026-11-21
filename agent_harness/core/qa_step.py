"""The step `check`: a live check as a harness step, the same for every project. The harness knows no game, stand or
server by name; a card (an epic or a task) describes the scenario step by step and the criterion of success, and the
project's settings say who tests and where resources come from.

What one step is:

1. The harness asks the project's server for an Allocation for the time of the step (`POST <allocations>/allocations`),
   when the project has one; what the server hands back (an id, connection data) goes into the tester's brief.
2. The harness creates a board task for the tester: a profile that is neither the author nor the reviewer of the run or
   of any other run of its batch. The tester walks the scenario on the head named in the brief and ends with
   `kanban_complete(metadata={"verdict": "pass" | "fail", "sha": <head>, "evidence": [...]})`.
3. Every pass of the harness while the tester works is a heartbeat of the Allocation
   (`POST <allocations>/allocations/<id>/heartbeat`); a server that no longer knows it (its lease ran out) voids the step.
4. When the task is done, the Allocation is closed (`DELETE`) and the result is returned as a `Verdict` bound to the
   head the tester reported. The caller compares that head with the one it asked for; the decision is the caller's
   (the orchestrator's), the step only brings the result.

A step is kept in the run's state under `check`: one per (head, stage). Another head or stage voids it (its Allocation
is closed) and the next call starts a new one: an earlier result is never reused for another head.
"""
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

TTL = 1800            # seconds an Allocation lives without a heartbeat: longer than the pause between two passes


class CheckError(Exception):
    """The step cannot be made or answered: no tester, a server that refuses, a task that ended without a verdict."""


class LeaseLost(CheckError):
    """The server no longer knows the Allocation of the step: the step and its result are void."""


@dataclass(frozen=True)
class Verdict:
    sha: str            # the head the tester says it checked
    stage: str          # `before` the merge or `after` it
    outcome: str        # `pass` or `fail`
    evidence: str


def http_json(method, url, body=None, token=None, timeout=30):
    """`(status, parsed body or {})` of one call; a refusal is a status, an unreachable server a `CheckError`."""
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    request = urllib.request.Request(url, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            status, text = answer.status, answer.read().decode()
    except urllib.error.HTTPError as error:
        status, text = error.code, error.read().decode()
    except (urllib.error.URLError, OSError) as error:
        raise CheckError(f"{method} {url}: {error}") from error
    try:
        return status, (json.loads(text) if text.strip() else {})
    except ValueError:
        return status, {}


def evidence_text(value):
    if isinstance(value, (list, tuple)):
        return "\n".join(str(item) for item in value)
    return "" if value is None else str(value)


class BoardCheck:
    """`step(head, stage) -> Verdict | None`: `None` while the tester works (the step is started on the first call).
    Raises `LeaseLost` and `CheckError`. `taken`: profiles that wrote or reviewed any part of the work."""

    def __init__(self, project, state_dir, run, *, scenario, link=None, kanban=None, board_task=None, http=http_json,
                 save=None, taken=()):
        from . import kanban_run
        self.project, self.run, self.scenario, self.link = project, run, scenario, link
        self.kanban = kanban or kanban_run.kanban
        self.board_task = board_task or kanban_run.board_task
        self.http, self.taken = http, tuple(taken)
        self.save = save or (lambda s: kanban_run.save(state_dir, s))

    # -- the server

    def server(self, method, path, body=None):
        base = (self.project.allocations or "").rstrip("/")
        token = None
        if self.project.allocations_token_file:
            try:
                token = Path(self.project.allocations_token_file).read_text().strip()
            except OSError as error:
                raise CheckError(f"the allocation token cannot be read: {error}") from error
        return self.http(method, f"{base}{path}", body, token)

    def allocate(self, head, stage):
        status, answer = self.server("POST", "/allocations", {
            "holder": f"harness:{self.run['id']}", "sha": head, "stage": stage, "ttl": TTL})
        if status not in (200, 201) or not answer.get("id"):
            raise CheckError(f"the server gave no allocation ({status}): {json.dumps(answer, ensure_ascii=False)[:200]}")
        return answer

    def close(self, record):
        """Closes the Allocation of a step (once); a server that is gone is not a reason to keep the step."""
        if record.get("allocation") and not record.get("closed"):
            try:
                self.server("DELETE", f"/allocations/{record['allocation']}")
            except CheckError:
                pass
            record["closed"] = True

    # -- the tester

    def tester(self):
        profile = self.project.tester
        busy = {self.run.get("worker"), self.run.get("reviewer"), *self.taken} - {None}
        if not profile:
            raise CheckError(f"project {self.project.name} names no `tester` profile: the step `check` has nobody to run it")
        if profile in busy:
            raise CheckError(f"the tester {profile} wrote or reviewed this work: a tester is neither the author nor the "
                             "reviewer; name another `tester` profile")
        return profile

    def brief(self, head, stage, answer):
        where = {"before": "before the merge: the head is only on its branch", "after": "after the merge into the target"}[stage]
        return "\n".join([
            f"You are the tester of {self.run['ref']} «{self.run['title']}». You are neither its author nor its reviewer; "
            "you change no code and merge nothing.",
            "", f"Check the head `{head}` ({where}). The worktree {self.run['worktree']} is on it; if `git rev-parse HEAD` "
                "there is another SHA, stop and report `fail` with that fact.",
            *([f"Allocation (the only server resources you may use): {json.dumps(answer, ensure_ascii=False)}"] if answer else []),
            *([f"Card: {self.link}"] if self.link else []),
            "", "## The scenario and the criterion of success (from the card)", "", self.scenario.strip(), "",
            "## How to finish",
            "Walk the scenario step by step and judge it by the criterion. End with `kanban_complete`, a summary of what you "
            f"saw and `metadata={{\"verdict\": \"pass\" | \"fail\", \"sha\": \"{head}\", \"evidence\": [<what you saw, "
            "step by step, with paths of screenshots or logs>]}`. A `pass` needs evidence for every step; a doubt is a "
            "`fail`. The orchestrator decides what follows.",
        ])

    def start(self, head, stage):
        profile = self.tester()
        answer = self.allocate(head, stage) if self.project.allocations else {}
        record = {"sha": head, "stage": stage, **({"allocation": answer["id"]} if answer.get("id") else {})}
        try:
            created = json.loads(self.kanban(
                "create", f"{self.run['ref']} check {stage} {head[:9]}", "--body", self.brief(head, stage, answer),
                "--assignee", profile, "--workspace", f"dir:{self.run['worktree']}", "--completion-contract", "local-only",
                "--max-runtime", "2h", "--idempotency-key", f"harness:{self.run['id']}:check:{stage}:{head}:{answer.get('id', '-')}",
                "--json"))
        except Exception:
            self.close(record)
            raise
        record["task"] = created["id"]
        self.run["check"] = record
        self.save(self.run)
        return record

    # -- one pass

    def void(self, record, why):
        self.close(record)
        self.run.setdefault("check_history", []).append({**record, "voided": why})
        self.run.pop("check", None)
        self.save(self.run)

    def __call__(self, head, stage):
        record = self.run.get("check")
        if record and (record["sha"], record["stage"]) != (head, stage):
            self.void(record, f"superseded by {stage} {head[:9]}")
            record = None
        if record is None:
            self.start(head, stage)
            return None
        if record.get("verdict"):
            return Verdict(**record["verdict"])
        if record.get("allocation") and not record.get("closed"):
            status, _ = self.server("POST", f"/allocations/{record['allocation']}/heartbeat")
            if status in (404, 410):
                self.void(record, "the lease ran out")
                raise LeaseLost(f"allocation {record['allocation']} of the check of {head[:9]} is gone from the server")
            if status >= 400:
                raise CheckError(f"the heartbeat of allocation {record['allocation']} was refused ({status})")
        shown = self.board_task(record["task"])
        if shown["task"]["status"] != "done":
            return None
        runs = [r for r in shown.get("runs", []) if r.get("outcome") == "completed"]
        meta = (runs[-1].get("metadata") if runs else None) or {}
        self.close(record)
        if meta.get("verdict") not in ("pass", "fail"):
            self.save(self.run)
            raise CheckError(f"the tester's task {record['task']} ended without a verdict (`pass` or `fail`): a missing "
                             "result is never a pass")
        record["verdict"] = {"sha": str(meta.get("sha") or ""), "stage": stage, "outcome": meta["verdict"],
                             "evidence": evidence_text(meta.get("evidence")) or (runs[-1].get("summary") or "")}
        self.save(self.run)
        return Verdict(**record["verdict"])
