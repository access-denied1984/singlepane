"""Shell hook for the worker event `kanban_task_blocked`: react to a blocked board task at once, with no timer.

Hermes runs it in the worker's profile and pipes the event JSON to stdin. Every block wakes the orchestrator through
the gateway's webhook route `kanban-blocked`, with a kind: `question` (a first block) or `repeat` (the same block
again: the orchestrator must not unblock it a second time; it decides itself or asks the owner one question in his
language). A repeat wakes it once per recurrence count. The review limit is not a block: the reviewer completes its
task with `verdict = escalate` (`review_cap.py`) and `wake_review_limit` wakes the orchestrator from that completion
with the kind `review_limit`. The hook itself never sends text to the owner, and a
block the owner made (`Stopped by the owner`) wakes nobody. Stdlib only: it runs in a bare subprocess.

Hook entry in each worker profile's config.yaml:
  hooks:
    kanban_task_blocked:
      - command: python3 -m singlepane.core.blocked_hook
"""
import hashlib
import hmac
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

from . import workers

EVENT = "kanban_task_blocked"
ROUTE = "kanban-blocked"
URL = f"http://127.0.0.1:8644/webhooks/{ROUTE}"
OWNER_MADE = "Stopped by the owner"
DEFAULT_HOME = Path.home() / ".hermes"   # the route and its secret live in the default profile, not the worker's
STATE = DEFAULT_HOME / "harness-blocked"
REAP_LOG = DEFAULT_HOME / "logs" / "harness-reap.log"
HOOK_GRACE = float(os.environ.get("HARNESS_HOOK_GRACE", "5.0"))
HOOK_KILL_WAIT = float(os.environ.get("HARNESS_HOOK_KILL_WAIT", "5.0"))   # the hook runs with no project and no machine file
REPEAT_LIMIT = 2                          # the board's own BLOCK_RECURRENCE_LIMIT


def last_block(events):
    return next((e["payload"] for e in reversed(events) if e.get("kind") in ("blocked", "block_loop_detected")), {})


def decide(payload, events, notified):
    """What to do for one hook payload: {"do": "wake", "body"} | {"do": "owner", "text", "recurrences"} | {"do": "none"}."""
    extra = payload.get("extra") or {}
    task = extra.get("task_id")
    if payload.get("hook_event_name") != EVENT or not task:
        return {"do": "none"}
    reason = extra.get("reason") or ""
    if reason.startswith(OWNER_MADE):
        return {"do": "none"}
    recurrences = last_block(events).get("recurrences") or 1
    kind = "question"
    if recurrences >= REPEAT_LIMIT:
        if recurrences <= notified:
            return {"do": "none"}
        kind = "repeat"
    body = {"event_type": EVENT, "profile": payload.get("profile"),
            "extra": {"task_id": task, "kind": kind, "reason": reason, "assignee": extra.get("assignee"),
                      "run_id": extra.get("run_id")}}
    return {"do": "wake", "body": body, "recurrences": recurrences}


def signed_headers(body, secret):
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-Hub-Signature-256": f"sha256={digest}"}


def notified(state, task):
    try:
        return int(json.loads((state / f"{task}.json").read_text())["recurrences"])
    except (OSError, ValueError, KeyError):
        return 0


def remember(state, task, recurrences):
    state.mkdir(parents=True, exist_ok=True)
    (state / f"{task}.json").write_text(json.dumps({"recurrences": recurrences}))


def route_secret():
    routes = json.loads((DEFAULT_HOME / "webhook_subscriptions.json").read_text())
    return routes[ROUTE]["secret"]


def board_show(task):
    done = subprocess.run(["hermes", "kanban", "show", task, "--json"], capture_output=True, text=True, timeout=30)
    return json.loads(done.stdout) if done.returncode == 0 else {}


def board_events(task):
    return board_show(task).get("events", [])


def end_workers(task, shown, say=lambda line: print(line, file=sys.stderr)):
    """A blocked task keeps no worker: ends the worker processes of its latest run with their children, the fast path
    of `workers.reconcile`. A worker that blocked itself is this hook's own parent: it is not signalled here but left
    to exit by itself, and a detached `reap` ends it after `HOOK_GRACE` if it does not. Returns the pids not known
    to be gone."""
    bound = workers.task_pids(shown)          # the run and the processes that blocked: what the reap may end later
    run = workers.latest_run(shown)
    left = workers.end_task(shown, task, say, HOOK_GRACE, HOOK_KILL_WAIT)
    if left:
        spawn_reap(task, run["id"], bound)
    return left


def spawn_reap(task, run_id, bound):
    """Starts `reap` in its own session, so it outlives the worker whose tree this hook runs in; it is bound to the
    run and to the verified processes (pid, start token) of the block."""
    log = REAP_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a") as out:
        subprocess.Popen([sys.executable, "-m", "singlepane.core.blocked_hook", "reap", task, str(run_id),
                         json.dumps(bound)],
                         stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)


def reap(task, run_id, bound):
    """`python -m singlepane.core.blocked_hook reap <task> <run id> <[[pid, token]...]>`: ends what is left of the
    blocked run's worker, and only of that run."""
    wait = float(os.environ.get("HARNESS_REAP_GRACE", HOOK_GRACE))
    left = workers.reap(lambda *args: board_show(args[1]), task, lambda line: print(line, flush=True), wait, HOOK_GRACE, HOOK_KILL_WAIT,
                        int(run_id), [tuple(item) for item in json.loads(bound)])
    return 1 if left else 0


def post_wake(body):
    data = json.dumps(body).encode()
    request = urllib.request.Request(URL, data, signed_headers(data, route_secret()), method="POST")
    urllib.request.urlopen(request, timeout=10).read()


def wake_owner_threads(run):
    """A fix run that left threads to the owner raises no board block, so no hook fires: the sweep wakes the
    orchestrator through the same route, kind `owner_threads` (it decides them or asks the owner on the corkboard)."""
    post_wake({"event_type": EVENT, "profile": run.get("worker"),
               "extra": {"task_id": run["tasks"][-1], "kind": "owner_threads",
                         "reason": f"Fix run {run['id']} of PR #{run['pr_number']} left threads for the owner",
                         "assignee": run.get("worker"), "run_id": run["id"]}})


def review_limit_reason(run, findings):
    """The text the orchestrator is woken with. It stands alone: the instructions an orchestrator already has for a
    `review_limit` may still describe the old block (unblock, one more round), so this says what is true now."""
    listed = "\n".join(f"{number}. {finding}" for number, finding in enumerate(findings, 1))
    return (f"Review limit on run {run['id']}: the reviewer completed board task {run['tasks'][-1]} with "
            f"`verdict = escalate`. The task is done, not blocked: do not unblock, do not complete and do not triage "
            f"it, and do not give a round by comment; nothing on the board carries your decision. This replaces any "
            f"older instruction for this kind. Decide each open finding against the card and the reviewer role "
            f"(fix now: a real defect in the card's Scope; accepted: a known limitation; separate: a need outside "
            f"the card):\n{listed}\nThen run once `singlepane kanban decide {run['id']} --fix N --accepted N "
            f"--separate N` (comma-separated finding numbers, every finding in exactly one list). Fix now starts a "
            f"new worker task, the others go to the PR Notes and the delivery goes on.")


def wake_review_limit(run, findings):
    """The reviewer completed the run's last task with `verdict = escalate`: wakes the orchestrator through the same
    route, kind `review_limit`, with the open findings; it answers with `singlepane kanban decide`. The task stays
    done: nothing is blocked, unblocked or reopened."""
    post_wake({"event_type": EVENT, "profile": run["reviewer"],
               "extra": {"task_id": run["tasks"][-1], "kind": "review_limit",
                         "reason": review_limit_reason(run, findings),
                         "findings": list(findings), "assignee": run["reviewer"], "run_id": run["id"]}})


def wake_stopped(run, reason):
    post_wake({"event_type": EVENT, "profile": run["worker"],
               "extra": {"task_id": run["tasks"][-1], "kind": "run_stopped", "reason": reason,
                         "assignee": run["worker"], "run_id": run["id"]}})


def main():
    payload = json.load(sys.stdin)
    task = (payload.get("extra") or {}).get("task_id")
    shown = board_show(task) if task and payload.get("hook_event_name") == EVENT else {}
    action = decide(payload, shown.get("events", []), notified(STATE, task) if task else 0)
    if shown:
        end_workers(task, shown)
    if action["do"] == "wake":
        post_wake(action["body"])
        if action["body"]["extra"]["kind"] == "repeat":
            remember(STATE, task, action["recurrences"])
    print("{}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["reap"]:
        sys.exit(reap(*sys.argv[2:5]))
    main()
