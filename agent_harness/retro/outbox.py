"""Outbox: persistent queue for events the store cannot accept.

``events.record`` appends the event to a JSONL file first, then calls
``flush()`` to try delivering it to the store.  When ``append`` rejects
the event it stays on disk for the next ``flush`` (which happens on the
next ``events.record`` or from any external trigger such as gateway
start, card start, or ``harness hook network-up``).

Public API
----------
flush(store, path) – read all pending rows from *path* and deliver
    each one to ``store.append()``; drop successfully delivered rows.
    Deduplicates by ``url`` against the store before delivery.
"""

import fcntl
import json
import os
import tempfile
from pathlib import Path


def flush(store, path):
    """Try to deliver every pending row from *path* to the store.

    Rows that the store accepts are removed from the outbox; rows that
    are rejected or are duplicates (same ``url`` already in the store)
    are left for the next flush.

    Uses a file lock and atomic write (temp file + rename) for safety.
    Corrupt lines are moved to a ``.bad`` file and do not block delivery.
    The outbox file is removed when empty.
    """
    path = Path(path).expanduser()
    if not path.exists():
        return

    lock_path = path.with_suffix(path.suffix + ".lock")
    with open(str(lock_path), "w") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            _flush_locked(store, path)
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)


def _flush_locked(store, path):
    """Flush contents, called while holding the lock on path.with_suffix('.lock')."""
    bad_path = path.with_suffix(path.suffix + ".bad")
    pending = []
    bad_rows = []
    with path.open("r") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                pending.append(json.loads(line))
            except (json.JSONDecodeError, ValueError):
                bad_rows.append(line)

    # Move bad rows to .bad file so they don't block future flushes
    if bad_rows:
        with bad_path.open("w") as bh:
            for row in bad_rows:
                bh.write(row + "\n")

    if not pending:
        path.unlink(missing_ok=True)
        return

    # Read url set from the store once (O(n) instead of O(n*m))
    store_urls = set()
    try:
        for row in store.read():
            u = row.get("url")
            if u is not None:
                store_urls.add(u)
    except Exception:
        pass

    remaining = []
    seen_urls = set()
    for row in pending:
        url = row.get("url")
        # Dedup by url against store
        if url is not None and url in store_urls:
            continue
        # Dedup by url against other pending rows (same outbox dedup)
        if url is not None and url in seen_urls:
            continue
        seen_urls.add(url if url else object())
        try:
            delivered = store.append(row)
            if delivered:
                continue
        except Exception:
            pass
        remaining.append(row)

    if remaining:
        _atomic_write(path, remaining)
    else:
        path.unlink(missing_ok=True)


def _atomic_write(path, rows):
    """Atomically write *rows* to *path* via temp file + rename."""
    dir_path = str(path.parent)
    fd, tmp = tempfile.mkstemp(dir=dir_path, prefix=".outbox_tmp_")
    try:
        with os.fdopen(fd, "w") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
