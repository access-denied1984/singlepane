"""The client and board hooks behind `singlepane hook <name>`: name -> callable(args) -> exit code.

Each reads the hook's JSON on stdin and writes its answer to stdout, as the scripts they replace did. `args` are
the words after the name (`command-gate git-add wait`, `output-gate claude`, `notify-done Claude`).
`board-done` is in the command line itself: it needs the machine config. `notify-done`, `session-end` and
`network-up` use the retro store the machine binds when there is one; with none, events wait in the outbox. No hook
needs the machine config to run, so a guard works in a session that has none.
"""
import json
import sys

from ..core import blocked_hook, owner_decision, review_cap, test_gate
from ..retro import events
from . import command_gate, notify_done, owner_corrections, output_gate, question_first, rebuild_agents_md, review_rounds


def _then_ok(main):
    def run(args):
        main()
        return 0
    return run


def _flush():
    """Delivers the queued retro events; with no store bound there is nothing to deliver."""
    owner_corrections.bind_store()
    owner_corrections.unbound(events.flush)
    return 0


def session_end(args):
    """Hermes `on_session_end`: the session's owner messages become events, the outbox is retried."""
    try:
        event = json.loads(sys.stdin.read())
    except ValueError:
        event = {}
    owner_corrections.bind_store()
    if isinstance(event, dict):
        owner_corrections.from_hermes(event)
    return _flush()


def network_up(args):
    """NetworkManager dispatcher or `tailscale up`: the connection is back, retry the outbox."""
    return _flush()


def review_round(args):
    """Started detached by `board-done`: records the review round of the completed task the payload names."""
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError:
        payload = {}
    return review_rounds.record(payload)


HOOKS = {
    "blocked": _then_ok(blocked_hook.main),
    "review-cap": _then_ok(review_cap.main),
    "test-gate": _then_ok(test_gate.main),
    "owner-decision": _then_ok(owner_decision.main),
    "command-gate": command_gate.main,
    "output-gate": output_gate.main,
    "question-first": _then_ok(question_first.main),
    "rebuild-agents-md": _then_ok(rebuild_agents_md.main),
    "notify-done": lambda args: notify_done.main(args) or 0,
    "session-end": session_end,
    "network-up": network_up,
    "review-round": review_round,
}
