"""Replay of a round onto a scheme: the path the journal walked, from the journal alone.

An entry whose node is a node of the scheme is a visit; a node visited again cuts the path back to it. The owner's `stop` ends the replay,
`retry` cuts the path back to its node and zeroes its visits. An entry with `via` is an excursion for an interrupt: no visit, no cut, it
only counts for `fired`. The owner's answer at the `on_limit` ask of a node zeroes that node's visits. Every other entry (torn, unknown, `started`, `asked`, `scheme`, ...) is ignored.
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
    def verdicts(self, role: str) -> tuple: ...             # the results a role may return (the scheme check)
    def writes_code(self, role: str) -> bool: ...           # whether the role writes the worktree (the scheme check)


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
        self._fired: dict[str, int] = {}
        self._aborted: set[str] = set()      # nodes aborted since their previous entry
        self._abort_open = ""                # the node of the last `aborted` while no result has followed it
        self._walk()

    def _walk(self):
        for index, entry in enumerate(self.entries):
            if not isinstance(entry, dict):
                continue
            node = self.node_of(entry)
            if entry.get("action") == STOP:
                self.ended = STOPPED
                return
            if isinstance(entry.get("aborted"), str):
                self._aborted.add(entry["aborted"])
                self._abort_open = entry["aborted"]
                continue
            if node is None:
                continue
            if entry.get("action") == RETRY:
                self._cut(node)
                self._visits[node] = 0
                continue
            via = self._via(entry, node)
            self._reset_on(node, entry)
            self._aborted.discard(node)
            self._abort_open = ""
            if via:
                self._fired[via] = self._fired.get(via, 0) + 1
                continue
            seen = self._normal(entry)
            self._cut(node)
            self.path.append(Visit(node, seen, index))
            self._history.setdefault(node, []).append(seen)
            self._visits[node] = self._visits.get(node, 0) + 1
            self._answered(node)

    def _via(self, entry, node) -> str:
        """The interrupt an entry ran for: its `via`, or (journals are never rewritten) that of a role result right after an `aborted`
        of the node an interrupt names in `after_abort`, with no result between."""
        if isinstance(entry.get("via"), str) and entry["via"]:
            return entry["via"]
        if self._abort_open and self.scheme.nodes[node].kind == "role":
            return next((i.id for i in self.scheme.interrupts if i.after_abort == self._abort_open), "")
        return ""

    def _reset_on(self, node, entry):
        """Zero `fired` of an interrupt whose `reset_on` this result entry matches: a clean one has no `aborted` of its node since the node's previous entry."""
        for i in self.scheme.interrupts:
            on = i.reset_on
            if on and on.node == node and on.result == entry.get("result") and not (on.clean and node in self._aborted):
                self._fired[i.id] = 0

    def _answered(self, node):
        """An answer at an ask zeroes the visits of the node it is the `on_limit` of and the `fired` of its `resets`."""
        spec = self.scheme.nodes[node]
        if spec.kind != "ask":
            return
        for m, limited in self.scheme.nodes.items():
            if limited.on_limit == node:
                self._visits[m] = 0
        for id in spec.resets:
            self._fired[id] = 0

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

    def fired(self, id: str) -> int:
        return self._fired.get(id, 0)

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


def retry_target(scheme, node) -> str:
    """The node a retry of the asked `node` runs again: the node whose `on_limit` it is (`worker: round limit` -> `worker`), else itself."""
    return next((id for id in sorted(scheme.nodes) if scheme.nodes[id].on_limit == node), node)
