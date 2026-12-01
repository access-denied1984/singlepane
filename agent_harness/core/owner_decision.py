"""Shell hook `on_kanban_dispatch_tick` (default profile, the gateway's own dispatcher loop, about once a minute):
the bridge from the owner's answer to a running card.

The owner answers a question in the corkboard pane; corkboard posts it on the board task as an `Owner decision: ...`
comment, but a comment does not resume a blocked task in Hermes. This hook unblocks every blocked task whose latest
block is followed by such a comment, so the worker restarts and reads the answer in its comment thread. A quiet board
costs one `hermes kanban list`. Stdlib only: it runs in a bare subprocess.

Hook entry in the default profile's config.yaml:
  hooks:
    on_kanban_dispatch_tick:
      - command: python3 -m agent_harness.core.owner_decision
"""
import json
import subprocess
import sys

from . import approvals, blocked_hook

MARK = "Owner decision:"


def answered(shown):
    """Whether a blocked board task got an owner decision after its latest block."""
    if (shown.get("task") or {}).get("status") != "blocked":
        return False
    blocks = [e.get("created_at") or 0 for e in shown.get("events") or [] if e.get("kind") == "blocked"]
    since = max(blocks, default=0)
    return any((c.get("body") or "").lstrip().startswith(MARK) and (c.get("created_at") or 0) >= since
               for c in shown.get("comments") or [])


def kanban(*args):
    """`hermes kanban <args> --json` for list/show (parsed), plain for an action; None on failure."""
    json_out = args[0] in ("list", "show")
    argv = ["hermes", "kanban", *args, *(["--json"] if json_out else [])]

    done = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    if done.returncode:
        return None
    return json.loads(done.stdout or "null") if json_out else done.stdout


def run(kanban=kanban, response=approvals.response, wake=blocked_hook.post_wake):
    """Unblocks the answered tasks; returns their ids."""
    out = []
    for item in kanban("list") or []:
        if item.get("status") and item["status"] not in ("blocked", "triage"):
            continue
        shown = kanban("show", item["id"])
        if not shown or (shown.get("task") or {}).get("status") not in ("blocked", "triage"):
            continue
        blocks = [e.get("created_at") or 0 for e in shown.get("events", [])
                  if e.get("kind") in ("blocked", "block_loop_detected")]
        since = max(blocks, default=0)
        for kind in ("split", "blocked"):
            key = f"harness:{kind}:{item['id']}"
            result = response(key)
            if not result:
                continue
            value, note, at, link = result
            if not at or at < since:
                continue
            marker = f"({key} @{at})"
            if any(marker in (c.get("body") or "") for c in shown.get("comments", [])):
                continue
            if kind == "split":
                body = (f"Split approved by owner {marker}: tracker write pending {link or ''}" if value.lower() == "yes"
                        else f"Split declined by owner: {note or 'No reason given'} {marker}")
                if value.lower() == "yes":
                    wake({"event_type": blocked_hook.EVENT, "profile": (shown.get("task") or {}).get("assignee"),
                          "extra": {"task_id": item["id"], "kind": "question", "reason": body,
                                    "assignee": (shown.get("task") or {}).get("assignee"),
                                    "run_id": (shown.get("task") or {}).get("current_run_id")}})
            else:
                body = f"{MARK} {value.lower()}{' — ' + note if note else ''} {marker}"
            if kanban("comment", item["id"], body) is not None:
                shown.setdefault("comments", []).append({"body": body, "created_at": at})
        if shown and answered(shown):
            kanban("unblock", item["id"])
            out.append(item["id"])
    return out


def main():
    sys.stdin.read()
    run()
    print("{}")


if __name__ == "__main__":
    main()
