import pytest

from agent_harness.settings import config


def test_item_settings_defaults_and_validation():
    defaults = config.item_settings({})
    assert defaults == {'refusal_accepted_by': 'reviewer', 'resolved_closes': True,
                        'max_item_returns': 3, 'max_action_retries': 3,
                        'announce': 'notify', 'include_bots': False}
    assert config.item_settings({'include_bots': True})['include_bots'] is True
    for invalid in ({'bogus': True}, {'announce': 'sometimes'}, {'max_item_returns': 0},
                    {'resolved_closes': 1}, {'include_bots': 'yes'}):
        with pytest.raises(config.ConfigError):
            config.item_settings(invalid)


def test_invalid_item_settings_in_each_layer_raise_config_error(tmp_path):
    root = tmp_path / 'config'
    (root / 'projects').mkdir(parents=True)
    (root / 'harness.toml').write_text('[items]\ninclude_bots = "invalid"\n')
    (root / 'projects' / 'sample.toml').write_text('[items]\ninclude_bots = true\n')
    machine = tmp_path / 'machine.toml'
    machine.write_text(f'config_repo = "{root}"\n[pools.c]\nclient = "claude"\n[projects.sample]\nrepo = "/repo"\nkey = "S"\n')
    with pytest.raises(config.ConfigError):
        config.load(machine, repo=root)


def test_project_settings_layer_by_key(tmp_path, monkeypatch):
    root = tmp_path / 'config'
    (root / 'projects').mkdir(parents=True)
    (root / 'harness.toml').write_text('[items]\ninclude_bots = true\nmax_item_returns = 5\n')
    (root / 'projects' / 'sample.toml').write_text('[items]\nmax_item_returns = 4\n')
    machine = tmp_path / 'machine.toml'
    machine.write_text(f'config_repo = "{root}"\n[pools.c]\nclient = "claude"\n[projects.sample]\nrepo = "/repo"\nkey = "S"\n[projects.sample.items]\nannounce = "none"\n')
    result = config.load(machine, repo=root).projects['sample'].items
    assert result['include_bots'] is True
    assert result['max_item_returns'] == 4
    assert result['announce'] == 'none'
