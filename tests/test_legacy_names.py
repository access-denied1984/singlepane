"""The project was renamed from `singlepane` to `vataga`: the old command, environment names and folders still work for one transition
period (vataga/core/legacy.py)."""
import logging
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from vataga import cli
from vataga.core import deny_terms, legacy
from vataga.engine import journal
from vataga.settings import config, names

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def fresh_log():
    legacy.reset()
    yield
    legacy.reset()


def test_the_new_name_wins_over_the_old_one():
    assert legacy.get({"VATAGA_X": "new", "SINGLEPANE_X": "old"}, "VATAGA_X") == "new"


def test_the_old_name_is_read_when_the_new_one_is_missing_and_logged_once(caplog):
    environ = {"SINGLEPANE_X": "old"}
    with caplog.at_level(logging.WARNING, logger="vataga.legacy"):
        assert legacy.get(environ, "VATAGA_X") == "old"
        assert legacy.get(environ, "VATAGA_X") == "old"
    assert [record.getMessage() for record in caplog.records if "SINGLEPANE_X" in record.getMessage()] == [
        "SINGLEPANE_X is the old name of VATAGA_X: set VATAGA_X"]


def test_nothing_set_gives_the_default_and_logs_nothing(caplog):
    with caplog.at_level(logging.WARNING, logger="vataga.legacy"):
        assert legacy.get({}, "VATAGA_X") is None
        assert legacy.get({}, "VATAGA_X", "fallback") == "fallback"
    assert caplog.records == []


def test_an_empty_new_value_is_set_not_missing():
    assert legacy.get({"VATAGA_X": "", "SINGLEPANE_X": "old"}, "VATAGA_X") == ""


def test_a_name_that_is_not_vataga_has_no_old_one():
    with pytest.raises(ValueError):
        legacy.get({}, "HARNESS_CONFIG")


def test_the_old_folder_is_read_when_the_new_one_is_missing(tmp_path, caplog):
    old = tmp_path / ".config" / "singlepane"
    old.mkdir(parents=True)
    with caplog.at_level(logging.WARNING, logger="vataga.legacy"):
        assert legacy.folder(tmp_path / ".config" / "vataga") == old
        assert legacy.folder(tmp_path / ".config" / "vataga") == old
    assert len([r for r in caplog.records if "singlepane" in r.getMessage()]) == 1


def test_the_new_folder_wins_when_both_exist(tmp_path):
    (tmp_path / "singlepane").mkdir()
    (tmp_path / "vataga").mkdir()
    assert legacy.folder(tmp_path / "vataga") == tmp_path / "vataga"


def test_neither_folder_gives_the_new_one(tmp_path):
    assert legacy.folder(tmp_path / "vataga") == tmp_path / "vataga"


def test_the_machine_folder_falls_back_to_the_old_one(tmp_path):
    assert config.machine_dir(tmp_path) == tmp_path / ".config" / "vataga"
    (tmp_path / ".config" / "singlepane").mkdir(parents=True)
    assert config.machine_dir(tmp_path) == tmp_path / ".config" / "singlepane"


def test_the_state_root_falls_back_to_the_old_one(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert journal.state_root() == tmp_path / "vataga"
    (tmp_path / "singlepane").mkdir()
    assert journal.state_root() == tmp_path / "singlepane"


def test_the_deny_list_is_named_by_the_old_variable_too(tmp_path):
    assert deny_terms.path({"SINGLEPANE_DENY_TERMS": "/old/list"}, tmp_path) == Path("/old/list")
    assert deny_terms.path({"VATAGA_DENY_TERMS": "/new/list", "SINGLEPANE_DENY_TERMS": "/old/list"}, tmp_path) == Path("/new/list")


def test_a_wrapper_of_the_old_name_still_names_the_command():
    assert names.invoked("/usr/bin/python", {"SINGLEPANE_PROG": "vataga"}) == "vataga"
    assert "singlepane" in names.REPLACED_COMMANDS


def test_the_config_repository_is_named_by_the_old_variable_too(tmp_path):
    (tmp_path / "repo" / "projects").mkdir(parents=True)
    (tmp_path / "repo" / "harness.toml").write_text("")
    assert Path(config.resolve_repo(None, tmp_path / "none.toml", {"SINGLEPANE_CONFIG": str(tmp_path / "repo")})) == tmp_path / "repo"


def test_the_old_command_says_it_is_deprecated_and_runs_the_new_one(capsys, monkeypatch):
    monkeypatch.setattr(cli, "main", lambda argv=None: 7 if argv == ["--help"] else 1)
    assert legacy.deprecated_main(["--help"]) == 7
    err = capsys.readouterr().err
    assert "singlepane" in err and "vataga" in err and "deprecated" in err


def test_the_project_installs_both_commands():
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["vataga"] == "vataga.cli:main"
    assert scripts["singlepane"] == "vataga.core.legacy:deprecated_main"


def test_the_old_command_works_as_a_module_with_the_notice():
    done = subprocess.run([sys.executable, "-c", "from vataga.core.legacy import deprecated_main; raise SystemExit(deprecated_main(['--help']))"],
                          cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0 and "deprecated" in done.stderr and "usage" in done.stdout.lower()


def test_a_file_in_the_old_folder_is_read_when_the_new_one_has_none(tmp_path):
    old = tmp_path / "state" / "singlepane" / "api.token"
    old.parent.mkdir(parents=True)
    old.write_text("old-token\n")
    assert legacy.file(tmp_path / "state" / "vataga" / "api.token") == old
    old_only = tmp_path / "state" / "vataga" / "api.token"
    assert not old_only.parent.exists()          # looking does not create the new folder


def test_the_new_file_wins_and_a_missing_one_stays_new(tmp_path):
    new = tmp_path / "state" / "vataga" / "api.token"
    assert legacy.file(new) == new
    new.parent.mkdir(parents=True)
    new.write_text("new")
    (tmp_path / "state" / "singlepane").mkdir()
    (tmp_path / "state" / "singlepane" / "api.token").write_text("old")
    assert legacy.file(new) == new


def _loaded(key, path):
    class Loaded:
        def value(self, name):
            assert name == key
            return str(path)
    return Loaded()


def test_the_api_token_of_the_old_state_folder_is_kept(tmp_path):
    from vataga.engine import api
    old = tmp_path / "singlepane" / "api.token"
    old.parent.mkdir()
    old.write_text("old-token\n")
    assert api.token(_loaded("api.token_file", tmp_path / "vataga" / "api.token")) == "old-token"
    assert not (tmp_path / "vataga").exists()    # the old state is not hidden by a new folder


def test_the_webhook_secret_of_the_old_state_folder_is_kept(tmp_path):
    from vataga.engine import webhooks
    old = tmp_path / "singlepane" / "webhook.secret"
    old.parent.mkdir()
    old.write_text("old-secret\n")
    assert webhooks.secret(_loaded("webhooks.secret_file", tmp_path / "vataga" / "webhook.secret")) == "old-secret"
    assert not (tmp_path / "vataga").exists()


def test_a_first_start_still_creates_the_token_under_the_new_name(tmp_path):
    from vataga.engine import api
    token = api.token(_loaded("api.token_file", tmp_path / "vataga" / "api.token"))
    assert token and (tmp_path / "vataga" / "api.token").read_text().strip() == token


def test_a_new_token_is_created_in_the_old_folder_when_only_that_exists(tmp_path):
    from vataga.engine import api
    (tmp_path / "singlepane").mkdir()
    (tmp_path / "singlepane" / "journal").mkdir()
    token = api.token(_loaded("api.token_file", tmp_path / "vataga" / "api.token"))
    assert (tmp_path / "singlepane" / "api.token").read_text().strip() == token
    assert not (tmp_path / "vataga").exists()    # the old journal is not hidden


def test_a_new_secret_is_created_in_the_old_folder_when_only_that_exists(tmp_path):
    from vataga.engine import webhooks
    (tmp_path / "singlepane").mkdir()
    secret = webhooks.secret(_loaded("webhooks.secret_file", tmp_path / "vataga" / "webhook.secret"))
    assert (tmp_path / "singlepane" / "webhook.secret").read_text().strip() == secret
    assert not (tmp_path / "vataga").exists()


def test_the_last_vataga_part_of_a_path_is_the_one_replaced(tmp_path):
    old = tmp_path / "vataga" / "state" / "singlepane" / "x"
    old.parent.mkdir(parents=True)
    old.write_text("old")
    assert legacy.file(tmp_path / "vataga" / "state" / "vataga" / "x") == old
    assert legacy.file(tmp_path / "vataga" / "state" / "vataga" / "x", create=True) == old
