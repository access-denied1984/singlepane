"""Retro store: record events, persist through the outbox, deliver via
dir_store (plain directory) or git_store (git clone with locking).

Public modules
--------------
store    – StoreAdapter ABC (the port contract).
events   – record(kind, source, payload, *, url=None, outbox_path=None).
outbox   – flush(store, path) for pending outbox rows.
dir_store – DirStore: plain-directory adapter.
git_store – GitStore: git-clone adapter with locking, rebase, push, conflict.
"""

from .store import StoreAdapter

__all__ = [
    "StoreAdapter",
]
