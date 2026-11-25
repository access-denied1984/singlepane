"""The client and board hooks behind `harness hook <name>`: name -> callable(args) -> exit code.

Each reads the hook's JSON on stdin and writes its answer to stdout, as the scripts they replace did. `args` are
the words after the name (`command-gate git-add wait`, `output-gate claude`, `notify-done Claude`).
`board-done` is in the command line itself: it needs the machine config; so do `session-end` and `network-up`,
which retry the retro outbox through the store the machine binds.
"""
import sys

from ..core import blocked_hook, owner_decision, review_cap
from ..retro import events
from . import command_gate, notify_done, output_gate, question_first, rebuild_agents_md


def _then_ok(main):
    def run(args):
        main()
        return 0
    return run


def _flush():
    """Delivers the queued retro events; with no store bound there is nothing to deliver."""
    try:
        events.flush()
    except RuntimeError as error:
        if "no store bound" not in str(error):
            raise
    return 0


def session_end(args):
    """Hermes `on_session_end`: the session's JSON is read, the outbox is retried."""
    sys.stdin.read()
    return _flush()


def network_up(args):
    """NetworkManager dispatcher or `tailscale up`: the connection is back, retry the outbox."""
    return _flush()


HOOKS = {
    "blocked": _then_ok(blocked_hook.main),
    "review-cap": _then_ok(review_cap.main),
    "owner-decision": _then_ok(owner_decision.main),
    "command-gate": command_gate.main,
    "output-gate": output_gate.main,
    "question-first": _then_ok(question_first.main),
    "rebuild-agents-md": _then_ok(rebuild_agents_md.main),
    "notify-done": lambda args: notify_done.main(args) or 0,
    "session-end": session_end,
    "network-up": network_up,
}
# These need the machine config (the retro store); every other hook runs without it, so a guard works in a
# session that has none.
NEEDS_MACHINE = {"session-end", "network-up"}
