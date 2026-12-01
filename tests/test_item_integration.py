from types import SimpleNamespace
from unittest.mock import patch

from agent_harness import cli
from agent_harness.core import items


def test_start_fixes_collects_even_without_budget_and_retires_old_state(tmp_path):
    project = SimpleNamespace(repo=tmp_path, name='project')
    machine = SimpleNamespace()
    (tmp_path / 'pr-fixes-seen.json').write_text('{}')
    with patch.object(cli, 'pr_projects', return_value=[project]), \
         patch.object(cli, 'state_dir_of', return_value=tmp_path), \
         patch.object(cli, 'collect_project_items', return_value=[]) as collect:
        assert cli.start_pr_fixes(machine, 0, lambda _: None, tmp_path / 'mode') == 0
    collect.assert_called_once()
    assert (tmp_path / 'pr-fixes-seen.json.retired').exists()


def test_start_fixes_can_collect_only_one_project(tmp_path):
    a = SimpleNamespace(repo=tmp_path / 'a', name='a')
    b = SimpleNamespace(repo=tmp_path / 'b', name='b')
    machine = SimpleNamespace(projects={'a': a, 'b': b})
    with patch.object(cli, 'pr_projects', return_value=[a, b]), \
         patch.object(cli.delivery, 'acts', return_value=False), \
         patch.object(cli, 'state_dir_of', side_effect=lambda repo: repo), \
         patch.object(cli, 'collect_project_items', return_value=[]) as collect:
        assert cli.start_pr_fixes(machine, 0, lambda _: None, tmp_path / 'mode', project='b') == 0
    assert [call.args[0].name for call in collect.call_args_list] == ['b']


def test_start_fixes_schedules_open_conversation_item(tmp_path):
    project = SimpleNamespace(repo=tmp_path, name='project')
    machine = SimpleNamespace()
    def collect(project, store):
        store.collect('pr:7', [dict(id='comment:1', subject='pr:7', source='conversation', ref='url',
                                    thread=None, author='owner', text='fix', created_at='now')])
        return [7]
    with patch.object(cli, 'pr_projects', return_value=[project]), \
         patch.object(cli, 'state_dir_of', return_value=tmp_path), \
         patch.object(cli, 'collect_project_items', side_effect=collect), \
         patch.object(cli, 'pick_pair', return_value=('worker', 'reviewer')), \
         patch.object(cli, 'tracker_for', return_value=None), \
         patch.object(cli.kanban_run, 'fix_pr', return_value={'items': ['comment:1']}) as fix, \
         patch.object(cli.modes, 'started'):
        assert cli.start_pr_fixes(machine, 1, lambda _: None, tmp_path / 'mode') == 1
    assert fix.call_args.args[1] == 7
