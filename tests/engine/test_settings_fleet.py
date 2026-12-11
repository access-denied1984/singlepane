import socket
import json

import pytest
import jsonschema

from vataga import shipped
from vataga.engine import settings


def load(tmp_path, text="", repository=None):
    return settings.load(repository, tmp_path / "machine.toml", text, shipped=shipped.DIR)


def test_h1_keys_shipped_values(tmp_path):
    loaded = load(tmp_path)
    expected = {"machine.name": "", "hub.url": "", "hub.port": 0, "hub.token_file": "hub-token", "hub.poll_wait": 25, "hub.retry_wait": 5, "hub.lease_ttl": 120, "hub.on_lost": "ask", "hub.fallback": "own", "hub.follow": False, "hub.join_code_ttl": 600, "hub.update_requires_checks": True, "hub.result_keep": 200}
    for key, value in expected.items():
        assert loaded.value(key) == value
    for key in ("repositories.owner/app.machines", "repositories.owner/app.prefer", "repositories.owner/app.on", "repositories.owner/app.workflows.w.machines", "roles.worker.machines", "providers.p.account"):
        assert loaded.value(key) is None


@pytest.mark.parametrize("path,own", [("queue.parallel", True), ("providers.p.kind", True), ("hub.url", True), ("api.port", True), ("queue.order", False), ("repositories.owner/app.merge_without_owner", False), ("hub.lease_ttl", False)])
def test_own_classification(path, own):
    assert settings.is_own(path) is own


def test_runner_refuses_fleet_key_in_own_file(tmp_path):
    with pytest.raises(settings.SettingsError) as error:
        load(tmp_path, '[hub]\nurl="https://alpha"\n[queue]\norder=[]')
    assert str(error.value) == f"{tmp_path / 'engine.toml'}: queue.order is decided by the hub (https://alpha); remove it from this file"
    assert error.value.path == "queue.order"
    assert error.value.key == "queue.order"


def test_runner_layers_order(tmp_path):
    folder = tmp_path / "fleet" / "owner"
    folder.mkdir(parents=True)
    (folder / "app.toml").write_text('[queue]\nmode="always"\norder=[]')
    (tmp_path / "fleet.toml").write_text('[queue]\nmode="pause"')
    loaded = load(tmp_path, '[hub]\nurl="https://alpha"\n[queue]\nparallel=4', "owner/app")
    assert loaded.value("queue.mode") == "pause"
    assert loaded.value("queue.parallel") == 4
    assert loaded.value("queue.order") == []
    assert loaded.layer("queue.order") == settings.REPOSITORY
    assert loaded.values["queue.mode"][1] == settings.FLEET


def test_runner_ignores_own_settings_repository(tmp_path, monkeypatch):
    repo = tmp_path / "config" / "engine" / "owner"
    repo.mkdir(parents=True)
    (repo / "app.toml").write_text('invalid = true')
    monkeypatch.setenv(settings.ENV_CONFIG, str(tmp_path / "config"))
    load(tmp_path, '[hub]\nurl="https://alpha"', "owner/app")


def test_hub_files_ignored_without_hub_url(tmp_path):
    (tmp_path / "fleet.toml").write_text('invalid = true')
    load(tmp_path)


def test_fleet_file_with_own_key_refused(tmp_path):
    (tmp_path / "fleet.toml").write_text('[queue]\nparallel=4')
    with pytest.raises(settings.SettingsError, match="own key"):
        load(tmp_path, '[hub]\nurl="https://alpha"')


def test_hub_repository_file_with_own_key_refused(tmp_path):
    file = tmp_path / "fleet" / "owner" / "app.toml"
    file.parent.mkdir(parents=True)
    file.write_text('[queue]\nparallel=4')
    with pytest.raises(settings.SettingsError) as error:
        load(tmp_path, '[hub]\nurl="https://alpha"', "owner/app")
    assert str(error.value) == f"{file}: queue.parallel is this machine's own key; the hub may not send it"
    assert error.value.path == "queue.parallel"
    assert error.value.key == "queue.parallel"


@pytest.mark.parametrize("name,valid", [("alpha", True), ("a" * 32, True), ("", True), ("Alpha", False), ("-alpha", False), ("a" * 33, False), ("a_b", False)])
def test_machine_name_pattern(tmp_path, name, valid):
    if valid:
        load(tmp_path, f'[machine]\nname="{name}"')
    else:
        with pytest.raises(settings.SettingsError):
            load(tmp_path, f'[machine]\nname="{name}"')


def test_machine_name_defaults_to_host(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "Alpha.Example")
    assert settings.machine_name(load(tmp_path)) == "alpha"
    assert settings.machine_name(load(tmp_path, '[machine]\nname="beta"')) == "beta"


@pytest.mark.parametrize("url,valid", [("", True), ("https://alpha", True), ("http://localhost:1234", True), ("http://127.0.0.1:1234", True), ("http://alpha:1234", False), ("http://localhost", False), ("ftp://alpha", False), ("https://", False), ("https://alpha beta", False), ("https://alpha/path with space", False)])
def test_hub_url_scheme(tmp_path, url, valid):
    if valid:
        load(tmp_path, f'[hub]\nurl="{url}"')
    else:
        with pytest.raises(settings.SettingsError):
            load(tmp_path, f'[hub]\nurl="{url}"')


@pytest.mark.parametrize("url,valid", [("", True), ("https://alpha", True), ("https://alpha:443/path", True), ("http://localhost:1234", True), ("http://127.0.0.1:65535", True), ("http://alpha:1234", False), ("http://localhost", False), ("http://localhost:0", False), ("http://localhost:65536", False), ("https://alpha:65536", False), ("https://alpha beta", False), ("https://", False)])
def test_schema_validates_hub_url(url, valid):
    validator = jsonschema.Draft202012Validator(settings.schema())
    assert validator.is_valid({"hub": {"url": url}}) is valid


def test_token_file_relative_to_machine_folder(tmp_path):
    loaded = load(tmp_path)
    assert settings.path_of(loaded, "hub.token_file", tmp_path / "machine.toml") == tmp_path / "hub-token"


@pytest.mark.parametrize("text", ['[hub]\nlease_ttl=9', '[hub]\npoll_wait=0', '[hub]\njoin_code_ttl=59', '[hub]\nresult_keep=9', '[hub]\nport=65536', '[roles.worker]\nmachines=["Bad"]', '[repositories."owner/app"]\nprefer=["bad_name"]', '[repositories."owner/app".workflows.w]\nmachines=["bad_name"]'])
def test_invalid_fleet_values(tmp_path, text):
    with pytest.raises(settings.SettingsError):
        load(tmp_path, text)


@pytest.mark.parametrize("path", ['providers."p.example".kind', "providers.'p.example'.kind"])
def test_own_classification_parses_quoted_names(path):
    assert settings.is_own(path)


def test_settings_repository_cannot_set_hub_url(tmp_path, monkeypatch):
    repo_file = tmp_path / 'config' / 'engine' / 'owner' / 'app.toml'
    repo_file.parent.mkdir(parents=True)
    repo_file.write_text('[hub]\nurl="https://alpha"')
    monkeypatch.setenv(settings.ENV_CONFIG, str(tmp_path / 'config'))
    with pytest.raises(settings.SettingsError) as error:
        load(tmp_path, repository='owner/app')
    assert error.value.path == 'hub.url'
    assert str(repo_file) in str(error.value)


@pytest.mark.parametrize('url,valid', [
    ('https://[:::]', False),
    ('https://[1:2:3:4:5:6:7:8:9]', False),
    ('https://[::1]', True),
    ('https://[2001:db8::1]:443/path', True),
    ('https://[::ffff:192.0.2.1]', True),
])
def test_ipv6_url_schema_and_loader_agree(tmp_path, url, valid):
    validator = jsonschema.Draft202012Validator(settings.schema())
    assert validator.is_valid({'hub': {'url': url}}) is valid
    if valid:
        load(tmp_path, f'[hub]\nurl="{url}"')
    else:
        with pytest.raises(settings.SettingsError):
            load(tmp_path, f'[hub]\nurl="{url}"')


@pytest.mark.parametrize('table,key,value,document', [
    ('machine', 'name', 'alpha\n', {'machine': {'name': 'alpha\n'}}),
    ('hub', 'url', 'https://alpha\n', {'hub': {'url': 'https://alpha\n'}}),
    ('repositories."owner/app"', 'machines', ['alpha\n'], {'repositories': {'owner/app': {'machines': ['alpha\n']}}}),
    ('repositories."owner/app"', 'prefer', ['alpha\n'], {'repositories': {'owner/app': {'prefer': ['alpha\n']}}}),
    ('repositories."owner/app"', 'on', ['alpha\n'], {'repositories': {'owner/app': {'on': ['alpha\n']}}}),
    ('repositories."owner/app".workflows.w', 'machines', ['alpha\n'], {'repositories': {'owner/app': {'workflows': {'w': {'machines': ['alpha\n']}}}}}),
    ('roles.worker', 'machines', ['alpha\n'], {'roles': {'worker': {'machines': ['alpha\n']}}}),
])
def test_schema_and_loader_reject_trailing_newline(tmp_path, table, key, value, document):
    with pytest.raises(settings.SettingsError):
        load(tmp_path, f'[{table}]\n{key}={json.dumps(value)}')
    assert not jsonschema.Draft202012Validator(settings.schema()).is_valid(document)
