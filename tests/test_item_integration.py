from types import SimpleNamespace
from unittest.mock import patch

from singlepane import cli
from singlepane.core import items


def test_start_fixes_collects_even_without_budget_and_retires_old_state(tmp_path):
    project = SimpleNamespace(repo=tmp_path, name='project')
    machine = SimpleNamespace()
    (tmp_path / 'pr-fixes-seen.json').write_text('{}')
    with patch.object(cli, 'pr_projects', return_value=[project]), \
         patch.object(cli, 'state_dir_of', return_value=tmp_path), \
         patch.object(cli, 'collect_project_items', return_value=[]) as collect:
        cli.feed_pr_fixes(machine, tmp_path / 'mode')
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
        cli.feed_pr_fixes(machine, tmp_path / 'mode', project='b')
    assert [call.args[0].name for call in collect.call_args_list] == ['b']


def test_disabled_project_collects_items_without_spending_shared_budget(tmp_path):
    from singlepane.core import controls
    a = SimpleNamespace(repo=tmp_path / 'a', name='a')
    b = SimpleNamespace(repo=tmp_path / 'b', name='b')
    machine = SimpleNamespace(projects={'a': a, 'b': b})
    controls.update(tmp_path / 'controls.json', project='a', jobs={'pr_fixes': False})
    def collect(project, store):
        store.collect('pr:7', [dict(id='comment:1', subject='pr:7', source='conversation', ref='url',
                                    thread=None, author='owner', text='fix', created_at='now')])
        return [7]
    with patch.object(cli, 'pr_projects', return_value=[a, b]), \
         patch.object(cli.delivery, 'acts', return_value=False), \
         patch.object(cli, 'state_dir_of', side_effect=lambda repo: repo), \
         patch.object(cli, 'collect_project_items', side_effect=collect) as collected, \
         patch.object(cli, 'pick_pair', return_value=('worker', 'reviewer')), \
         patch.object(cli, 'tracker_for', return_value=None), \
         patch.object(cli.kanban_run, 'fix_pr', return_value={'items': ['comment:1']}) as fix, \
         patch.object(cli.modes, 'started'):
        seen = {}
        cli.feed_pr_fixes(machine, tmp_path / 'mode', seen=seen)
        assert cli.start_pr_fixes(machine, 1, lambda _: None, tmp_path / 'mode', detected=seen) == 1
    assert [call.args[0].name for call in collected.call_args_list] == ['a', 'b']
    assert fix.call_args.args[0] is b
    assert items.Store(a.repo).read('pr:7')['items']


def test_disabled_project_does_not_recover_preparing_fix(tmp_path):
    import json
    from singlepane.core import controls
    project = SimpleNamespace(repo=tmp_path / 'a', name='a')
    machine = SimpleNamespace(projects={'a': project})
    controls.update(tmp_path / 'controls.json', project='a', jobs={'pr_fixes': False})
    state = project.repo / 'kanban'
    state.mkdir(parents=True)
    (state / 'run.json').write_text(json.dumps({'kind': 'fix', 'phase': 'PREPARE', 'tasks': [], 'brief_pr': {}}))
    with patch.object(cli, 'pr_projects', return_value=[project]), \
         patch.object(cli.delivery, 'acts', return_value=False), \
         patch.object(cli, 'state_dir_of', return_value=project.repo), \
         patch.object(cli, 'collect_project_items', return_value=[]) as collect, \
         patch.object(cli, 'tracker_for', return_value=None), \
         patch.object(cli.kanban_run, 'recover_fix') as recover:
        seen = {}
        cli.feed_pr_fixes(machine, tmp_path / 'mode', seen=seen)
        assert cli.start_pr_fixes(machine, 1, lambda _: None, tmp_path / 'mode', detected=seen) == 0
    collect.assert_called_once()
    recover.assert_not_called()


def test_fix_pr_respects_project_switch(tmp_path, capsys):
    from singlepane.core import controls
    project = SimpleNamespace(repo=tmp_path, name='a', key='A', delivery='pr')
    machine = SimpleNamespace(projects={'a': project})
    controls.update(tmp_path / 'controls.json', project='a', jobs={'pr_fixes': False})
    args = SimpleNamespace(config=str(tmp_path / 'machine.toml'), action='fix-pr', project='a', pr=7)
    with patch.object(cli, 'notifier', return_value=lambda _: None), \
         patch.object(cli, 'pick_pair') as pick, patch.object(cli.kanban_run, 'fix_pr') as fix:
        assert cli.run_kanban_command(args, machine) == 0
    assert 'switched off' in capsys.readouterr().out
    pick.assert_not_called()
    fix.assert_not_called()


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
        seen = {}
        cli.feed_pr_fixes(machine, tmp_path / 'mode', seen=seen)
        assert cli.start_pr_fixes(machine, 1, lambda _: None, tmp_path / 'mode', detected=seen) == 1
    assert fix.call_args.args[1] == 7
