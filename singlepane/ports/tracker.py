"""The registry of tracker clients.

A tracker is an object with `issue(n)`, `comment(n, text)`, `close(n, reason)`, `create(title, body, ...)`, `edit(n, body, title)`,
`assign(n, login)`, `block(blocker, blocked)`, `set_parent(child, parent, replace=False)`;
`read_card(n)` reads one card as `Found(record) | NotFound | Unknown(reason)` (see below); optional: `rename(n, title)`, `url(n)`, and `container(ref)` / `members(ref)` for a group of
cards (an epic). A new tracker is a factory registered by name: `@register("name")` on a function
`factory(project) -> tracker`, in a module the machine file lists under `trackers = [...]`; the core never
names a tracker. The adapter shipped with the harness is listed in `BUILTIN` by name and module and imported on
the first `build` that asks for it. A machine file that lists a plugin under `trackers` registers it first.
"""
import hashlib
import importlib
import importlib.util
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Sequence
from typing import Any, Protocol


class Tracker(Protocol):
    def reachable(self) -> dict[str, Any]: ...
    def access(self) -> dict[str, Any]: ...
    def issue(self, number: int) -> dict[str, Any]: ...
    def status(self, number: int) -> str | None: ...
    def open_cards(self) -> list[dict[str, Any]]: ...
    def labelled(self, names: list[str]) -> list[int]: ...
    def labels(self) -> list[dict[str, Any]]: ...
    def columns(self) -> list[dict[str, Any]]: ...
    def members(self, group: str) -> list[dict[str, Any]]: ...
    def container(self, group: str) -> dict[str, Any]: ...
    def me(self) -> dict[str, Any]: ...
    def relations(self) -> list[dict[str, Any]]: ...
    def blockers(self, number: int) -> list[int]: ...
    def is_mine(self, number: int) -> bool: ...
    def notifications(self) -> list[dict[str, Any]]: ...
    def url(self, number: int) -> str: ...
    def epics(self) -> list[dict[str, Any]]: ...
    def epic_cards(self, epic: str) -> list[dict[str, Any]]: ...
    def plan_epic(self, ref: str) -> list[dict[str, Any]]: ...
    def card(self, number: int) -> dict[str, Any]: ...
    def tagged(self, tag: str) -> list[int]: ...
    def create(self, title: str, body: str, epic: str | None = None, labels: Sequence[str] = (),
               assignee: str | None = None, status: str | None = None, blocked_by: Sequence[int] = ()) -> int: ...
    def create_group(self, title: str, body: str) -> str: ...
    def edit(self, number: int, body: str | None = None, title: str | None = None) -> None: ...
    def rename(self, number: int, title: str) -> None: ...
    def close(self, number: int, reason: str = "completed") -> None: ...
    def assign(self, number: int, assignee: str) -> None: ...
    def comment(self, number: int, text: str) -> dict[str, Any]: ...
    def set_status(self, number: int, status: str) -> None: ...
    def block(self, blocker: int, blocked: int) -> None: ...
    def set_parent(self, child: int, parent: int | None, replace: bool = False) -> None: ...
    def label(self, card_id: str, name: str) -> None: ...
    def look(self, number: int) -> dict[str, Any]: ...
    def claim(self, number: int, executor: str) -> None: ...
    def release(self, number: int, executor: str) -> None: ...
    def finish(self, number: int, executor: str) -> None: ...
    def batch(self, number: int) -> dict[str, Any] | None: ...
    def scenario(self, number: int) -> str: ...
    def settle(self, number: int, status: str, executor: str, hold: bool = False) -> None: ...
    def checkpoint_dependencies(self, number: int) -> list[int]: ...
    def checkpoint_blockers(self, number: int, head: str | None = None) -> list[int]: ...
    def checkpoint(self, number: int) -> str | None: ...
    def team_docs(self) -> list[dict[str, Any]]: ...
    def read_card(self, number: int) -> "Found | NotFound | Unknown": ...


class TrackerError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Found:
    """The card was read: `record` is `card_record(...)`."""
    record: dict


@dataclass(frozen=True)
class NotFound:
    """The tracker said the card does not exist, and the container (the repository) was read right after."""


@dataclass(frozen=True)
class Unknown:
    """The read gave no answer about the card: an error, a refusal, a limit, or a 404 whose container access check
    failed. Never an absence."""
    reason: str


def sha(text):
    return hashlib.sha256((text or "").encode()).hexdigest()


def blocker_key(blocker):
    """A blocker is a number of this repository or a string naming another one: numbers first, then the names."""
    return (isinstance(blocker, str), 0 if isinstance(blocker, str) else blocker, str(blocker))


ORDER_FALLBACKS = ("number", "created")   # `queue.order_fallback` of the workflow document


def fallback_order(number, created, order_fallback):
    """The place of a card the tracker gives no rank: its number, or its creation time when the project orders by it
    (`queue.order_fallback`) and the tracker gave the time."""
    return created if order_fallback == "created" and created is not None else number


def card_record(number, state, title, body, *, state_reason=None, status=None, labels=(), depends_on=(), order=None,
                updated=None, created=None, order_fallback="number"):
    """The normalized card every adapter's `read_card` returns and the poll snapshots: the title and the body as
    digests, the label names and the blockers sorted (local numbers first, then the names of other repositories' cards); `order` is the tracker's rank where it has one, else
    (`order_fallback`) the number, or the creation time `created` when the project orders by it and the tracker gave it."""
    if order is None:
        order = fallback_order(number, created, order_fallback)
    return {"number": number, "state": state, "state_reason": state_reason, "status": status,
            "title_sha": sha(title), "body_sha": sha(body), "labels": sorted(labels),
            "depends_on": sorted(depends_on, key=blocker_key), "order": order, "updated": updated}


def capability(client, name):
    """Whether the client offers an optional input (`capabilities[name]`); a client with no record offers all of them."""
    return getattr(client, "capabilities", {}).get(name, True)


def notification_events(project, client):
    """The tracker's notifications for the owner's comment job, or none when the project does not use them
    (`tracker_notifications = "none"`) or the client does not offer them: `doctor` names that choice, and the
    job goes on with GitHub's own comments instead of failing on every pass."""
    if project.tracker_notifications == "none" or not capability(client, "notifications"):
        return []
    return client.notifications()


FACTORIES = {}
BUILTIN = {"forgejo": "singlepane.adapters.forgejo.client", "github": "singlepane.adapters.github.issues_client"}


def register(name):
    def decorate(factory):
        FACTORIES[name] = factory
        return factory
    return decorate


def build(project):
    """The tracker client of a project, from the factory registered under its `tracker` name."""
    if project.tracker not in FACTORIES and project.tracker in BUILTIN:
        importlib.import_module(BUILTIN[project.tracker])       # registers its factory
    if project.tracker not in FACTORIES:
        raise TrackerError(f"project {project.name}: tracker {project.tracker!r} is not registered "
                           f"(known: {', '.join(sorted({*FACTORIES, *BUILTIN}))}); list its module under `trackers` in the machine file")
    client = FACTORIES[project.tracker](project)
    if getattr(project, "tracker_public", False):
        from ..core import public_guard     # imported here: the core imports this module
        return public_guard.wrap(project, client)
    return client


DOTTED = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*")


def load_plugins(paths):
    """Imports the modules that register more trackers. They run with the harness's rights: list only your own.

    An entry is a `.py` file, a directory with an `__init__.py` (its parent goes on `sys.path`, the package is
    imported by its folder name) or the dotted name of an importable module.
    """
    for raw in paths or ():
        entry = str(raw)
        path = Path(entry).expanduser()
        try:
            if path.is_file() and path.suffix == ".py":
                spec = importlib.util.spec_from_file_location(f"harness_tracker_{path.stem}", path)
                if spec is None or spec.loader is None:
                    raise TrackerError(f"tracker module {entry!r} cannot be loaded")
                spec.loader.exec_module(importlib.util.module_from_spec(spec))
            elif path.is_dir():
                if not (path / "__init__.py").is_file():
                    raise TrackerError(f"tracker module {entry!r} is a directory without an __init__.py")
                folder = path.resolve()
                parent = str(folder.parent)
                loaded = sys.modules.get(folder.name)
                if loaded is not None and folder not in [Path(p).resolve() for p in getattr(loaded, "__path__", ())]:
                    for name in [n for n in sys.modules if n == folder.name or n.startswith(f"{folder.name}.")]:
                        del sys.modules[name]       # another package of that name is loaded: the listed folder wins
                if parent in sys.path:
                    sys.path.remove(parent)
                sys.path.insert(0, parent)
                importlib.import_module(folder.name)
            elif DOTTED.fullmatch(entry):
                importlib.import_module(entry)
            else:
                raise TrackerError(f"tracker module {entry!r} is not a .py file, a package directory or a module name")
        except ImportError as error:
            raise TrackerError(f"tracker module {entry!r} cannot be imported: {error}") from error


CLOSE_REASONS = ("completed", "not_planned")


def close_reason(reason):
    """`reason` when it is one of the two ways a card is closed (`completed`, `not_planned`), else a refusal."""
    if reason not in CLOSE_REASONS:
        raise TrackerError(f"a card is closed as one of {', '.join(CLOSE_REASONS)}, not {reason!r}")
    return reason
