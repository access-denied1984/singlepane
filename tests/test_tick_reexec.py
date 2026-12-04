"""A tick that merges its own code finishes on the new code, and a tick that crashes alarms (HAR.62)."""
import dataclasses
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import singlepane
from singlepane import cli
from singlepane.core import controls, kanban_run, queue_intents
from singlepane.settings import config
from singlepane.settings import workflow

PACKAGE = Path(singlepane.__file__).resolve()


def runs_in(tmp_path, count):
    directory = tmp_path / 'kanban'
    directory.mkdir(parents=True)
    for number in range(count):
        (directory / f'r{number}.json').write_text(json.dumps({'id': f'r{number}', 'phase': 'RUNNING', 'ref': f'R-{number}', 'title': 't'}))
    return directory


def project_in(tmp_path):
    return SimpleNamespace(name='p', repo=str(tmp_path), delivery='local', key='P', tracker='forgejo', workflow=workflow.build())


def sweep_of(tmp_path, project, **kw):
    return kanban_run.sweep([project], lambda repo: tmp_path, lambda p: None, lambda text: None,
                            latest_release=lambda p: None, **kw)


def test_stop_after_the_first_run_leaves_the_second_untouched(tmp_path):
    runs_in(tmp_path, 2)
    delivered = []

    def deliver(project, state_dir, run_id, *args, **kw):
        delivered.append(run_id)
        return 'PR_OPEN'
    with patch.object(kanban_run, 'deliver', deliver):
        result = sweep_of(tmp_path, project_in(tmp_path), stop=lambda: bool(delivered))
    assert (delivered, result) == (['r0'], {'r0': 'PR_OPEN'})


def test_stop_is_asked_after_a_run_whose_handling_failed_in_a_caught_way(tmp_path):
    runs_in(tmp_path, 2)
    delivered, asked = [], []

    def deliver(project, state_dir, run_id, *args, **kw):
        delivered.append(run_id)
        raise kanban_run.KanbanError('the merge failed after moving HEAD')
    with patch.object(kanban_run, 'deliver', deliver):
        result = sweep_of(tmp_path, project_in(tmp_path), stop=lambda: asked.append(1) or True)
    assert (delivered, asked, result) == (['r0'], [1], {})


def test_a_sweep_without_stop_delivers_every_run(tmp_path):
    runs_in(tmp_path, 2)
    with patch.object(kanban_run, 'deliver', lambda project, state_dir, run_id, *a, **kw: 'PR_OPEN'):
        assert sweep_of(tmp_path, project_in(tmp_path)) == {'r0': 'PR_OPEN', 'r1': 'PR_OPEN'}


def test_stop_is_not_asked_after_a_reconcile_that_moved_nothing(tmp_path):
    directory = runs_in(tmp_path, 2)
    for name in ('r0', 'r1'):
        (directory / f'{name}.json').write_text(json.dumps({'id': name, 'phase': 'MERGED'}))
    asked = []
    assert sweep_of(tmp_path, project_in(tmp_path), stop=lambda: asked.append(1) or True) == {}
    assert asked == []


class Exec(Exception):
    pass


class Tick:
    """`run_tick` over fake delivery with a scripted `HEAD` of the repository that holds the running package."""

    def __init__(self, tmp_path, own=True, other_moves=False):
        self.tmp_path = tmp_path
        self.own_repo = PACKAGE.parent.parent if own else tmp_path / 'elsewhere'
        names = {'a': str(self.own_repo), 'b': str(tmp_path / 'b')}
        self.projects = {name: config.Project(name=name, repo=repo, key=name.upper(), tracker='acme', delivery='local')
                         for name, repo in names.items()}
        self.machine = config.Machine({}, {}, None, self.projects)
        self.heads = {str(Path(repo).resolve()): 'h0' for repo in names.values()}
        self.events, self.alarms, self.execs, self.inheritable = [], [], [], []
        self.controls_file = tmp_path / 'controls.json'
        queue_intents.save(queue_intents.of_machine(self.controls_file), [{'kind': 'card', 'project': n, 'number': 1} for n in self.projects], now=0.0)
        self.plan_error = {}
        self.start_error = None

    def move(self, repo):
        self.heads[str(Path(repo).resolve())] = 'h1'

    def run(self, sweep, dry_run=False, lock_fd=None, call=None, **kw):
        planned = SimpleNamespace(denied=False, ready=[1], prepared={}, titles={1: 'One'}, finished=[], waiting={}, cycles={})

        def build_port(project):
            self.events.append(('plan', project.name))
            if project.name in self.plan_error:
                raise self.plan_error[project.name]
            return object()

        def start(project, number, state, tracker, **kwargs):
            self.events.append(('card', project.name))
            if self.start_error:
                raise self.start_error

        def execv(path, argv):                  # the real call never returns
            self.execs.append((path, argv, list(self.inheritable_now())))
            raise Exec
        patches = [(cli.reconcile, 'record', lambda *a: None),       # never the real home's reconcile time
                   (cli, 'poll_cards', lambda *a, **k: None),     # the card poll has its own tests (test_card_poll.py)
                   (cli, 'controls_path_of_mode', lambda mode: self.controls_file),
                   (cli, 'REVIEW_DRAFTS', self.tmp_path / 'pending.json'),   # never the real home's draft file
                   (cli, 'state_dir_of', lambda repo: self.tmp_path / 'state' / Path(repo).name),
                   (cli, 'active_runs', lambda machine, project=None: 0),
                   (cli, 'doctor_pass', lambda *a: {'stop': False, 'problems': []}),
                   (cli, 'collect_pr_fixes', lambda *a, **kw: []), (cli, 'tracker_for', lambda p: None),
                   (cli, 'pick_pair', lambda *a: ('w', 'r')),
                   (cli, 'repo_head', lambda repo: self.heads.get(str(Path(repo).resolve()))),
                   (cli.planning, 'build_port', build_port), (cli.planning, 'plan', lambda *a, **k: planned),
                   (cli.delivery, 'for_project', lambda *a: SimpleNamespace(busy=lambda: set())),
                   (cli.workers, 'reconcile', lambda *a: None),
                   (cli.alarms, 'report', lambda text: self.alarms.append(text)),
                   (cli.kanban_run, 'sweep', sweep), (cli.kanban_run, 'start', start),
                   (cli.kanban_run, 'ready_waiters', lambda *a: []), (cli.kanban_run, 'run_files', lambda state: []),
                   (cli.modes, 'allowed', lambda *a: (5, '')), (cli.modes, 'started', lambda *a: None),
                   (cli.os, 'execv', execv)]
        with ExitStack() as stack:
            for obj, name, value in patches:
                stack.enter_context(patch.object(obj, name, value))
            try:
                return (call or cli.run_tick)(self.machine, lambda text: None, dry_run, self.tmp_path / 'mode.json', lock_fd=lock_fd, **kw)
            except Exec:
                return None

    def inheritable_now(self):
        return [fd for fd in self.watched if os.get_inheritable(fd)]

    watched = ()


def test_a_merge_into_the_running_package_stops_the_pass_and_reexecs_with_the_lock(tmp_path):
    tick = Tick(tmp_path)
    lock = os.open(tmp_path / 'lock', os.O_WRONLY | os.O_CREAT)
    tick.watched = (lock,)
    try:
        assert not os.get_inheritable(lock)

        def sweep(*a, **kw):
            tick.move(tick.own_repo)
            return {'r0': 'MERGED'}
        tick.run(sweep, lock_fd=lock)
        assert tick.execs == [(sys.executable, [*sys.orig_argv, '--lock-fd', str(lock)], [lock])]
        assert [e for e in tick.events if e[0] in ('plan', 'card')] == []
    finally:
        os.close(lock)


def test_a_tick_without_a_lock_reexecs_and_touches_no_descriptor(tmp_path):
    tick = Tick(tmp_path)
    with patch.object(cli.os, 'set_inheritable') as inheritable:
        tick.run(lambda *a, **kw: tick.move(tick.own_repo) or {})
    assert len(tick.execs) == 1
    inheritable.assert_not_called()


def test_the_stop_given_to_the_sweep_follows_the_head_of_the_running_package(tmp_path):
    tick = Tick(tmp_path)
    seen = []

    def sweep(*a, stop=None, **kw):
        seen.append(stop())
        tick.move(tick.own_repo)
        seen.append(stop())
        return {}
    tick.run(sweep)
    assert seen == [False, True]


def test_an_escaping_sweep_error_after_head_moved_alarms_once_and_reexecs(tmp_path):
    tick = Tick(tmp_path)

    def sweep(*a, **kw):
        tick.move(tick.own_repo)
        raise OSError('disk')
    tick.run(sweep)
    assert len(tick.alarms) == 1 and 'disk' in tick.alarms[0]
    assert len(tick.execs) == 1
    assert [e for e in tick.events if e[0] in ('plan', 'card')] == []


def test_an_escaping_sweep_error_with_head_unchanged_alarms_and_does_not_exec(tmp_path):
    tick = Tick(tmp_path)

    def sweep(*a, **kw):
        raise OSError('disk')
    tick.run(sweep)
    assert len(tick.alarms) == 1 and tick.execs == []


@pytest.mark.parametrize('moves', ['other', 'none'])
def test_another_repository_or_no_change_does_not_exec_and_the_start_phase_runs(tmp_path, moves):
    tick = Tick(tmp_path)

    def sweep(*a, **kw):
        if moves == 'other':
            tick.move(tmp_path / 'b')
        return {}
    tick.run(sweep)
    assert tick.execs == []
    assert [e for e in tick.events if e[0] == 'card'] == [('card', 'a'), ('card', 'b')]


def test_no_project_holds_the_package_so_nothing_is_checked(tmp_path):
    tick = Tick(tmp_path, own=False)
    seen = []
    tick.run(lambda *a, stop=None, **kw: seen.append(stop) or {})
    assert seen == [None] and tick.execs == []


def test_a_dry_run_never_execs(tmp_path):
    tick = Tick(tmp_path)
    tick.move(tick.own_repo)
    tick.run(lambda *a, **kw: pytest.fail('no sweep on a dry run'), dry_run=True)
    assert tick.execs == []


def test_the_lock_survives_the_exec(tmp_path):
    path = tmp_path / 'lock'
    ready = tmp_path / 'ready'
    child = f"import pathlib, time; pathlib.Path({str(ready)!r}).write_text('x'); time.sleep(30)"
    # the helper alone takes the lock, makes it inheritable and execs the child; this process never holds it
    helper = (f"import fcntl, os, sys\n"
              f"fd = os.open({str(path)!r}, os.O_WRONLY | os.O_CREAT)\n"
              f"fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
              f"os.set_inheritable(fd, True)\n"
              f"os.execv(sys.executable, [sys.executable, '-c', {child!r}])\n")
    probe = ("import fcntl, os, sys\n"
             f"fd = os.open({str(path)!r}, os.O_WRONLY)\n"
             "try:\n    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\nexcept BlockingIOError:\n    sys.exit(7)\n")
    holder = subprocess.Popen([sys.executable, '-c', helper])
    try:
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.05)
        assert ready.exists()
        assert subprocess.run([sys.executable, '-c', probe]).returncode == 7     # held after the exec
    finally:
        holder.kill()
        holder.wait()
    assert subprocess.run([sys.executable, '-c', probe]).returncode == 0         # released with the holder


def test_unexpected_planning_error_alarms_naming_the_project_and_starts_nothing_later(tmp_path):
    tick = Tick(tmp_path)
    tick.plan_error['a'] = ModuleNotFoundError("No module named 'plan'")
    tick.run(lambda *a, **kw: {})
    assert len(tick.alarms) == 1 and 'a' in tick.alarms[0] and 'ModuleNotFoundError' in tick.alarms[0]
    assert [e for e in tick.events if e[0] == 'card'] == []
    assert ('plan', 'b') not in tick.events


def test_an_error_escaping_the_start_of_a_card_stops_every_later_start(tmp_path):
    tick = Tick(tmp_path)
    tick.start_error = RuntimeError('boom')
    tick.run(lambda *a, **kw: {})
    assert len(tick.alarms) == 1 and 'a' in tick.alarms[0] and 'boom' in tick.alarms[0]
    assert [e for e in tick.events if e[0] == 'card'] == [('card', 'a')]


def test_a_card_that_started_and_then_an_escaping_error_starts_no_further_card_or_fix(tmp_path):
    tick = Tick(tmp_path)
    controls.update(tick.controls_file, jobs={'pr_fixes': True})
    for name, project in tick.projects.items():
        tick.projects[name] = dataclasses.replace(project, workflow=workflow.build(
            project={'queue': {'kinds': ['card', 'epic', 'pr_fix']}}, project_name=name))
    fixes = []

    def next_run(*args, **kw):
        args[4](1, [])                      # `start` of the first card succeeds
        raise RuntimeError('after the start')
    with patch.object(cli.next_cards, 'run', next_run), \
         patch.object(cli, 'collect_pr_fixes', lambda machine, project, mode: [7]), \
         patch.object(cli, 'start_pr_fix', lambda machine, project, number, *a: fixes.append(project.name)):
        tick.run(lambda *a, **kw: {})
    assert len(tick.alarms) == 1
    assert [e for e in tick.events if e[0] == 'card'] == [('card', 'a')]
    assert fixes == []                          # no fix of any project after the failed pass


def main_with(run_tick, alarms_seen):
    machine = SimpleNamespace(retro=None, tracker_plugins=[], projects={})
    with patch.object(cli.config, 'load', lambda path: machine), patch.object(cli.tracker, 'load_plugins', lambda p: None), \
         patch.object(cli, 'notifier', lambda m: alarms_seen.append), patch.object(cli, 'run_tick', run_tick):
        return cli.main(['tick'])


@pytest.mark.parametrize('error', [RuntimeError('boom'), kanban_run.KanbanError('boom')])
def test_a_crashed_tick_alarms_and_main_returns_one(error):
    seen = []

    def crash(*a, **kw):
        raise error
    assert main_with(crash, seen) == 1
    assert any('tick crashed' in text and 'boom' in text for text in seen)
