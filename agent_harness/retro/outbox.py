"""Outbox: persistent queue for events the store cannot accept.

``events.record`` appends the event to a JSONL file first, then calls
``flush()`` to try delivering it to the store.  When ``append`` raises
the event stays on disk for the next ``flush`` (which happens on the
next ``events.record`` or from any external trigger such as gateway
start, card start, or ``harness hook network-up``).

Public API
----------
flush(store, path) – read all pending rows from *path* and deliver
    each one to ``store.append()``; drop successfully delivered rows.
"""

import json
from pathlib import Path


def flush(store, path):
    """Try to deliver every pending row from *path* to the store.

    Rows that the store accepts are removed from the outbox; rows that
    raise are left for the next flush.

    The outbox file is removed when empty.
    """
    path = Path(path)
    if not path.exists():
        return

    pending = []
    with path.open("r") as fh:
        for line in fh:
            line = line.strip()
            if line:
                pending.append(json.loads(line))

    delivered = []
    for row in pending:
        try:
            store.append(row)
            delivered.append(row)
        except Exception:
            # store refused — keep in outbox for next flush
            pass

    remaining = [r for r in pending if r not in delivered]
    if remaining:
        with path.open("w") as fh:
            for row in remaining:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    else:
        path.unlink(missing_ok=True)


def flush_outbox(store, path):
    """Alias for :func:`flush` — kept for backward compat with tests."""
    flush(store, path)
