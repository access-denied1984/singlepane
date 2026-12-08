"""Replay of a round onto a scheme: the path the journal walked, from the journal alone.

An entry whose node is a node of the scheme is a visit; a node visited again cuts the path back to it. The owner's `stop` ends the replay,
`retry` cuts the path back to its node and zeroes its visits. Every other entry (torn, unknown, `started`, `asked`, `scheme`, ...) is ignored.
"""
from dataclasses import dataclass
from typing import Protocol

from .vocabulary import RETRY, STOP

STOPPED = "stopped by the owner"
NOT_A_STEP = ("started", "asked", "ended", "aborted")      # entries that carry a `step` key but are not a result of a node


class Live(Protocol):
    def passes(self, role: str) -> frozenset[str]: ...      # live roles.<r>.passes
    def rounds(self, role: str) -> int | None: ...          # live roles.<r>.rounds
    def setting(self, key: str) -> object: ...              # repository value; never a secret
    def setting_known(self, key: str) -> bool: ...


@dataclass(frozen=True)
class Visit:
    node: str
    entry: dict
    index: int          # index into the round's entries


class Replay:
    def __init__(self, scheme, entries, live):
        self.scheme, self.live = scheme, live
        self.entries: list[dict] = entries
        self.path: list[Visit] = []
        self.ended: str | None = None
        self._history: dict[str, list[dict]] = {}
        self._visits: dict[str, int] = {}
        self._walk()

    def _walk(self):
        for index, entry in enumerate(self.entries):
            if not isinstance(entry, dict):
                continue
            node = self.node_of(entry)
            if entry.get("action") == STOP:
                self.ended = STOPPED
                return
            if node is None:
                continue
            if entry.get("action") == RETRY:
                self._cut(node)
                self._visits[node] = 0
                continue
            seen = self._normal(entry)
            self._cut(node)
            self.path.append(Visit(node, seen, index))
            self._history.setdefault(node, []).append(seen)
            self._visits[node] = self._visits.get(node, 0) + 1

    def _cut(self, node):
        for i, visit in enumerate(self.path):
            if visit.node == node:
                del self.path[i:]
                return

    @staticmethod
    def _normal(entry):
        """The legacy owner entry `{step, answer, result}` has its answer as the result."""
        return {**entry, "result": entry["answer"]} if "answer" in entry else entry

    def node_of(self, entry) -> str | None:
        if not isinstance(entry, dict) or any(k in entry for k in NOT_A_STEP):
            return None
        step = entry.get("step")
        if not isinstance(step, str):
            return None
        if "answer" in entry:
            asked = f"{step}: {entry['result']}" if entry.get("result") else step
            return asked if asked in self.scheme.nodes else None
        return step if step in self.scheme.nodes else None

    def latest(self, node: str) -> dict | None:
        return next((v.entry for v in reversed(self.path) if v.node == node), None)

    def history(self, node: str) -> list[dict]:
        return list(self._history.get(node, ()))

    def visits(self, node: str) -> int:
        return self._visits.get(node, 0)

    def on_path(self, node: str) -> bool:
        return any(v.node == node for v in self.path)

    def path_nodes(self) -> list[str]:
        return list(dict.fromkeys(v.node for v in self.path))

    def passed(self, node: str) -> bool:
        entry = self.latest(node)
        if entry is None:
            return False
        spec = self.scheme.nodes[node]
        passes = spec.passes if spec.passes is not None else self.live.passes(spec.role)
        return entry.get("result") in passes


def replay(scheme, entries, live) -> Replay:
    return Replay(scheme, entries, live)
