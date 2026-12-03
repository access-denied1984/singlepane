"""Shell hook `pre_tool_call` for `kanban_request_changes`: the review round limit, held by code.

The role text alone did not hold the limit: a reviewer kept finding narrower cases in each round's new code, and
an agent's unblock sent a stopped task back to review. So a task gets a number of rounds of requested changes (the
project's reviewer role `round_limit`, written into the task body by `limit_line`; one without it gets `ROUNDS`);
the next `kanban_request_changes` is refused and the reviewer is told to complete the task: GO when no finding is a
`must`, else a result `metadata.verdict = "escalate"` with its open findings. A board task is never blocked to reach
the orchestrator: singlepane wakes it from that completion (`kanban_run.deliver`, kind `review_limit`), applies its
decision per finding (`singlepane kanban decide`): fix now is a new worker task, an accepted or separate-card finding
goes on to the PR Notes. GO (`kanban_complete`) is never refused.

A board that cannot be read lets the review go on: this hook must not stop work by its own failure.

Hook entry in each worker profile's config.yaml:
  hooks:
    pre_tool_call:
      - matcher: "^kanban_request_changes$"
        command: python3 -m singlepane.core.review_cap
Stdlib only: it runs in a bare subprocess.
"""
import json
import re
import subprocess
import sys

TOOL = "kanban_request_changes"
ROUNDS = 1                       # rounds of requested changes a task gets when its body names no limit
LIMIT_MARK = "Review round limit:"
ESCALATE = "escalate"            # settings/roles.py ESCALATE: the reviewer's result at the limit


def limit_line(rounds):
    """The line of a task body that sets the task's round limit (what `limit_in` reads)."""
    return (f"{LIMIT_MARK} {rounds} (rounds of requested changes before the reviewer completes the task with "
            f"metadata.verdict \"{ESCALATE}\" and its open findings; the task is never blocked for it).")


def limit_in(body):
    found = re.search(re.escape(LIMIT_MARK) + r"\s*(\d+)", body or "")
    return int(found.group(1)) if found and int(found.group(1)) > 0 else ROUNDS


def task_of(payload):
    """The board task the call is about: the worker's own task, else the tool's `task_id` argument."""
    return ((payload.get("extra") or {}).get("kanban_task_id") or (payload.get("tool_input") or {}).get("task_id")
            or "")


def decide(payload, events, body=""):
    """None to let the call through, or the hook's block answer. `body`: the board task's body."""
    task = task_of(payload)
    if payload.get("tool_name") != TOOL or not task:
        return None
    done = sum(1 for e in events if e.get("kind") == "changes_requested")
    if done < limit_in(body):
        return None
    return {"action": "block", "message": (
        f"Review limit reached on task {task}: {done} round(s) of changes already. Do not request changes. "
        "If no finding is a `must` under roles/reviewer.md, complete the task (GO). Otherwise call kanban_complete "
        f"with metadata={{\"verdict\": \"{ESCALATE}\", \"findings\": [...]}} and a summary: one string per open "
        "finding in `findings`, each with file:line, the defect, and your recommendation (\"accept as a known "
        "limitation\", \"separate card\" or \"fix now\"). Do not block the task: the orchestrator is woken from "
        "that completion.")}


def board(task):
    done = subprocess.run(["hermes", "kanban", "show", task, "--json"], capture_output=True, text=True, timeout=30)
    if done.returncode:
        return None
    try:
        return json.loads(done.stdout)
    except ValueError:
        return None


def respond(payload, board=board):
    task = task_of(payload)
    if payload.get("tool_name") != TOOL or not task:
        return "{}"
    shown = board(task)
    if not shown:
        return "{}"
    answer = decide(payload, shown.get("events") or [], (shown.get("task") or {}).get("body") or "")
    return json.dumps(answer or {})


def main():
    print(respond(json.load(sys.stdin)))


if __name__ == "__main__":
    main()
