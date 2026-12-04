import hashlib
import json
import subprocess

from . import kanban_run, qa_step, group_delivery

STAGE = "pre-retirement"


def scenario_digest(scenario):
    return hashlib.sha256(scenario.encode()).hexdigest()


def valid_proof(proof, number, branch, head, scenario):
    return bool(proof and proof.get("member") == number and proof.get("branch") == branch
                and proof.get("sha") == head and proof.get("stage") == STAGE
                and proof.get("scenarioDigest") == scenario_digest(scenario) and proof.get("verdict") == "pass"
                and proof.get("allocationId") and proof.get("evidenceRef"))


def retirement_review(shown, reviewer, base, head):
    runs = [run for run in shown.get("runs", []) if run.get("outcome") == "completed"]
    if not runs or runs[-1].get("profile") != reviewer:
        return False
    report = (runs[-1].get("metadata") or {}).get("retirement")
    return bool(isinstance(report, dict) and report.get("base") == base and report.get("head") == head
                and report.get("replacementUnchanged") is True)


def reader(project, *, read_board=None):
    read_board = read_board or kanban_run.board_task

    def accepted(number, branch, scenario, *, head=None):
        try:
            state_dir = group_delivery.common_dir(project.repo) / "harness"
            run = kanban_run.load(state_dir, f"{project.key}-{number}", project)
            proof = run.get("checkpoint_proof")
            head = head or group_delivery.ref_of(project.repo, branch)
            if not valid_proof(proof, number, branch, head, scenario):
                return False
            record = run.get("qa") or {}
            if (record.get("sha"), record.get("stage"), record.get("allocation"), record.get("task")) != (
                    head, STAGE, proof["allocationId"], proof["evidenceRef"]):
                return False
            shown = read_board(proof["evidenceRef"])
            runs = [r for r in shown.get("runs", []) if r.get("outcome") == "completed"]
            metadata = (runs[-1].get("metadata") if runs else None) or {}
            return (shown["task"].get("id") == proof["evidenceRef"] and shown["task"]["status"] == "done"
                    and metadata.get("verdict") == "pass" and metadata.get("sha") == head
                    and metadata.get("stage") == STAGE and metadata.get("allocationId") == proof["allocationId"]
                    and bool(qa_step.evidence_text(metadata.get("evidence")).strip()))
        except (kanban_run.KanbanError, subprocess.CalledProcessError, OSError, ValueError, KeyError):
            return False

    return accepted
