"""Notification port contract."""
from typing import Protocol, TypedDict


class PinItem(TypedDict):
    key: str
    title: str
    link: str | None


class PinResult(TypedDict):
    created: bool


class AskResult(TypedDict):
    id: str


class Notify(Protocol):
    def send(self, text: str, link: str | None = None) -> None: ...
    def pin(self, item: PinItem) -> PinResult: ...
    def list_pins(self) -> list[PinItem]: ...
    def ask(self, question: str, options: list[str]) -> AskResult: ...
