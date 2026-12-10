"""The pin: the copy of a scheme's structure a round keeps in its journal, so that later edits of the settings do not change a round
already begun. The pin record is `{scheme: {registry, name, digest, body}}`: no `step`, so the old deciders ignore it. Pure but for
`PinnedJournal`, which writes it before the first entry of a round."""
from typing import Callable

from . import scheme_check
from .fact_registry import fact
from .rounds import last_ended
from .scheme import Scheme, body, digest, from_body

REGISTRY = 1        # bumped when a fact, an action or a node kind is added: a pin of a higher number is not run by this engine
EDGE_ONLY = ("result", "data")      # names an edge guard reads that are no fact


def pin_record(scheme: Scheme) -> dict:
    return {"registry": REGISTRY, "name": scheme.name, "digest": digest(scheme), "body": body(scheme)}


def _is_pin(entry) -> bool:
    return isinstance(entry.get("scheme"), dict) and "body" in entry["scheme"]


def pin_of(entries) -> dict | None:
    """The pin of the round now: the last engine record with `scheme.body` since the last `ended` (an owner's repin has no body)."""
    for entry in reversed(entries[last_ended(entries) + 1:]):
        if _is_pin(entry):
            return entry["scheme"]
    return None


def pinned_scheme(name: str, pin: dict) -> Scheme:
    return from_body(name, pin["body"])


def differs(pin: dict | None, scheme: Scheme) -> bool:
    """Whether the settings now hold another structure than the pin; no pin: nothing to differ from."""
    return pin is not None and pin["body"] != body(scheme)


def refusal(pin: dict) -> str | None:
    """A one-line reason this engine cannot run the pin: a higher registry, or a fact or an action it lacks."""
    if pin["registry"] > REGISTRY:
        return f"the pin is of registry {pin['registry']}, this engine knows {REGISTRY}"
    from .run import ACTIONS
    scheme = pinned_scheme(pin.get("name", ""), pin)
    for _path, _key, text, _from in scheme_check._conditions(scheme):
        calls, names = scheme_check._names(text)
        for name in sorted(calls | (names - set(EDGE_ONLY))):
            if fact(name) is None:
                return f"the pin names the fact {name!r}, this engine lacks it"
    for id, node in sorted(scheme.nodes.items()):
        if node.kind == "action" and (node.do or id) not in ACTIONS:
            return f"the pin names the action {node.do or id!r}, this engine lacks it"
    return None


class PinnedJournal:
    """A `Journal` that writes the pin before the first entry of a round (no pin since the last `ended`; the entry is neither a pin nor an `ended`)."""

    def __init__(self, journal, current: Callable[[], Scheme | None]):
        self._journal, self._current = journal, current

    def __getattr__(self, name):
        return getattr(self._journal, name)

    def read(self):
        return self._journal.read()

    def append(self, entry: dict) -> dict:
        if not _is_pin(entry) and "ended" not in entry and pin_of(self._journal.read()) is None:
            scheme = self._current()
            if scheme is not None:
                self._journal.append({"scheme": pin_record(scheme)})
        return self._journal.append(entry)
