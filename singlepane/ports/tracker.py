"""The registry of tracker clients.

A tracker is an object with `issue(n)`, `comment(n, text)`, `close(n)`, `create(title, body)`, `edit(n, body)`;
optional: `rename(n, title)`, `block(blocker, blocked)`, `url(n)`, and `container(ref)` / `members(ref)` for a group of
cards (an epic). A new tracker is a factory registered by name: `@register("name")` on a function
`factory(project) -> tracker`, in a module the machine file lists under `trackers = [...]`; the core never
names a tracker. The adapters shipped with the harness are listed in `BUILTIN` by name and module and imported on
the first `build` that asks for them. Transitional (removed by HAR.60): `acmetrack` is the package `singlepane_acmetrack`;
when it is not importable, `build` imports it from the folder named in `BUNDLED` (`extras/singlepane-acmetrack` of this
clone). A machine file that lists the plugin under `trackers` registers it first, so that entry wins.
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


FACTORIES = {}
BUILTIN = {"forgejo": "singlepane.adapters.forgejo.client", "acmetrack": "singlepane_acmetrack"}
CLONE = Path(__file__).resolve().parent.parent.parent
BUNDLED = {"acmetrack": CLONE / "extras" / "singlepane-acmetrack"}      # transitional, with the `acmetrack` entry: HAR.60 removes both


def register(name):
    def decorate(factory):
        FACTORIES[name] = factory
        return factory
    return decorate


def import_builtin(name):
    """Imports the module of a built-in tracker; one with a folder in `BUNDLED` is looked for there when it is not importable."""
    module = BUILTIN[name]
    try:
        importlib.import_module(module)       # registers its factory
    except ModuleNotFoundError as error:
        folder = BUNDLED.get(name)
        if error.name != module or folder is None:
            raise
        if str(folder) not in sys.path:
            sys.path.append(str(folder))
        try:
            importlib.import_module(module)
        except ModuleNotFoundError as missing:
            raise TrackerError(f"tracker {name!r}: module {module!r} is not importable and not in {folder}") from missing


def build(project):
    """The tracker client of a project, from the factory registered under its `tracker` name."""
    if project.tracker not in FACTORIES and project.tracker in BUILTIN:
        import_builtin(project.tracker)
    if project.tracker not in FACTORIES:
        raise TrackerError(f"project {project.name}: tracker {project.tracker!r} is not registered "
                           f"(known: {', '.join(sorted({*FACTORIES, *BUILTIN}))}); list its module under `trackers` in the machine file")
    return FACTORIES[project.tracker](project)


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
