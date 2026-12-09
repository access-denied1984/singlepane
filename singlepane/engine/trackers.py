"""Which tracker serves a repository: GitHub's, or a plugin registered under the entry-point group
`singlepane.engine.trackers`. The plugin's name is the part of `[repositories.<name>] tracker = "<plugin>:<rest>"`
before the colon; the core finds it by that name and never imports a plugin otherwise (contract: `docs/engine-trackers.md`).
"""
from dataclasses import dataclass
from importlib import metadata

from ..ports.tracker import TrackerError
from . import bridge
from .adapters import forgejo, github

GROUP = "singlepane.engine.trackers"
BUILT_IN = "github"
PROCESS = "process"     # `tracker = "process:<name>"`: the adapter `[adapters.<name>]`, a program the bridge starts (bridge.py)
TRACKERS = {"github": lambda settings, repository: github.connect(settings, repository)[0],
            "forgejo": forgejo.connect_tracker}      # the trackers the engine ships, by the name before the colon of `tracker`
HOSTS = {"github": github.connect_host, "forgejo": forgejo.connect_host}      # the code hosts the engine ships, by the value of `code_host` (`process:<name>` is the bridge's)
METHODS = ("task", "queue", "set_status", "blockers", "add_blocker", "blocking", "close", "closing_reference", "epic", "epic_tasks", "epic_of", "set_epic_status", "close_epic", "split")      # the `ports.Tracker` port


class TrackerPluginError(TrackerError):
    """A tracker plugin is missing, broken, or does not keep the contract."""


def entry_points_of():
    """The registered tracker plugins (tests replace this)."""
    return list(metadata.entry_points(group=GROUP))


def tracker_name(settings, repository):
    """The tracker kind of `repository`: the `tracker` setting up to its colon; GitHub when it is unset."""
    return (settings.repository_value(repository, "tracker") or "").partition(":")[0] or BUILT_IN


def connect_tracker(settings, repository):
    """The `Tracker` of `repository`: one the engine ships (`TRACKERS`), or the plugin registered under its tracker name."""
    name = tracker_name(settings, repository)
    if name == PROCESS:
        adapter = (settings.repository_value(repository, "tracker") or "").partition(":")[2]
        return bridge.connect_tracker(settings, adapter, repository)
    if name in TRACKERS:
        return TRACKERS[name](settings, repository)
    found = [entry for entry in entry_points_of() if entry.name == name]
    if not found:
        known = ", ".join(sorted({entry.name for entry in entry_points_of()})) or "none registered"
        raise TrackerPluginError(f"engine: repositories.{repository}.tracker names {name!r}, which is not a tracker plugin "
                                 f"(group {GROUP}; known: {known})")
    if len(found) > 1:
        raise TrackerPluginError(f"engine: more than one tracker plugin is registered as {name!r}: "
                                 + ", ".join(entry.value for entry in found))
    try:
        factory = found[0].load()
    except Exception as error:      # a plugin may fail in any way while importing
        raise TrackerPluginError(f"engine: the tracker plugin {name!r} cannot be loaded: {error!r}") from error
    tracker = factory(settings, repository)
    if not all(callable(getattr(tracker, method, None)) for method in METHODS):
        raise TrackerPluginError(f"engine: the tracker plugin {name!r} returned no tracker: it needs {', '.join(METHODS)}")
    return tracker


def host_name(settings, repository):
    """The `code_host` of `repository`; GitHub when it is unset."""
    return settings.repository_value(repository, "code_host") or BUILT_IN


def connect_host(settings, repository):
    """The code host of `repository`: one of `HOSTS`, or the adapter `process:<name>` (bridge.py), whichever tracker serves its tasks."""
    name = host_name(settings, repository)
    if name.startswith(f"{PROCESS}:"):
        return bridge.connect_host(settings, name.partition(":")[2], repository)
    if name not in HOSTS:
        raise TrackerPluginError(f"engine: repositories.{repository}.code_host names {name!r}, which is not a code host "
                                 f"(known: {', '.join([*HOSTS, f'{PROCESS}:<name>'])})")
    return HOSTS[name](settings, repository)


def host_supports(settings, repository):
    """The methods of the repository's code host when it says them (`supports()`; `process:<name>`: its `hello`), else None: every method is taken to
    be there (GitHub) or the host cannot be asked (the repository's own connect then reports why)."""
    name = host_name(settings, repository)
    if name == BUILT_IN:
        return None
    try:
        if name.startswith(f"{PROCESS}:"):
            return bridge.connect_host(settings, name.partition(":")[2], repository).supports()
        return HOSTS[name](settings, repository).supports()
    except Exception:
        return None


def connect(settings, repository):
    """The tracker and the code host of `repository`."""
    if tracker_name(settings, repository) == BUILT_IN and host_name(settings, repository) == BUILT_IN:
        return github.connect(settings, repository)
    return connect_tracker(settings, repository), connect_host(settings, repository)


class ReadOnly:
    """A tracker that only reads: a write is refused before it reaches the plugin."""

    def __init__(self, tracker):
        self.tracker = tracker

    def task(self, number):
        return self.tracker.task(number)

    def queue(self):
        return self.tracker.queue()

    def epic(self, id):
        return self.tracker.epic(id)

    def blockers(self, number):
        return self.tracker.blockers(number)

    def blocking(self, number):
        return self.tracker.blocking(number)

    def closing_reference(self, number):
        return self.tracker.closing_reference(number)

    def epic_tasks(self, id):
        return self.tracker.epic_tasks(id)

    def epic_of(self, number):
        return self.tracker.epic_of(number)

    def open_labelled(self, label):
        return self.tracker.open_labelled(label)

    def mentions(self, me, since):
        return self.tracker.mentions(me, since)

    def mention(self, id):
        return self.tracker.mention(id)

    def split(self, number, tasks):
        raise TrackerPluginError("engine: the tracker probe is read-only; a task is not split")

    def create_task(self, title, body, labels=()):
        raise TrackerPluginError("engine: the tracker probe is read-only; a task is not created")

    def comment(self, number, text):
        raise TrackerPluginError("engine: the tracker probe is read-only; a task is not commented")

    def attach(self, parent, child):
        raise TrackerPluginError("engine: the tracker probe is read-only; a task is not attached")

    def add_blocker(self, number, blocker):
        raise TrackerPluginError("engine: the tracker probe is read-only; a blocker is not added")

    def set_status(self, number, event):
        raise TrackerPluginError("engine: the tracker probe is read-only; a status is not set")

    def close(self, number, reason):
        raise TrackerPluginError("engine: the tracker probe is read-only; a task is not closed")

    def set_epic_status(self, id, event):
        raise TrackerPluginError("engine: the tracker probe is read-only; a status is not set")

    def close_epic(self, id, reason):
        raise TrackerPluginError("engine: the tracker probe is read-only; an epic is not closed")


@dataclass(frozen=True)
class Probe:
    queue: list
    task: object
    blockers: list


def probe(settings, repository, number):
    """The task list, one task and its blockers, read from the repository's tracker; nothing is written."""
    tracker = ReadOnly(connect_tracker(settings, repository))
    return Probe(tracker.queue(), tracker.task(number), tracker.blockers(number))
