"""Shell hook `on_kanban_dispatch_tick` (default profile, the gateway's own dispatcher loop, about once a minute):
the bridge from the owner's answer to a running card.

The owner answers a question in the corkboard pane; corkboard posts it on the board task as an `Owner decision: ...`
comment, but a comment does not resume a blocked task in Hermes. This hook unblocks every blocked task whose latest
block is followed by such a comment, so the worker restarts and reads the answer in its comment thread. A quiet board
costs one `hermes kanban list`. Stdlib only: it runs in a bare subprocess.

Hook entry in the default profile's config.yaml:
  hooks:
    on_kanban_dispatch_tick:
      - command: env PYTHONPATH=/home/user/agent-playbook/harness python3 -m agent_harness.owner_decision
"""
import json
import subprocess
import sys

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
    if args[0] == "list":
        argv[3:3] = ["--status", "blocked"]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    if done.returncode:
        return None
    return json.loads(done.stdout or "null") if json_out else done.stdout


def run(kanban=kanban):
    """Unblocks the answered tasks; returns their ids."""
    out = []
    for item in kanban("list") or []:
        shown = kanban("show", item["id"])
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
