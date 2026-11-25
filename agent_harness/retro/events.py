"""Record a retro event through the store.

``record(store, kind, source, payload, *, url=None, outbox_path=None)``
writes *payload* as a ``{kind, source, url, payload}`` event row.  When
*url* is given the row is deduplicated: a subsequent call with the same
*url* is ignored.

If *outbox_path* is given the event is first written to the outbox file
(on disk as JSONL); then ``outbox.flush()`` is called to try delivering
it to the store.
"""

import json
from pathlib import Path

from . import store as _store  # noqa: F401  -- the adapter imports its own ABC


def record(store, kind, source, payload, *, url=None, outbox_path=None):
    """Record one retro event.

    Parameters
    ----------
    store : StoreAdapter
        The retro store to write through.
    kind : str
        Event kind (e.g. ``"review_round"``, ``"ledger"``).
    source : str
        Who produced this event (e.g. ``"worker"``, ``"machine-a"``).
    payload : dict
        Free-form payload dict.
    url : str or None
        When present, deduplicates against existing rows with the same url.
    outbox_path : str | Path | None
        When present, the event is appended to this JSONL file first; then
        ``outbox.flush(store, outbox_path)`` is called to deliver it.
    """
    row = {
        "kind": kind,
        "source": source,
        "payload": payload,
    }
    if url is not None:
        row["url"] = url

    # Dedup check (only when url is provided)
    if url is not None:
        seen = {r.get("url") for r in store.read()}
        if url in seen:
            return

    if outbox_path is not None:
        _append_outbox(outbox_path, row)
        from . import outbox as _outbox  # noqa: F811
        _outbox.flush(store, Path(outbox_path))
    else:
        store.append(row)


def _append_outbox(path, row):
    """Append *row* (dict) to the outbox JSONL file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
