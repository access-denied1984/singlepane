"""`singlepane engine endpoint --json`: where the local API is and which file holds its token, never the token."""
import json

from singlepane import cli


def write_config(tmp_path, monkeypatch, text):
    monkeypatch.delenv("SINGLEPANE_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config" / "singlepane").mkdir(parents=True)
    (tmp_path / ".config" / "singlepane" / "engine.toml").write_text(text)


def test_endpoint_json_has_no_token(tmp_path, monkeypatch, capsys):
    token = tmp_path / "api.token"
    token.write_text("s3cret\n")
    write_config(tmp_path, monkeypatch, f'[api]\nport = 9123\ntoken_file = "{token}"\n[inbox]\nanswer_wait = 45\n')
    assert cli.run(["engine", "endpoint", "--json"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == {"api": "http://127.0.0.1:9123", "token_file": str(token), "answer_wait": 45}
    assert "s3cret" not in out.out + out.err


def test_endpoint_settings_error_exit_1(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch, "[api\nbroken")
    assert cli.run(["engine", "endpoint", "--json"]) == 1
    assert "error" in json.loads(capsys.readouterr().out)
