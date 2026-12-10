"""Replay of a round onto a scheme: the path the journal walked, from the journal alone.

An entry whose node is a node of the scheme is a visit; a node visited again cuts the path back to it. The owner's `stop` ends the replay,
`retry` cuts the path back to its node and zeroes its visits.
An entry with a `token` belongs to that branch of a fork; the replay of the main token ignores it, and `view(token)` is the replay of one branch. An entry with `via` is an excursion for an interrupt: no visit, no cut, it
only counts for `fired`. The owner's answer at the `on_limit` ask of a node zeroes that node's visits. Every other entry (torn, unknown, `started`, `asked`, `scheme`, ...) is ignored.
"""
import re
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


ROLE_SETTING = re.compile(r"\{setting:([^{}]+)\}")      # a role node's `role` may be `{setting:KEY}`: the role is the repository's value of KEY


def role_of(node, live):
    """The role a role node runs: its `role`, or for `{setting:KEY}` the repository's value of KEY ("" when it holds no role name)."""
    found = ROLE_SETTING.fullmatch(node.role)
    if not found:
        return node.role
    value = live.setting(found[1])
    return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class Visit:
    node: str
    entry: dict
    index: int          # index into the round's entries
    after_abort: bool = False      # the node was `aborted` since its previous entry


class Replay:
    def __init__(self, scheme, entries, live, token=""):
        self.scheme, self.live, self.token = scheme, live, token
        self.entries: list[dict] = entries
        self.path: list[Visit] = []
        self.ended: str | None = None
        self._history: dict[str, list[dict]] = {}
        self._visits: dict[str, int] = {}
        self._fired: dict[str, int] = {}
        self._aborted: set[str] = set()      # nodes aborted since their previous entry
        self._abort_open = ""                # the node of the last `aborted` while no result has followed it
        self._owners = self._tokens()
        self._walk()

    def _tokens(self) -> list[str]:
        """The token of each entry: its `token`; a `retry` without one belongs to the token that last journalled its node."""
        owner: dict[str, str] = {}
        out = []
        for entry in self.entries:
            node = self.node_of(entry) if isinstance(entry, dict) else None
            token = entry.get("token") if isinstance(entry, dict) else None
            if not self._branch(token):
                token = ""
            if isinstance(entry, dict) and entry.get("action") == RETRY and not token:
                token = owner.get(retry_target(self.scheme, node), "")
            elif token and node:
                owner[node] = token
            out.append(token)
        return out

    def _branch(self, token) -> bool:
        """Whether `token` names a branch of the scheme (`<fork id>/<edge id>`); any other value is no token."""
        fork, _, edge = token.partition("/") if isinstance(token, str) else ("", "", "")
        return fork in self.scheme.nodes and self.scheme.nodes[fork].kind == "fork" and any(
            e.from_ == fork and e.id == edge for e in self.scheme.edges)

    def view(self, token: str) -> "Replay":
        """The replay of one branch: the main path up to the fork visit (the last main visit), then the entries of `token` after it."""
        cut = self.path[-1].index if self.path else -1
        mine = [e for i, e in enumerate(self.entries)
                if isinstance(e, dict) and ((self._owners[i] == "" and i <= cut) or (self._owners[i] == token and i > cut))]
        return Replay(self.scheme, mine, self.live, token)

    def _walk(self):
        for index, entry in enumerate(self.entries):
            if not isinstance(entry, dict):
                continue
            node = self.node_of(entry)
            if entry.get("action") == STOP:
                self.ended = STOPPED
                return
            if self._owners[index] not in ("", self.token):
                continue
            if isinstance(entry.get("aborted"), str):
                self._aborted.add(entry["aborted"])
                self._abort_open = entry["aborted"]
                continue
            if node is None:
                continue
            if entry.get("action") == RETRY:
                node = retry_target(self.scheme, node)
                self._cut(node)
                self._visits[node] = 0
                continue
            via = self._via(entry, node)
            self._reset_on(node, entry)
            after_abort = node in self._aborted
            self._aborted.discard(node)
            self._abort_open = ""
            if via:
                self._fired[via] = self._fired.get(via, 0) + 1
                continue
            seen = self._normal(entry)
            self._cut(node)
            self.path.append(Visit(node, seen, index, after_abort))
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
        passes = spec.passes if spec.passes is not None else self.live.passes(role_of(spec, self.live))
        return entry.get("result") in passes


def replay(scheme, entries, live) -> Replay:
    return Replay(scheme, entries, live)


def valid_under(scheme, entries) -> str | None:
    """Why the recorded path of `entries` does not hold under `scheme`, else None: every node a result, an open start or a question names must
    be a node of it (a question may add `: <why>` to its node; a started node is open until a result of it follows)."""
    started: dict[str, int] = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("started"), str):
            started[entry["started"]] = index
        if isinstance(entry.get("asked"), str):
            name = entry["asked"]
            if name not in scheme.nodes and name.rpartition(": ")[0] not in scheme.nodes:
                return f"the question {name!r} names a node the scheme no longer has"
        elif isinstance(entry.get("step"), str) and not any(k in entry for k in NOT_A_STEP):
            name = entry["step"]
            if "answer" in entry and entry.get("result"):
                name = f"{name}: {entry['result']}"
            if name not in scheme.nodes and entry["step"] not in scheme.nodes:
                return f"the node {entry['step']!r} was visited and the scheme no longer has it"
            started.pop(entry["step"], None)
    for name in started:
        if name not in scheme.nodes:
            return f"the node {name!r} was started and the scheme no longer has it"
    return None


def retry_target(scheme, node) -> str:
    """The node a retry of the asked `node` runs again: the node whose `on_limit` it is (`worker: round limit` -> `worker`), else itself."""
    return next((id for id in sorted(scheme.nodes) if scheme.nodes[id].on_limit == node), node)
