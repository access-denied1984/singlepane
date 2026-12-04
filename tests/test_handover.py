"""The repository handover, seen from the old code: a repository with `[repositories.<name>] engine = "new"` in the machine's
engine.toml is served by the engine, so the old queue, PR-fix queue and event inbox leave it alone."""
import pytest

from singlepane.core import events, handover, pr_fix_queue, queue_dispatch, queue_rule, queue_store


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A home whose machine folder holds an engine.toml handing `handed` over (and `kept` not)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(handover, "tables", handover.read_tables)
    folder = tmp_path / ".config" / "singlepane"
    folder.mkdir(parents=True)
    (folder / "engine.toml").write_text('[repositories.handed]\nengine = "new"\npath = "/work/handed"\n'
                                        '[repositories.kept]\ntracker = "github:a/kept"\n')
    return folder


def test_the_reader_names_the_repositories_with_engine_new(machine):
    assert handover.handed_over("handed") and not handover.handed_over("kept") and not handover.handed_over("other")


def test_a_repository_is_also_found_by_its_path(machine):
    assert handover.handed_over("old-project-name", repo="/work/handed")
    assert not handover.handed_over("old-project-name", repo="/work/elsewhere")


def test_no_engine_file_hands_nothing_over(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(handover, "tables", handover.read_tables)
    assert not handover.handed_over("handed")


def test_a_broken_engine_file_is_an_error_not_a_silent_no(machine):
    (machine / "engine.toml").write_text("[repositories.handed\n")
    with pytest.raises(ValueError):
        handover.handed_over("handed")


def test_the_old_queue_does_not_start_a_handed_over_repository(machine, tmp_path):
    store = queue_store.Store(tmp_path / "queue.json")
    store.add("card", "handed", 1, {"n": 1}, now=1.0)
    store.add("card", "kept", 2, {"n": 2}, now=2.0)
    started = []
    facts = queue_rule.Facts(settings={}, machine_limit=5, project_limits={})
    queue_dispatch.Filler(store, facts, lambda entry: started.append(entry["project"]) or "run", clock=lambda: 10.0).fill()
    assert started == ["kept"]
    assert {e["project"]: e["state"] for e in store.entries()}["handed"] == "queued"


def test_the_pr_fix_queue_starts_nothing_for_a_handed_over_repository(machine):
    feedback = {5: {"threads": [{"id": "t1", "comments": {"nodes": [{"databaseId": 1, "author": {"login": "alena"},
                                                                       "createdAt": "2026-12-01"}]}}]}}
    args = ([5], feedback.get, "me", {}, lambda number: None)
    assert pr_fix_queue.pending(*args, project="handed")[0] == []
    assert pr_fix_queue.pending(*args, project="kept")[0] == [5]


def test_the_event_inbox_leaves_the_events_of_a_handed_over_repository(machine, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    for project in ("handed", "kept"):
        events.append(state, events.event("test", "run.resume", project, "card:1", {"generation": "g"},
                                          observed_at="2026-12-02T10:00:00+00:00"))
    seen = []
    handlers = {kind: (lambda record: seen.append(record["project"])) for kind in events.KINDS}
    limits = __import__("singlepane.settings.workflow", fromlist=["build"]).build().limits.events
    events.dispatch([state], handlers, limits_of=lambda _: limits, now=lambda: 1_800_000_000.0)
    assert seen == ["kept"]


# ---- the machine file of the command

@pytest.fixture
def elsewhere(tmp_path, monkeypatch):
    """The default machine folder (HOME) hands nothing over; a machine file elsewhere (`--config`) hands `handed` over."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(handover, "tables", handover.read_tables)
    monkeypatch.setattr(handover, "current", None)
    folder = tmp_path / "other"
    folder.mkdir()
    (folder / "machine.toml").write_text("")
    (folder / "engine.toml").write_text('[repositories.handed]\nengine = "new"\n')
    return folder / "machine.toml"


def test_the_reader_takes_the_machine_file_the_command_uses(elsewhere):
    assert not handover.handed_over("handed")               # no machine file named: the default folder, which hands nothing over
    handover.use(elsewhere)
    assert handover.handed_over("handed") and not handover.handed_over("kept")


def test_the_old_queue_with_a_config_elsewhere_does_not_start_a_handed_over_repository(elsewhere, tmp_path):
    handover.use(elsewhere)
    store = queue_store.Store(tmp_path / "queue.json")
    store.add("card", "handed", 1, {"n": 1}, now=1.0)
    started = []
    facts = queue_rule.Facts(settings={}, machine_limit=5, project_limits={})
    queue_dispatch.Filler(store, facts, lambda entry: started.append(entry["project"]) or "run", clock=lambda: 10.0).fill()
    assert started == []


def test_every_command_names_its_config_to_the_reader(elsewhere, capsys):
    from singlepane import cli
    cli.run(["--config", str(elsewhere), "engine", "settings", "show", "handed"])
    assert handover.handed_over("handed")
