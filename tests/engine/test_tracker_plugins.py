"""Trackers outside the core: an adapter registered under the entry-point group `vataga.engine.trackers` is found
by the `tracker` value of `[repositories.<name>]` and used through the engine's `Tracker` port, read-only to probe.

The fake plugin is a real distribution: a temporary `dist-info` with an `entry_points.txt` on `sys.path`, found by
`importlib.metadata` as an installed plugin is.
"""
from vataga import shipped
import sys

import pytest

from vataga import cli
from vataga.engine import ports, settings, trackers
from vataga.engine.adapters import github

PLUGIN = '''
from vataga.engine.ports import Epic, QueueEntry, Task

CALLS = []


class FakeTracker:
    def __init__(self, repository):
        self.repository = repository

    def task(self, number):
        CALLS.append(("task", number))
        return Task(number, f"fake {number}", "open", "ready", f"fake://{number}", "body")

    def queue(self):
        CALLS.append(("queue",))
        return [QueueEntry("task", task=Task(1, "one", "open", "ready")), QueueEntry("task", task=Task(2, "two", "open", "ready"))]

    def set_status(self, number, event):
        CALLS.append(("set_status", number, event))
        return True

    def blockers(self, number):
        CALLS.append(("blockers", number))
        return [9]

    def close(self, number, reason):
        CALLS.append(("close", number, reason))
        return True

    def closing_reference(self, number):
        return ""

    def epic(self, id):
        return Epic(id, "epic", "open", "ready")

    def epic_tasks(self, id):
        return []

    def epic_of(self, number):
        return None

    def set_epic_status(self, id, event):
        CALLS.append(("set_epic_status", id, event))
        return True

    def close_epic(self, id, reason):
        CALLS.append(("close_epic", id, reason))
        return True

    def add_blocker(self, number, blocker):
        CALLS.append(("add_blocker", number, blocker))
        return True

    def blocking(self, number):
        return []

    def split(self, number, tasks):
        CALLS.append(("split", number))
        return []


def connect(settings, repository):
    return FakeTracker(repository)
'''


def install(tmp_path, monkeypatch, name="fakeplug", target="fake_engine_plugin:connect", module=PLUGIN, dist_name="fake_engine_plugin"):
    (tmp_path / "fake_engine_plugin.py").write_text(module)
    dist = tmp_path / f"{dist_name}-0.1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: 0.1\n")
    (dist / "entry_points.txt").write_text(f"[vataga.engine.trackers]\n{name} = {target}\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "fake_engine_plugin", raising=False)
    return __import__("fake_engine_plugin") if module is PLUGIN else None


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    config = tmp_path / "config"
    config.mkdir()
    (config / "engine.toml").write_text('[repositories.outside]\nengine = "new"\ntracker = "fakeplug:project-x"\nbase = "master"\n'
                                        '[repositories.inside]\ntracker = "github:o/r"\n'
                                        '[repositories.missing]\ntracker = "nosuch:x"\n')
    return config / "machine.toml"


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    plugin_dir = tmp_path / "site"
    plugin_dir.mkdir()
    module = install(plugin_dir, monkeypatch)
    module.CALLS.clear()
    return module


def test_a_plugin_registered_through_the_entry_point_is_found_and_used(home, plugin):
    loaded = settings.load("outside", home, shipped=shipped.DIR)
    tracker = trackers.connect_tracker(loaded, "outside")
    assert type(tracker).__name__ == "FakeTracker" and tracker.repository == "outside"
    assert tracker.task(5) == ports.Task(5, "fake 5", "open", "ready", "fake://5", "body")
    assert [entry.task.number for entry in tracker.queue()] == [1, 2]


def test_the_plugin_is_found_by_the_name_before_the_colon(home, plugin):
    assert trackers.tracker_name(settings.load("outside", home, shipped=shipped.DIR), "outside") == "fakeplug"
    assert trackers.tracker_name(settings.load("inside", home, shipped=shipped.DIR), "inside") == "github"


def test_a_github_tracker_does_not_need_a_plugin(home, monkeypatch):
    monkeypatch.setattr(github, "token_of", lambda path: "t0ken")
    tracker = trackers.connect_tracker(settings.load("inside", home, shipped=shipped.DIR), "inside")
    assert isinstance(tracker, github.GitHubTracker) and tracker.repo == "o/r"


def test_an_unknown_tracker_names_what_is_registered(home, plugin):
    with pytest.raises(trackers.TrackerPluginError, match=r"nosuch.*fakeplug"):
        trackers.connect_tracker(settings.load("missing", home, shipped=shipped.DIR), "missing")


def test_no_plugin_registered_says_so(home, tmp_path, monkeypatch):
    monkeypatch.setattr(trackers, "entry_points_of", lambda: [])
    with pytest.raises(trackers.TrackerPluginError, match="none registered"):
        trackers.connect_tracker(settings.load("missing", home, shipped=shipped.DIR), "missing")


def test_a_plugin_that_does_not_load_is_a_plugin_error(home, tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, target="fake_engine_plugin:nope")
    with pytest.raises(trackers.TrackerPluginError, match="fakeplug.*cannot be loaded"):
        trackers.connect_tracker(settings.load("outside", home, shipped=shipped.DIR), "outside")


def test_a_plugin_that_returns_no_tracker_is_refused(home, tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, module="def connect(settings, repository):\n    return object()\n")
    with pytest.raises(trackers.TrackerPluginError, match=r"fakeplug.*task, queue, set_status, blockers, add_blocker, blocking, close, closing_reference, epic, epic_tasks, epic_of, set_epic_status, close_epic, split"):
        trackers.connect_tracker(settings.load("outside", home, shipped=shipped.DIR), "outside")


def test_two_plugins_with_one_name_are_refused(home, plugin, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    install(other, monkeypatch, module=PLUGIN + "\n# second\n", dist_name="other_plugin")
    with pytest.raises(trackers.TrackerPluginError, match="more than one"):
        trackers.connect_tracker(settings.load("outside", home, shipped=shipped.DIR), "outside")


# ---- the read-only probe

def test_the_probe_reads_the_list_one_task_and_blockers_and_writes_nothing(home, plugin):
    result = trackers.probe(settings.load("outside", home, shipped=shipped.DIR), "outside", 7)
    assert [entry.task.number for entry in result.queue] == [1, 2]
    assert result.task.title == "fake 7" and result.blockers == [9]
    assert plugin.CALLS == [("queue",), ("task", 7), ("blockers", 7)]


def test_the_probe_hands_the_plugin_no_way_to_write(home, plugin):
    guard = trackers.ReadOnly(trackers.connect_tracker(settings.load("outside", home, shipped=shipped.DIR), "outside"))
    with pytest.raises(trackers.TrackerPluginError, match="read-only"):
        guard.set_status(1, "taken")
    assert ("set_status", 1, "taken") not in plugin.CALLS
    with pytest.raises(trackers.TrackerPluginError):
        guard.close(1, "completed")
    assert all(call[0] != "close" for call in plugin.CALLS)


def test_the_probe_command_prints_the_three_reads(home, plugin, capsys):
    code = cli.run(["--config", str(home), "engine", "tracker", "outside#7"])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert "queue: #1 one, #2 two" in out.out
    assert "task: #7 fake 7 (open, status ready)" in out.out
    assert "blockers: #9" in out.out
    assert all(call[0] != "set_status" for call in plugin.CALLS)


def test_the_probe_command_with_an_unknown_tracker_fails_cleanly(home, plugin, capsys):
    assert cli.run(["--config", str(home), "engine", "tracker", "missing#7"]) == 1
    assert "nosuch" in capsys.readouterr().err


def test_the_engine_is_built_on_a_plugin_tracker(home, plugin, monkeypatch):
    from vataga.engine import run as engine_run
    monkeypatch.setattr(github, "token_of", lambda path: "t0ken")
    monkeypatch.setattr(github, "slug_of", lambda loaded, repository: "o/r")
    from vataga.engine.adapters import git
    monkeypatch.setattr(git, "connect", lambda loaded, repository, host=None: object())
    engine = engine_run.connect(settings.load("outside", home, shipped=shipped.DIR), "outside")
    assert type(engine.tracker).__name__ == "FakeTracker"


def test_the_read_only_tracker_passes_the_mention_reads():
    class Inner:
        def mentions(self, me, since):
            return [("m", me, since)]

        def mention(self, id):
            return id
    tracker = trackers.ReadOnly(Inner())
    assert tracker.mentions("me", "s") == [("m", "me", "s")] and tracker.mention("issue-5") == "issue-5"


def test_the_tracker_kind_comes_from_repository_defaults_when_the_repository_sets_none(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    config = tmp_path / "config"
    config.mkdir()
    (config / "engine.toml").write_text('[adapters.file]\ncommand = ["node", "x.js"]\n[repository_defaults]\ntracker = "process:file"\n'
                                        '[repositories.bare]\nbase = "master"\n'
                                        '[repositories.own]\ntracker = "github:o/r"\n')
    loaded = settings.load("bare", config / "machine.toml", shipped=shipped.DIR)
    assert trackers.tracker_name(loaded, "bare") == "process"
    assert trackers.tracker_name(loaded, "own") == "github"
