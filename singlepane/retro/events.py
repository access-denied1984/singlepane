"""Record a retro event through the store.

``record(kind, source, payload, *, url=None, store=None)`` writes *payload*
as a ``{kind, source, url, payload}`` event row.  When *url* is given
the row is deduplicated against existing rows (same url in the store
or already in the outbox).

The event is always written to the outbox first (default
``~/.local/state/harness/outbox.jsonl``), then flushed to the store.
Events the store rejects stay in the outbox for the next flush.

Public API
----------
record(kind, source, payload, *, url=None, store=None) – record one event.
flush() – flush the outbox using the bound store and the default path.
"""

import fcntl
import json
from pathlib import Path

from .registry import resolve_store
from .outbox import flush as _flush
from .store import StoreAdapter

DEFAULT_OUTBOX = Path.home() / ".local" / "state" / "harness" / "outbox.jsonl"


def record(kind, source, payload, *, url=None, store=None):
    """Record one retro event.

    The event is always written to the outbox first (default
    ``~/.local/state/harness/outbox.jsonl``), then flushed to the
    store.  Events the store rejects stay in the outbox for the next
    flush (triggered by the next ``record`` or by external triggers
    such as gateway start, card start, ``singlepane hook network-up``).

    An unbound or failing store never loses the event: the outbox
    row is written before the store is resolved.  Tests inject
    their store via ``store=``; production resolves from the
    registry (``resolve_store("retro")``).

    Parameters
    ----------
    kind : str
        Event kind (e.g. ``"review_round"``, ``"ledger"``).
    source : str
        Who produced this event (e.g. ``"worker"``, ``"machine-a"``).
    payload : dict
        Free-form payload dict.
    url : str or None
        When present, deduplicates against existing rows with the same
        url (in the store *and* in the outbox).
    store : StoreAdapter or None
        Optional store override for tests.  When None, the store is
        resolved from the registry (``resolve_store("retro")``).
    """
    row = {
        "kind": kind,
        "source": source,
        "payload": payload,
    }
    if url is not None:
        row["url"] = url

    outbox_path = DEFAULT_OUTBOX
    _append_outbox(outbox_path, row)

    # Resolve the store *after* writing to outbox so an unbound or
    # failing store never loses the event.
    if store is None:
        store = resolve_store("retro")
    if not isinstance(store, StoreAdapter):
        raise TypeError(f"store must be a StoreAdapter, got {type(store).__name__}")

    _flush(store, outbox_path)


def flush():
    """Flush the outbox using the bound store and the default path.

    Called from external triggers (gateway start, card start,
    ``singlepane hook network-up``).
    """
    store = resolve_store("retro")
    _flush(store, DEFAULT_OUTBOX)


def _append_outbox(path, row):
    """Append *row* (dict) to the outbox JSONL file.

    Deduplicates by ``url`` against the outbox file before writing.
    """
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)

    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        url = row.get("url")
        if url is not None and path.exists():
            with path.open() as fh:
                for line in fh:
                    try:
                        if json.loads(line).get("url") == url:
                            return
                    except (json.JSONDecodeError, AttributeError):
                        continue
        with path.open("a") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
