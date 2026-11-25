"""Retro store: record events, persist through the outbox, deliver via
dir_store (plain directory) or git_store (git clone with locking).

Public modules
--------------
store    – StoreAdapter ABC (the port contract).
events   – record(kind, source, payload, *, url=None, store=None), flush().
outbox   – flush(store, path) for pending outbox rows.
dir_store – DirStore: plain-directory adapter.
git_store – GitStore: git-clone adapter with locking, rebase, push, conflict.
registry – bind_store(name, store), resolve_store(name), make_store().
"""

from .store import StoreAdapter
from .events import record, flush
from .outbox import flush as outbox_flush
from .dir_store import DirStore
from .git_store import GitStore, GitStoreConflict
from .registry import bind_store, resolve_store, make_store

__all__ = [
    "StoreAdapter",
    "record",
    "flush",
    "outbox_flush",
    "DirStore",
    "GitStore",
    "GitStoreConflict",
    "bind_store",
    "resolve_store",
    "make_store",
]
