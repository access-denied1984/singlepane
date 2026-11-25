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
    pending = []
    with path.open("r") as fh:
        for line in fh:
            line = line.strip()
            if line:
                pending.append(json.loads(line))

    if not pending:
        path.unlink(missing_ok=True)
        return

    remaining = []
    for row in pending:
        url = row.get("url")
        # Dedup by url: check if already in the store
        if url is not None and _url_exists(store, url):
            continue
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


def _url_exists(store, url):
    """Return True if a row with the given url already exists in the store."""
    for row in store.read():
        if row.get("url") == url:
            return True
    return False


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
