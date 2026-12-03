"""The registry of tracker clients.

A tracker is an object with `issue(n)`, `comment(n, text)`, `close(n)`, `create(title, body)`, `edit(n, body)`;
optional: `rename(n, title)`, `block(blocker, blocked)`, `url(n)`, and `container(ref)` / `members(ref)` for a group of
cards (an epic), and `split_card(n, title, body, cards, key)`: the write of a split (see `Tracker.split_card`). A new tracker is a factory registered by name: `@register("name")` on a function
`factory(project) -> tracker`, in a module the machine file lists under `trackers = [...]`; the core never
names a tracker. The adapter shipped with the harness is listed in `BUILTIN` by name and module and imported on
the first `build` that asks for it. A machine file that lists a plugin under `trackers` registers it first.
"""
import importlib
import importlib.util
import re
import sys
from pathlib import Path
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
    def create(self, title: str, body: str, epic: str | None = None) -> int: ...
    def create_group(self, title: str, body: str) -> str: ...
    def edit(self, number: int, body: str) -> None: ...
    def rename(self, number: int, title: str) -> None: ...
    def close(self, number: int) -> None: ...
    def comment(self, number: int, text: str) -> dict[str, Any]: ...
    def set_status(self, number: int, status: str) -> None: ...
    def block(self, blocker: int, blocked: int) -> None: ...
    def split_card(self, number: int, title: str | None, body: str, cards: list[dict[str, Any]],
                   key: str) -> list[int]:
        """Optional. Writes the split of card `number`: its body becomes `body` (and its title `title` when given),
        and each of `cards` (`{title, body, blocked_by}`; `blocked_by` lists 1-based positions of earlier cards)
        becomes a new card in the same group as `number`, blocked by `number` and by the cards it names. Returns the
        numbers of the new cards in order. Safe to repeat after any failure: a card already made for `key` (found by
        reading the tracker) is reused, never made twice. Raises `SplitRefused` when the tracker refuses the text of a
        card; a client that cannot write a split has no such method."""
        ...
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


class TrackerError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class SplitRefused(TrackerError):
    """The tracker refused a card of a split (its rules for the text, the group or the blockers): repeating the same
    split cannot help."""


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
