import pytest

from agent_harness.settings import config


def test_defaults_and_modes():
    assert config.action_settings({}) == {'tracker_task': 'ask', 'tracker_comment': 'ask', 'pr_reply': 'auto'}
    assert config.action_settings({'tracker_task': 'auto', 'tracker_comment': 'off'}) == {
        'tracker_task': 'auto', 'tracker_comment': 'off', 'pr_reply': 'auto'}


@pytest.mark.parametrize('value', [{'unknown': 'auto'}, {'tracker_task': 'always'}, {'pr_reply': 1}, []])
def test_invalid_actions_are_rejected(value):
    with pytest.raises(config.ConfigError):
        config.action_settings(value)


def test_project_actions_are_read_from_project_file(tmp_path):
    root = tmp_path / 'config'
    (root / 'projects').mkdir(parents=True)
    (root / 'harness.toml').write_text('')
    (root / 'projects' / 'sample.toml').write_text('[actions]\ntracker_task = "off"\n')
    machine = tmp_path / 'machine.toml'
    machine.write_text(f'config_repo = "{root}"\n[pools.c]\nclient = "claude"\n[projects.sample]\nrepo = "/repo"\nkey = "S"\n')
    project = config.load(machine, repo=root).projects['sample']
    assert project.actions == {'tracker_task': 'off', 'tracker_comment': 'ask', 'pr_reply': 'auto'}
