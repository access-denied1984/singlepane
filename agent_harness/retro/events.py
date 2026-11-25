"""Record a retro event through the store.

``record(store, kind, source, payload, *, url=None)`` writes *payload*
as a ``{kind, source, url, payload}`` event row.  When *url* is given
the row is deduplicated against existing rows (same url in the store
or already in the outbox).

The event is always written to the outbox first (default
``~/.local/state/harness/outbox.jsonl``), then flushed to the store.
Events the store rejects stay in the outbox for the next flush.
"""

import json
from pathlib import Path

DEFAULT_OUTBOX = Path.home() / ".local" / "state" / "harness" / "outbox.jsonl"


def record(store, kind, source, payload, *, url=None):
    """Record one retro event.

    The event is always written to the outbox first (default
    ``~/.local/state/harness/outbox.jsonl``), then flushed to the
    store.  Events the store rejects stay in the outbox for the next
    flush (triggered by the next ``record`` or by external triggers
    such as gateway start, card start, ``harness hook network-up``).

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
        When present, deduplicates against existing rows with the same
        url (in the store *and* in the outbox).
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
    from . import outbox as _outbox

    _outbox.flush(store, outbox_path)


def _append_outbox(path, row):
    """Append *row* (dict) to the outbox JSONL file.

    Deduplicates by ``url`` against the outbox file before writing.
    """
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Dedup by url: skip if the same url is already in the outbox
    url = row.get("url")
    if url is not None:
        if path.exists():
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

    with path.open("a") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
