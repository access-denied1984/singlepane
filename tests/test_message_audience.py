from types import SimpleNamespace

import pytest

from agent_harness.core import language
from agent_harness.settings import config


def test_item_question_is_a_catalog_message(monkeypatch, tmp_path):
    from agent_harness.core import item_gate, kanban_run
    monkeypatch.setattr(kanban_run, "save", lambda *args: None)
    sent = []
    state = {"ref": "S-1", "title": "Title"}
    item_gate.to_owner(tmp_path, state, sent.append, {"waiting": [{"id": "i"}]}, "waiting")
    assert isinstance(sent[0], language.Text)
    assert sent[0].key == "item_gate_question"
    assert "i" in sent[0]


def test_catalog_has_explicit_audiences():
    for catalog in language.CATALOG.values():
        assert catalog.keys() == language.AUDIENCE.keys()
    assert set(language.AUDIENCE.values()) <= {"info", "owner", "orchestrator"}
    assert language.AUDIENCE["ld_stop"] == "orchestrator"
    assert language.AUDIENCE["ld_wait"] == "info"
    assert language.AUDIENCE["approval_message"] == "owner"
    assert language.AUDIENCE["ask_hermes"] == "owner"
    assert language.AUDIENCE["item_gate_question"] == "owner"


def test_render_and_localized_preserve_outer_identity_and_fields():
    inner = language.say("sync_conflict")
    text = language.say("sync_started", number=1, title="T", base="main", why=inner)
    sent = []
    language.localized(sent.append, "en")(text)
    assert isinstance(sent[0], language.Text)
    assert sent[0].key == "sync_started"
    assert sent[0].fields == text.fields
    assert "conflict" in sent[0]
    assert language.audience(sent[0], None) == language.AUDIENCE["sync_started"]
    assert language.render(sent[0], "ru") == text


@pytest.mark.parametrize("project_language,machine_language", [("en", "ru"), ("ru", "en")])
def test_project_language_survives_owner_delivery(monkeypatch, project_language, machine_language):
    from agent_harness import cli

    commands = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kwargs: commands.append(argv) or SimpleNamespace(returncode=0))
    machine = SimpleNamespace(language={"owner": machine_language}, owner_channel="telegram")
    project = SimpleNamespace(language={"owner": project_language})
    text = language.say("item_gate_question", ref="S-1", title="Title", names="item")
    cli.owner_in(cli.notifier(machine), project)(text)
    assert commands[0][-1] == language.render(text, project_language)


def test_audience_uses_outer_key_and_project_overrides():
    text = language.say("ld_wait", ref="R", title="T", why=language.say("ld_owner_word", branch="b", target="m", head="h"))
    assert language.audience(text, None) == "info"
    assert language.audience(text, SimpleNamespace(messages={"ld_wait": "owner"})) == "owner"
    assert language.audience("plain CLI text", None) == "owner"


@pytest.mark.parametrize("bad", ["owner", {"unknown": "info"}, {"ld_stop": "nobody"}, {"ld_stop": []}, {"ask_hermes": "info"}, {"ask_hermes": "owner"}])
def test_invalid_overrides_are_rejected(bad):
    with pytest.raises(config.ConfigError, match="messages"):
        config.message_settings(bad)


def test_project_file_overrides_load_and_invalid_layers_are_rejected(tmp_path):
    root = tmp_path / "config"
    (root / "projects").mkdir(parents=True)
    (root / "harness.toml").write_text("")
    project_file = root / "projects" / "sample.toml"
    project_file.write_text('[messages]\nld_stop = "owner"\nld_wait = "info"\n')
    machine = tmp_path / "machine.toml"
    machine.write_text(f'config_repo = "{root}"\n[pools.c]\nclient = "claude"\n[projects.sample]\nrepo = "/r"\nkey = "S"\n[projects.sample.messages]\nld_wait = "owner"\n')
    project = config.load(machine, repo=root).projects["sample"]
    assert project.messages == {"ld_stop": "owner", "ld_wait": "owner"}
    project_file.write_text('[messages]\nld_wait = "invalid"\n')
    with pytest.raises(config.ConfigError, match="messages"):
        config.load(machine, repo=root)
