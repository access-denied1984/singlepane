"""Shell hook `pre_tool_call` for `kanban_request_changes`: the review round limit, held by code.

The role text alone did not hold the limit: a reviewer kept finding narrower cases in each round's new code, and
an agent's unblock sent a stopped task back to review. So a task gets one round of requested changes; a second
`kanban_request_changes` is refused and the reviewer is told to complete the task or block it with
`Review limit: ...`. That block wakes the orchestrator (`blocked_hook.py`), which decides each open finding:
accept as a known limitation, a separate card, or fix now. Fix now is one more round, granted by a task comment
starting with `Decision: one more round`; only one grant counts per task, so the limit is not reopened again and
again. GO (`kanban_complete`) is never refused.

A board that cannot be read lets the review go on: this hook must not stop work by its own failure.

Hook entry in each worker profile's config.yaml:
  hooks:
    pre_tool_call:
      - matcher: "^kanban_request_changes$"
        command: env PYTHONPATH=/home/user/agent-playbook/harness python3 -m agent_harness.review_cap
Stdlib only: it runs in a bare subprocess.
"""
import json
import subprocess
import sys

TOOL = "kanban_request_changes"
ROUNDS = 1                       # rounds of requested changes a task gets before the orchestrator decides
GRANT = "Decision: one more round"
MAX_GRANTS = 1
LIMIT_REASON = "Review limit:"


def task_of(payload):
    """The board task the call is about: the worker's own task, else the tool's `task_id` argument."""
    return ((payload.get("extra") or {}).get("kanban_task_id") or (payload.get("tool_input") or {}).get("task_id")
            or "")


def decide(payload, events, comments):
    """None to let the call through, or the hook's block answer."""
    task = task_of(payload)
    if payload.get("tool_name") != TOOL or not task:
        return None
    grants = sum(1 for c in comments if (c.get("body") or "").lstrip().startswith(GRANT))
    done = sum(1 for e in events if e.get("kind") == "changes_requested")
    if done < ROUNDS + min(grants, MAX_GRANTS):
        return None
    return {"action": "block", "message": (
        f"Review limit reached on task {task}: {done} round(s) of changes already. Do not request changes. "
        "If no finding is a `must` under roles/reviewer.md, complete the task (GO). Otherwise call kanban_block "
        f"with a reason that starts with \"{LIMIT_REASON}\" and lists each open finding in one line: file:line, "
        "the defect, and your recommendation (\"accept as a known limitation\", \"separate card\" or \"fix now\").")}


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
    answer = decide(payload, shown.get("events") or [], shown.get("comments") or [])
    return json.dumps(answer or {})


def main():
    print(respond(json.load(sys.stdin)))


if __name__ == "__main__":
    main()
