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

import json
import fcntl
import tempfile
import os
from pathlib import Path

from .registry import resolve_store
from .outbox import flush as _flush  # noqa: F401 - used by module-level flush
from .store import StoreAdapter

DEFAULT_OUTBOX = Path.home() / ".local" / "state" / "harness" / "outbox.jsonl"


def record(kind, source, payload, *, url=None, store=None):
    """Record one retro event.

    The event is always written to the outbox first (default
    ``~/.local/state/harness/outbox.jsonl``), then flushed to the
    store.  Events the store rejects stay in the outbox for the next
    flush (triggered by the next ``record`` or by external triggers
    such as gateway start, card start, ``harness hook network-up``).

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
    if store is None:
        store = resolve_store("retro")
    if not isinstance(store, StoreAdapter):
        raise TypeError(f"store must be a StoreAdapter, got {type(store).__name__}")

    row = {
        "kind": kind,
        "source": source,
        "payload": payload,
    }
    if url is not None:
        row["url"] = url

    outbox_path = DEFAULT_OUTBOX
    _append_outbox(outbox_path, row)
    _flush(store, outbox_path)


def flush():
    """Flush the outbox using the bound store and the default path.

    Called from external triggers (gateway start, card start,
    ``harness hook network-up``).
    """
    store = resolve_store("retro")
    _flush(store, DEFAULT_OUTBOX)


def _append_outbox(path, row):
    """Append *row* (dict) to the outbox JSONL file.

    Deduplicates by ``url`` against the outbox file before writing.
    Holds the flush lock to prevent races with a concurrent flush.
    """
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Dedup by url: skip if the same url is already in the outbox
    url = row.get("url")
    if url is not None:
        if path.exists():
            lock_path = path.with_suffix(path.suffix + ".lock")
            with open(str(lock_path), "w") as lock_fh:
                fcntl.flock(lock_fh, fcntl.LOCK_SH)
                try:
                    with path.open("r") as fh:
                        for line in fh:
                            line = line.strip()
                            if line:
                                try:
                                    existing = json.loads(line)
                                    if existing.get("url") == url:
                                        return  # already in outbox
                                except (json.JSONDecodeError, ValueError):
                                    continue
                finally:
                    fcntl.flock(lock_fh, fcntl.LOCK_UN)

    with path.open("a") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
