"""Skill sets: roles are told to load working practices through the `Skills` port (vataga/engine/skills.py), chosen by settings."""
from vataga import shipped
import json
import os
from pathlib import Path

import pytest

from vataga import cli
from vataga.engine import settings, skills
from vataga.engine.decisions import Wait
from vataga.engine.journal import Journal

from tests.engine.test_run import NUMBER, REPOSITORY, SCRIPT, build, drive, engine_step

FIXTURES = Path(__file__).parent / "fixtures"
WORKER = ["test-driven-development", "systematic-debugging", "verification-before-completion"]


def install(folder, names):
    for name in names:
        (folder / name).mkdir(parents=True, exist_ok=True)
        (folder / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
    return folder


def settings_with(tmp_path, extra="", installed=("test-driven-development", "systematic-debugging", "receiving-code-review",
                                                 "verification-before-completion")):
    folder = install(tmp_path / "skills", installed)
    (tmp_path / "engine.toml").write_text(f'[skills.superpowers.claude]\ndirs = ["{folder}"]\n{extra}')
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def worker_prompt(tmp_path, loaded):
    world, agent, engine = build(tmp_path, SCRIPT)
    engine.loaded = loaded
    drive(engine, 4)
    return world, agent, engine


def test_a_worker_with_the_shipped_skills_is_told_to_load_the_three(tmp_path):
    world, agent, engine = worker_prompt(tmp_path, settings_with(tmp_path))
    prompt = agent.started[0]["prompt"]
    assert all(f"`{name}`" in prompt for name in WORKER)
    assert "receiving-code-review" not in prompt


def test_the_reviewer_gets_its_own_skills(tmp_path):
    world, agent, engine = worker_prompt(tmp_path, settings_with(tmp_path))
    drive(engine, 3)                                    # the worker's result, its push, the reviewer starts
    prompt = agent.started[1]["prompt"]
    assert agent.started[1]["role"] == "reviewer"
    assert "`receiving-code-review`" in prompt and "`verification-before-completion`" in prompt
    assert "test-driven-development" not in prompt


def test_the_adapter_none_adds_no_lines_and_asks_for_no_install(tmp_path):
    world, agent, engine = worker_prompt(tmp_path, settings_with(tmp_path, '[skills]\nadapter = "none"\n', installed=()))
    assert len(agent.started) == 1
    assert not any(name in agent.started[0]["prompt"] for name in WORKER)


def test_a_role_with_no_skills_gets_no_lines(tmp_path):
    world, agent, engine = worker_prompt(tmp_path, settings_with(tmp_path, '[roles.worker]\nskills = []\n', installed=()))
    assert len(agent.started) == 1 and "working practices" not in agent.started[0]["prompt"].lower()


def test_a_missing_skill_starts_no_agent_and_names_it_in_the_inbox(tmp_path):
    loaded = settings_with(tmp_path, installed=("test-driven-development",))
    world, agent, engine = build(tmp_path, SCRIPT)
    engine.loaded = loaded
    drive(engine, 3)
    outcome = engine_step(engine)
    assert outcome.decision == Wait("worker") and agent.started == []
    asked = [e for e in Journal(REPOSITORY, NUMBER, tmp_path / "state").read() if "asked" in e]
    assert len(asked) == 1 and asked[0]["asked"] == "worker: missing skills"
    assert "systematic-debugging" in asked[0]["reason"] and "verification-before-completion" in asked[0]["reason"]
    assert "test-driven-development" not in asked[0]["reason"].split("Install")[0]
    assert "claude plugin install superpowers@claude-plugins-official" in asked[0]["reason"]
    engine_step(engine)
    assert len([e for e in Journal(REPOSITORY, NUMBER, tmp_path / "state").read() if "asked" in e]) == 1   # asked once


def test_the_step_starts_once_the_skills_are_installed(tmp_path):
    loaded = settings_with(tmp_path, installed=())
    world, agent, engine = build(tmp_path, SCRIPT)
    engine.loaded = loaded
    drive(engine, 3)
    assert engine_step(engine).decision == Wait("worker")
    install(tmp_path / "skills", WORKER)
    engine_step(engine)
    assert len(agent.started) == 1


def test_where_an_agent_keeps_its_skills_is_data_of_the_adapter(tmp_path):
    hermes = install(tmp_path / "hermes" / "software-development", ["systematic-debugging"])
    codex = install(tmp_path / "codex", ["test-driven-development"])
    (tmp_path / "engine.toml").write_text(f'[skills.superpowers.hermes]\ndirs = ["{tmp_path}/hermes/*"]\n'
                                          f'[skills.superpowers.codex]\ndirs = ["{codex}"]\n')
    port = skills.connect(settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR))
    assert port.ready("hermes", ["systematic-debugging", "test-driven-development"]) == ["test-driven-development"]
    assert port.ready("codex", ["systematic-debugging", "test-driven-development"]) == ["systematic-debugging"]
    assert hermes.is_dir()


def test_the_shipped_places_hold_every_agent_of_the_registry():
    loaded = settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR)
    from vataga.engine.agents import AGENTS
    for agent in AGENTS:
        assert loaded.value(f"skills.superpowers.{agent}.dirs")


def test_an_unknown_adapter_is_a_settings_error_listing_the_registry(tmp_path):
    (tmp_path / "engine.toml").write_text('[skills]\nadapter = "ghost"\n')
    with pytest.raises(settings.SettingsError) as error:
        settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    assert "superpowers" in str(error.value) and "none" in str(error.value)


def test_role_probe_shows_the_skills_each_role_gets_and_whether_they_are_installed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", f"{FIXTURES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "go", "data": {}}')
    monkeypatch.setattr("vataga.engine.processes.STATE", tmp_path / "state")
    install(tmp_path / "skills", ["receiving-code-review"])
    (tmp_path / "engine.toml").write_text(f'[skills.superpowers.claude]\ndirs = ["{tmp_path}/skills"]\n')
    folder = tmp_path / "f"
    folder.mkdir()
    code = cli.run(["--config", str(tmp_path / "machine.toml"), "engine", "role-probe", "--role", "reviewer",
                    "--model", "claude:sonnet", "--folder", str(folder)])
    out = capsys.readouterr().out
    assert code == 0
    assert "skills reviewer (superpowers, claude): receiving-code-review installed, verification-before-completion MISSING" in out
