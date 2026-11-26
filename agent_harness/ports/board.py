"""Board port contract."""
from __future__ import annotations

from typing import Any, Literal, Protocol, TypedDict


class Task(TypedDict):
    id: str
    title: str
    body: str
    assignee: str | None
    status: str
    idempotency_key: str | None
    parents: list[str]
    run_settings: dict[str, Any]
    result: str | None


class CreatedTask(TypedDict):
    id: str


class Board(Protocol):
    def create(self, title: str, body: str, assignee: str, idempotency_key: str, parents: list[str] | None = None,
               run_settings: dict[str, Any] | None = None, initial_status: Literal["running", "blocked"] = "running") -> CreatedTask: ...
    def show(self, id: str) -> Task: ...
    def list(self, status: str | None = None, assignee: str | None = None, tenant: str | None = None,
             limit: int | None = None) -> list[Task]: ...
    def block(self, id: str, reason: str) -> None: ...
    def unblock(self, id: str) -> None: ...
    def complete(self, id: str, summary: str) -> None: ...
    def request_review(self, id: str, summary: str) -> None: ...
    def reclaim(self, id: str) -> None: ...
    def comment(self, id: str, text: str) -> None: ...
