"""The retro_store port: interface for storing retro events.

Adapters implement this ABC.  The core (events, outbox) depends on the port,
not on any concrete adapter.

Public methods
--------------
append(row)       – write one event row to the store.
read(kind=None)   – iterator over stored rows; ``kind`` filters by event kind.
ledger_get(key)   – return the list of entries for *key* (or ``[]``).
ledger_put(key, entries) – store *entries* (list of dicts) under *key*.
report_put(name, report) – store a single report named *name*.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Iterator


class StoreAdapter(ABC):
    """Abstract base class for retro store adapters."""

    @abstractmethod
    def append(self, row: dict[str, Any]) -> bool:
        """Append one event row (dict) to the store.

        Returns True if the row was written, False if a row with the
        same ``url`` already exists (dedup).
        """
        ...

    @abstractmethod
    def read(self, kind: str | None = None) -> Iterator[dict[str, Any]]:
        """Yield stored event rows.  When *kind* is given, yield only
        rows whose ``kind`` field matches."""
        ...

    @abstractmethod
    def ledger_get(self, key: str) -> list[dict[str, Any]]:
        """Return the list of entries stored under *key*."""
        ...

    @abstractmethod
    def ledger_put(self, key: str, entries: list[dict[str, Any]]) -> None:
        """Store *entries* under *key*, replacing any previous value."""
        ...

    @abstractmethod
    def report_put(self, name: str, report: dict[str, Any]) -> None:
        """Store a single report under *name* as an event row."""
        ...
