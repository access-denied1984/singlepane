"""The registry of tracker clients.

A tracker is an object with `issue(n)`, `comment(n, text)`, `close(n)`, `create(title, body)`, `edit(n, body)`;
optional: `rename(n, title)`, `block(blocker, blocked)`, `url(n)`, and `container(ref)` / `members(ref)` for a group of
cards (an epic). A new tracker is a factory registered by name: `@register("name")` on a function
`factory(project) -> tracker`, in a module the machine file lists under `trackers = [...]`; the core never
names a tracker. The adapters shipped with the harness are listed in `BUILTIN` by name and module and imported on
the first `build` that asks for them.
"""
import importlib
import importlib.util
from pathlib import Path


class TrackerError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


FACTORIES = {}
BUILTIN = {"forgejo": "agent_harness.adapters.forgejo.client", "acmetrack": "agent_harness.adapters.acmetrack.client"}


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
    return FACTORIES[project.tracker](project)


def load_plugins(paths):
    """Imports the modules that register more trackers. They run with the harness's rights: list only your own."""
    for raw in paths or ():
        path = Path(raw).expanduser()
        spec = importlib.util.spec_from_file_location(f"harness_tracker_{path.stem}", path)
        if spec is None or spec.loader is None or not path.is_file():
            raise TrackerError(f"tracker module {path} cannot be loaded")
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
