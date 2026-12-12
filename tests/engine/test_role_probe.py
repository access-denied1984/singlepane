"""`vataga engine role-probe` through the CLI, with the stand-in `hermes`."""
import os
from pathlib import Path

from vataga import cli

FIXTURES = Path(__file__).parent / "fixtures"


def test_role_probe_prints_verdict_and_session(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", f"{FIXTURES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "engine.toml").write_text('[agent]\nadapter = "hermes"\n')
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "go", "data": {}}')
    monkeypatch.setattr("vataga.engine.processes.STATE", tmp_path / "state")
    folder = tmp_path / "f"
    folder.mkdir()
    code = cli.run(["--config", str(tmp_path / "none.toml"), "engine", "role-probe", "--role", "reviewer",
                    "--model", "claude:sonnet", "--folder", str(folder)])
    assert code == 0
    assert '"verdict": "go"' in capsys.readouterr().out


def probe_args(tmp_path, monkeypatch, *extra):
    monkeypatch.setenv("PATH", f"{FIXTURES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "go", "data": {}}')
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log"))
    (tmp_path / "engine.toml").write_text('[agent]\nadapter = "hermes"\n')
    monkeypatch.setattr("vataga.engine.processes.STATE", tmp_path / "state")
    folder = tmp_path / "f"
    folder.mkdir()
    cli.run(["--config", str(tmp_path / "none.toml"), "engine", "role-probe", "--role", "reviewer",
             "--model", "claude:sonnet", "--folder", str(folder), *extra])
    return (tmp_path / "log").read_text().split()


def test_model_and_default_effort_reach_the_command(tmp_path, monkeypatch):
    argv = probe_args(tmp_path, monkeypatch)
    assert argv[argv.index("-m") + 1] == "sonnet" and argv[argv.index("--reasoning") + 1] == "medium"


def test_effort_option_reaches_the_command(tmp_path, monkeypatch):
    argv = probe_args(tmp_path, monkeypatch, "--effort", "high")
    assert argv[argv.index("--reasoning") + 1] == "high"


def test_probe_prompt_contains_default_languages(tmp_path, monkeypatch):
    probe_args(tmp_path, monkeypatch)
    prompt = (tmp_path / "log").read_text()
    assert (
        "Write code, code comments and repository documentation in English; commit messages in English; "
        "tracker text (tasks, their comments, tasks you create) in English; "
        "pull request titles, bodies and review replies in English; questions and answers to the owner in English.\n"
    ) in prompt
