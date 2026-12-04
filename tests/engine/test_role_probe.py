"""`singlepane engine role-probe` through the CLI, with the stand-in `hermes`."""
import os
from pathlib import Path

from singlepane import cli

FIXTURES = Path(__file__).parent / "fixtures"


def test_role_probe_prints_verdict_and_session(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", f"{FIXTURES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "go", "data": {}}')
    monkeypatch.setattr("singlepane.engine.adapters.hermes_agent.STATE", tmp_path / "state")
    folder = tmp_path / "f"
    folder.mkdir()
    code = cli.run(["--config", str(tmp_path / "none.toml"), "engine", "role-probe", "--role", "reviewer",
                    "--model", "claude-personal:sonnet", "--folder", str(folder)])
    assert code == 0
    assert '"verdict": "go"' in capsys.readouterr().out
