"""The owner's messages of the session that just ended, recorded as `owner_correction` events (design §4).

A project without pull requests is reviewed in agent sessions, so the retro reads the owner's messages from there.
Each client hands the hook its session its own way:

- Claude Code and Codex, Stop hook: `transcript_path` in the hook's JSON, the session journal `retro.sessions` reads;
- Hermes, `on_session_end`: `session_id` in the hook's JSON, the messages are in `$HERMES_HOME/state.db`.

The hook fires after every turn, so the same messages come again: each row has a stable `url` and the store keeps
a row once. The store is the machine's `retro`; with none bound the events wait in the outbox.
"""
import os
from pathlib import Path

from ..retro import events, sessions
from ..retro.registry import make_store, resolve_store
from ..settings import config

KIND = "owner_correction"


def bind_store():
    """Binds the machine's retro store; a session on a machine with no machine file or no `retro` has none."""
    try:
        resolve_store()
        return
    except RuntimeError:
        pass
    try:
        machine = config.load(config.DEFAULT_PATH)
    except config.ConfigError:
        return
    if machine.retro:
        try:
            make_store(machine)
        except Exception:      # an unavailable store: events.record still enqueues to the outbox
            return


def unbound(action):
    """Runs `action`; the store being unbound is not a failure: the outbox keeps what it was given."""
    try:
        return action()
    except RuntimeError as error:
        if "no store bound" not in str(error):
            raise


def known_urls():
    store = unbound(resolve_store)
    if store is None:
        return set()
    try:
        return {row.get("url") for row in store.read(KIND)}
    except Exception:          # an unreadable store: the outbox and the store dedupe by url on delivery
        return set()


def record(client, rows):
    """Records each owner message of `rows` once. `client` is the event's source."""
    known = known_urls()
    for row in rows:
        if row["kind"] == "owner" and row["url"] not in known:
            unbound(lambda row=row: events.record(KIND, client, row, url=row["url"]))
    return 0


def from_transcript(client, event):
    """Stop hook of Claude Code or Codex: the owner's messages of the journal the hook names."""
    path = event.get("transcript_path")
    if not path or client not in ("claude", "codex") or not Path(path).is_file():
        return 0
    journal = Path(path)
    rows = sessions.claude_session(journal) if client == "claude" else sessions.codex_session(journal, "")
    return record(client, rows)


def hermes_database():
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser() / "state.db"


def from_hermes(event):
    """Hermes `on_session_end`: the owner's messages of the session the hook names."""
    session = event.get("session_id")
    if not session or (event.get("extra") or {}).get("kanban_task_id"):
        return 0
    return record("hermes", sessions.hermes_session(hermes_database(), session))
