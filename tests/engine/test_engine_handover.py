"""The engine's side of the handover: it serves only a repository with `engine = "new"`; and the forbidden-words check of
every outside write of a repository with `public = true` (vataga/engine/guard.py)."""
from vataga import shipped
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from vataga.engine import daemon, guard, inbox, run, settings
from vataga.engine.decisions import Step
from vataga.engine.journal import Journal
from vataga.engine.ports import Task


def sibling(name):
    spec = importlib.util.spec_from_file_location(f"_sibling_{name}", Path(__file__).with_name(f"{name}.py"))
    module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runs = sibling("test_run")


def machine(tmp_path, text):
    (tmp_path / "machine.toml").write_text("")
    (tmp_path / "engine.toml").write_text(text)
    return tmp_path / "machine.toml"


# ---- the setting

def test_engine_new_is_a_machine_key_and_public_a_repository_key(tmp_path):
    loaded = settings.load("demo", machine(tmp_path, '[repositories.demo]\nengine = "new"\npublic = true\n'), shipped=shipped.DIR)
    assert settings.handed_over(loaded, "demo") and loaded.value("repositories.demo.public") is True
    assert not settings.handed_over(loaded, "other")


def test_engine_accepts_only_new(tmp_path):
    with pytest.raises(settings.SettingsError, match="repositories.demo.engine"):
        settings.load("demo", machine(tmp_path, '[repositories.demo]\nengine = "old"\n'), shipped=shipped.DIR)


def test_engine_is_refused_in_the_settings_repository(tmp_path, monkeypatch):
    repo = tmp_path / "cfg"
    (repo / "engine").mkdir(parents=True)
    (repo / "engine" / "demo.toml").write_text('engine = "new"\n')
    (tmp_path / "machine.toml").write_text("")
    monkeypatch.setenv(settings.ENV_CONFIG, str(repo))
    with pytest.raises(settings.SettingsError, match="engine"):
        settings.load("demo", tmp_path / "machine.toml", shipped=shipped.DIR)


# ---- the refusal

def test_the_engine_refuses_a_repository_not_handed_over(tmp_path):
    loaded = settings.load("demo", machine(tmp_path, '[repositories.demo]\ntracker = "github:a/demo"\n'), shipped=shipped.DIR)
    with pytest.raises(settings.NotHandedOver, match="demo"):
        run.connect(loaded, "demo")


def test_the_daemon_serves_only_the_repositories_handed_over(tmp_path):
    file = machine(tmp_path, '[repositories.a]\nengine = "new"\ntracker = "github:x/a"\n'
                             '[repositories.b]\ntracker = "github:x/b"\n')
    connected = []
    found = daemon.Daemon(file, state=tmp_path / "state", log=lambda text: None,
                          connect=lambda loaded, repository: connected.append(repository) or None)
    found.engines()
    assert connected == ["a"]


# ---- forbidden words

TERMS = ["quuxbert"]
LOADED_PUBLIC = None


def public(tmp_path, terms=TERMS, script=None, title="calc: add power"):
    world, agent, engine = runs.build(tmp_path, script or runs.SCRIPT)
    guard.protect(engine, lambda: terms)
    return world, agent, engine


def at_open_pr(tmp_path, world, agent, engine):
    runs.drive(engine, 14)


def test_a_pr_body_with_a_forbidden_word_is_refused_and_the_owner_asked(tmp_path):
    world, agent, engine = public(tmp_path)
    engine.tracker.inner.task = lambda number: Task(number, "calc: add Quuxbert power", "open", world.status,
                                                                 "https://t/7", "the body")
    runs.drive(engine, 14)
    outcome = runs.engine_step(engine)
    assert outcome.decision == Step("open PR") and outcome.result is None and "forbidden" in outcome.note
    assert world.created == 0 and world.opened is None                  # nothing was written to the code host
    asked = inbox.open_ask(Journal(runs.REPOSITORY, runs.NUMBER, tmp_path / "state").read())
    assert asked["asked"] == "open PR: forbidden word" and asked["source"] == guard.SOURCE
    assert "quuxbert" not in str(asked).lower()                         # the word itself is not repeated


def test_a_pr_body_alone_with_a_forbidden_word_is_refused(tmp_path):
    world, agent, engine = public(tmp_path)         # the body is the title and the task's URL: only the URL holds the word
    engine.tracker.inner.task = lambda number: Task(number, "calc: add power", "open", world.status, "https://t/quuxbert", "")
    runs.drive(engine, 14)
    outcome = runs.engine_step(engine)
    assert outcome.result is None and "PR body" in outcome.note and world.opened is None


def test_a_pr_body_without_one_is_written(tmp_path):
    world, agent, engine = public(tmp_path)
    runs.drive(engine, 15)
    assert world.created == 1


def test_a_repository_not_public_is_not_checked(tmp_path):
    world, agent, engine = runs.build(tmp_path, runs.SCRIPT)
    engine.tracker.task = lambda number: Task(number, "calc: Quuxbert", "open", world.status, "https://t/7", "")
    runs.drive(engine, 15)
    assert world.created == 1


def test_the_daemon_does_not_step_a_task_that_waits_for_the_owner_on_a_forbidden_word(tmp_path):
    entries = [{"asked": "open PR: forbidden word", "options": {}, "head": "h", "source": guard.SOURCE}]
    assert daemon.gave_up(entries)


def test_a_commit_message_with_a_forbidden_word_is_not_pushed(tmp_path):
    world, agent, engine = public(tmp_path)
    runs.drive(engine, 3)
    engine.git.inner.outgoing = lambda folder, expected: ["calc: add power", "fix the Quuxbert case"]
    runs.engine_step(engine)                                           # the worker starts
    assert runs.engine_step(engine).result == "done"                   # its result: nothing is pushed by it
    outcome = runs.engine_step(engine)                                 # the step `push`: refused
    assert outcome.decision == Step("push") and outcome.result is None and "commit message" in outcome.note
    assert world.remote.get(world.branch) is None    # the worker's commit was not pushed
    assert inbox.open_ask(Journal(runs.REPOSITORY, runs.NUMBER, tmp_path / "state").read())["asked"] == "push: forbidden word"


def test_a_status_with_a_forbidden_word_is_not_set(tmp_path):
    world, agent, engine = public(tmp_path, terms=["taken"])
    outcome = runs.engine_step(engine)
    assert outcome.result is None and world.statuses == []


def test_a_closing_reason_with_a_forbidden_word_is_not_written(tmp_path):
    world, agent, engine = public(tmp_path, terms=["completed"])
    with pytest.raises(guard.Forbidden):
        engine.tracker.close(7, "completed")
    assert not world.closed


def test_a_missing_deny_list_refuses_every_write(tmp_path, monkeypatch):
    monkeypatch.setenv("VATAGA_DENY_TERMS", str(tmp_path / "nope.txt"))
    world, agent, engine = runs.build(tmp_path, runs.SCRIPT)
    guard.protect(engine)
    outcome = runs.engine_step(engine)
    assert outcome.result is None and world.statuses == []


def test_find_text_names_the_terms_found_ignoring_case():
    from vataga.common import deny_terms
    assert deny_terms.find_text("A Quuxbert here", ["quuxbert", "zork"]) == ["quuxbert"]
    assert deny_terms.find_text("clean", ["quuxbert"]) == []


def test_a_review_with_a_forbidden_word_is_not_posted(tmp_path):
    from vataga.engine import guard as g

    class Inner:
        posted = []

        def post_review(self, pr, head, draft, marker):
            self.posted.append(draft)
            return "1"
    host = g.Host(Inner(), g.Guard(lambda: ["quuxbert"]))
    for draft in ({"event": "COMMENT", "body": "a Quuxbert"}, {"event": "COMMENT", "body": "ok", "comments": [{"body": "quuxbert"}]}):
        with pytest.raises(g.Forbidden):
            host.post_review(1, "h", draft, "m")
    assert Inner.posted == []
    assert host.post_review(1, "h", {"event": "COMMENT", "body": "fine"}, "m") == "1"
