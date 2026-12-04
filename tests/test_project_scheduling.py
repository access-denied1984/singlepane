import json
import pytest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from singlepane import cli
from singlepane.settings import config, workflow
from singlepane.core import controls, queue_intents


def test_tick_keeps_pending_reviews_unasked_while_all_projects_are_off(tmp_path):
    project = config.Project(name='a', repo=str(tmp_path / 'a'), key='A', tracker='acme', delivery='local')
    machine = config.Machine({}, {}, None, {'a': project})
    drafts = tmp_path / 'drafts.json'
    drafts.write_text(json.dumps([{'repo': project.repo, 'pr': 1, 'sha': 'abc'}]))
    with patch.object(cli, 'REVIEW_DRAFTS', drafts), patch.object(cli.workers, 'reconcile'), patch.object(cli, 'poll_cards'), \
         patch.object(cli.kanban_run, 'sweep', return_value={}), patch.object(cli, 'active_runs', return_value=0), \
         patch.object(cli, 'doctor_pass', return_value={'stop': False, 'problems': []}), \
         patch.object(cli.modes, 'allowed', return_value=(0, '')), patch.object(cli, 'collect_pr_fixes', return_value=[]), \
         patch.object(cli.colleague_reviews, 'gh_head') as head:
        cli.run_tick(machine, lambda _: None, False, tmp_path / 'mode.json', config_path=tmp_path / 'machine.toml')
    assert json.loads(drafts.read_text()) == [{'repo': project.repo, 'pr': 1, 'sha': 'abc'}]
    head.assert_not_called()


def test_tick_runs_colleague_reviews_when_any_project_enables_it(tmp_path):
    projects = {name: config.Project(name=name, repo=str(tmp_path / name), key=name.upper(),
                                     tracker='acme', delivery='local') for name in ('a', 'b')}
    machine = config.Machine({}, {}, None, projects)
    controls.update(tmp_path / 'controls.json', project='a', jobs={'review_colleagues': True})
    with patch.object(cli.workers, 'reconcile'), patch.object(cli, 'poll_cards'), patch.object(cli.kanban_run, 'sweep', return_value={}), \
         patch.object(cli, 'active_runs', return_value=0), patch.object(cli, 'doctor_pass', return_value={'stop': False, 'problems': []}), \
         patch.object(cli.modes, 'allowed', return_value=(0, '')), \
         patch.object(cli, 'collect_pr_fixes', return_value=[]), \
         patch.object(cli.colleague_reviews, 'run') as run:
        cli.run_tick(machine, lambda _: None, False, tmp_path / 'mode.json', config_path=tmp_path / 'machine.toml')
    run.assert_called_once()


def test_tick_reads_background_jobs_for_each_project(tmp_path):
    projects = {name: config.Project(name=name, repo=str(tmp_path / name), key=name.upper(),
                                     tracker='acme', delivery='pr') for name in ('a', 'b')}
    machine = config.Machine({}, {}, None, projects)
    path = tmp_path / 'controls.json'
    controls.update(path, jobs={'comments_to_me': True, 'stack_sync': True, 'pr_fixes': True})
    controls.update(path, project='a', jobs={'stack_sync': False, 'pr_fixes': False})
    controls.update(path, project='b', jobs={'comments_to_me': False})
    with patch.object(cli.workers, 'reconcile'), patch.object(cli, 'poll_cards'), patch.object(cli.kanban_run, 'sweep', return_value={}), \
         patch.object(cli, 'active_runs', return_value=0), patch.object(cli, 'doctor_pass', return_value={'stop': False, 'problems': []}), \
         patch.object(cli.modes, 'allowed', return_value=(0, '')), \
         patch.object(cli.modes, 'effective', return_value={'kind': 'nonstop', 'max_active': 2}), \
         patch.object(cli, 'collect_pr_fixes', return_value=[]), \
         patch.object(cli, 'pin_comments', return_value=[]) as pin, \
         patch.object(cli, 'sync_stacks', return_value={}) as sync:
        cli.run_tick(machine, lambda _: None, False, tmp_path / 'mode.json', config_path=tmp_path / 'machine.toml')
    assert [call.args[0].name for call in pin.call_args_list] == ['a']
    assert [call.args[1].name for call in sync.call_args_list] == ['b']


CARDS_FIRST = {'kinds': ['card', 'epic', 'pr_fix', 'comment_reply', 'colleague_review']}


def queue_of(name, **table):
    return workflow.build(project={'queue': table}, project_name=name)


@pytest.mark.parametrize('mixed,initial,budget,expected', [
    ('mixed', 0, 3, [('fix', 'a'), ('card', 'b'), ('fix', 'b')]),
    ('mixed', 1, 3, [('card', 'b'), ('fix', 'b')]),
    ('mixed', 0, 1, [('fix', 'a')]),
    ('default', 0, 4, [('fix', 'a'), ('fix', 'b'), ('card', 'a'), ('card', 'b')]),
    ('reverse', 0, 4, [('card', 'a'), ('card', 'b'), ('fix', 'a'), ('fix', 'b')]),
    ('intake_off', 0, 4, [('fix', 'a'), ('card', 'a')]),
    ('no_fixes', 0, 4, [('card', 'a'), ('card', 'b')]),
])
def test_mixed_priorities_obey_pass_order_and_project_limit(tmp_path, mixed, initial, budget, expected):
    cards_first = {'mixed': ('b',), 'reverse': ('a', 'b')}.get(mixed, ())
    tables = {'intake_off': {'b': {'intake': 'off'}}, 'no_fixes': {n: {'kinds': ['card', 'epic']} for n in 'ab'}}.get(mixed, {})
    projects = {name: config.Project(name=name, repo=str(tmp_path / name), key=name.upper(),
                                     tracker='acme', delivery='local',
                                     workflow=queue_of(name, **(CARDS_FIRST if name in cards_first else tables.get(name, {}))))
                for name in ('a', 'b')}
    machine = config.Machine({}, {}, None, projects)
    controls_file = tmp_path / 'controls.json'
    queue_intents.save(queue_intents.of_machine(controls_file), [{'kind': 'card', 'project': n, 'number': 1} for n in projects], now=0.0)
    controls.update(controls_file,
                    jobs={'pr_fixes': True})
    if mixed == 'mixed':
        controls.update(controls_file, project='a', max_active=1)
    events = []
    counts = {'a': initial, 'b': 0}
    def collect(machine, project, mode):
        events.append(('collect', project.name))
        return [1]

    def fix(project, number, state, **kwargs):
        events.append(('fix', project.name))
        counts[project.name] += 1
    def start(project, number, state, tracker, **kwargs):
        events.append(('card', project.name))
        counts[project.name] += 1
        directory = state / 'kanban'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'run.json').write_text(json.dumps({'phase': 'RUNNING', 'number': number}))
    planned = SimpleNamespace(denied=False, ready=[1], prepared={}, titles={1: 'One'},
                              finished=[], waiting={}, cycles={})
    patches = [(cli, 'poll_cards', lambda *a, **k: None), (cli, 'REVIEW_DRAFTS', tmp_path / 'pending.json'),
               (cli, 'controls_path_of_mode', lambda mode: controls_file),
               (cli, 'state_dir_of', lambda repo: __import__('pathlib').Path(repo)),
               (cli, 'active_runs', lambda machine, project=None: sum(counts.values()) if project is None else counts[project]),
               (cli, 'doctor_pass', lambda *a: {'stop': False, 'problems': []}),
               (cli, 'collect_pr_fixes', collect), (cli, 'tracker_for', lambda p: None),
               (cli, 'pick_pair', lambda *a: ('w', 'r')),
               (cli.planning, 'build_port', lambda p: object()),
               (cli.planning, 'plan', lambda *a, **kw: planned),
               (cli.delivery, 'for_project', lambda *a: SimpleNamespace(busy=lambda: set())),
               (cli.workers, 'reconcile', lambda *a: None),
               (cli.kanban_run, 'sweep', lambda *a, **kw: {}),
               (cli.kanban_run, 'start', start), (cli.kanban_run, 'fix_pr', fix), (cli.kanban_run, 'ready_waiters', lambda *a: []),
               (cli.modes, 'allowed', lambda *a: (budget, '')),
               (cli.modes, 'started', lambda *a: None)]
    with ExitStack() as stack:
        for obj, name, value in patches:
            stack.enter_context(patch.object(obj, name, value))
        cli.run_tick(machine, lambda text: None, False, tmp_path / 'mode.json', config_path=tmp_path / 'machine.toml')
    assert [event for event in events if event[0] != 'collect'] == expected
    assert {name for kind, name in events if kind == 'collect'} == \
        ({'a'} if mixed == 'intake_off' else set() if mixed == 'no_fixes' else {'a', 'b'})
