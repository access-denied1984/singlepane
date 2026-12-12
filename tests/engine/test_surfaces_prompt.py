"""Surface instructions and secret variables supplied to live-check roles."""
from types import SimpleNamespace
from dataclasses import replace
from pathlib import Path

import pytest

from vataga.engine import run, surfaces
from tests.engine import test_run as base, test_live_check as live
from tests.engine.test_settings import home  # noqa: F401


def context(home, tmp_path, instructions='guide.md', unavailable=()):
    (tmp_path / 'login').write_text('login-secret\n')
    (tmp_path / 'password').write_text('password-secret\n')
    (home.root / 'guide.md').write_text('Open the application.\n')
    home.machine_layer(f'''[stands.app]
up = "up"
down = "down"
[repositories."owner/app".live_check]
roles = ["worker"]
[repositories."owner/app".live_check.surfaces.web]
stand = "app"
instructions = "{instructions}"
[repositories."owner/app".live_check.surfaces.web.env]
QA_LOGIN = "{{file:{tmp_path / 'login'}}}"
QA_PASSWORD = "{{file:{tmp_path / 'password'}}}"
''')
    loaded = home.load()
    result = {'surfaces': ['web'], 'stands': [{'stand': 'app', 'slot': 1, 'outputs': {'url': 'http://127.0.0.1:41873'}}],
              'unavailable': list(unavailable)}
    flow = base.shipped_task()
    flow.scheme.nodes['stand preparation'] = SimpleNamespace(id='stand preparation', kind='action', do='stands up', args={'role': 'worker'})
    return SimpleNamespace(loaded=loaded, engine=SimpleNamespace(repository='owner/app'), flow=flow,
                           round=[{'step': 'stand preparation', 'result': 'ok', 'data': result}])


def test_prompt_has_surface_section(home, tmp_path):
    ctx = context(home, tmp_path)
    text = run.live_check_text(ctx, 'worker', tmp_path)
    for part in ('### Surface web', 'Open the application.', 'stand app, slot 1', 'url=http://127.0.0.1:41873', 'QA_LOGIN', 'QA_PASSWORD'):
        assert part in text


def test_surface_values_not_in_prompt(home, tmp_path):
    ctx = context(home, tmp_path)
    text = run.live_check_text(ctx, 'worker', tmp_path)
    assert 'login-secret' not in text and 'password-secret' not in text
    assert run.live_check_env(ctx, 'worker') == {'QA_LOGIN': 'login-secret', 'QA_PASSWORD': 'password-secret'}


def test_worktree_instructions_read_from_head_folder(home, tmp_path):
    ctx = context(home, tmp_path, instructions='worktree:guide.md')
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'guide.md').write_text('Instructions from the head')
    assert 'Instructions from the head' in run.live_check_text(ctx, 'worker', work)


def test_worktree_instructions_symlink_outside_refused(home, tmp_path):
    ctx = context(home, tmp_path, instructions='worktree:guide.md')
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'guide.md').symlink_to(tmp_path / 'guide.md')
    with pytest.raises(run.LiveCheckError):
        run.live_check_text(ctx, 'worker', work)


def test_worktree_instructions_symlink_loop_is_read_error(home, tmp_path):
    ctx = context(home, tmp_path, instructions='worktree:guide.md')
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'guide.md').symlink_to('guide.md')
    with pytest.raises(run.LiveCheckError, match=r'live_check\.surfaces\.web\.instructions: cannot read'):
        run.live_check_text(ctx, 'worker', work)


@pytest.mark.parametrize('error', [RuntimeError, OSError])
def test_worktree_instruction_resolution_error_is_read_error(home, tmp_path, monkeypatch, error):
    ctx = context(home, tmp_path, instructions='worktree:guide.md')
    work = tmp_path / 'work'
    work.mkdir()
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        if path == work / 'guide.md':
            raise error('symlink loop')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'resolve', resolve)
    with pytest.raises(run.LiveCheckError, match=r'live_check\.surfaces\.web\.instructions: cannot read'):
        run.live_check_text(ctx, 'worker', work)


@pytest.mark.parametrize('error', [RuntimeError, OSError])
def test_worktree_root_resolution_error_is_read_error(home, tmp_path, monkeypatch, error):
    ctx = context(home, tmp_path, instructions='worktree:guide.md')
    work = tmp_path / 'work'
    work.mkdir()
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        if path == work:
            raise error('filesystem error')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'resolve', resolve)
    with pytest.raises(run.LiveCheckError, match=r'live_check\.surfaces\.web\.instructions: cannot read'):
        run.live_check_text(ctx, 'worker', work)


def test_regular_instruction_symlink_loop_is_read_error(home, tmp_path):
    ctx = context(home, tmp_path, instructions='loop.md')
    (home.root / 'loop.md').symlink_to('loop.md')
    with pytest.raises(run.LiveCheckError, match=r'live_check\.surfaces\.web\.instructions: cannot read'):
        run.live_check_text(ctx, 'worker', tmp_path)


@pytest.mark.parametrize("error", [RuntimeError, OSError])
def test_regular_instruction_resolution_error_is_read_error(home, tmp_path, monkeypatch, error):
    ctx = context(home, tmp_path)
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        if path == home.root / 'guide.md':
            raise error('filesystem error')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'resolve', resolve)
    with pytest.raises(run.LiveCheckError, match=r'live_check\.surfaces\.web\.instructions: cannot read'):
        run.live_check_text(ctx, 'worker', tmp_path)


def test_unavailable_surface_listed(home, tmp_path):
    ctx = context(home, tmp_path, unavailable=['app'])
    assert 'unavailable: app did not come up' in run.live_check_text(ctx, 'worker', tmp_path)


def test_env_conflicts_by_reference():
    a = surfaces.Surface('web', 'app', (), '', {'QA_LOGIN': '{file:/missing-a}'})
    b = surfaces.Surface('api', 'app', (), '', {'QA_LOGIN': '{file:/missing-b}'})
    conflicts = surfaces.env_conflicts([a, b], {})
    assert 'web' in str(conflicts) and 'api' in str(conflicts) and 'QA_LOGIN' in str(conflicts)


def test_role_not_in_live_check_roles_gets_nothing(home, tmp_path):
    ctx = context(home, tmp_path)
    assert run.live_check_text(ctx, 'reviewer', tmp_path) == ''
    assert run.live_check_env(ctx, 'reviewer') == {}


def test_result_scrubbed_of_surface_values(home, tmp_path):
    ctx = context(home, tmp_path)
    assert 'password-secret' not in str(run.redacted(ctx, 'worker', {'summary': 'password-secret'}))


@pytest.mark.parametrize("word,data", [("no scenario", {"errors": ["bad"]}), ("no tool", {"tools": ["browser"], "install": []})])
def test_latest_stand_failure_does_not_reuse_older_surfaces(home, tmp_path, word, data):
    ctx = context(home, tmp_path)
    ctx.round.append({'step': 'stand preparation', 'result': word, 'data': data})
    assert run.stands_of_round(ctx) == data
    assert run.live_check_text(ctx, 'worker', tmp_path) == ''
    assert run.live_check_env(ctx, 'worker') == {}


def test_unrelated_action_does_not_override_stand_result(home, tmp_path):
    ctx = context(home, tmp_path)
    expected = ctx.round[0]['data']
    ctx.flow.scheme.nodes['other'] = SimpleNamespace(id='other', kind='action', do='other action', args={})
    ctx.round.append({'step': 'other', 'result': 'ok', 'data': {'surfaces': []}})
    assert run.stands_of_round(ctx) == expected


def engine_with_surface(tmp_path, monkeypatch, script=None):
    monkeypatch.setitem(run.ACTIONS, "stands up", run.ACTIONS["branch"])
    secret = tmp_path / 'password'
    secret.write_text('password-secret\n')
    config = f'''[repositories.demo.live_check]
roles = ["worker"]
[repositories.demo.live_check.surfaces.web.env]
QA_PASSWORD = "{{file:{secret}}}"
'''
    found, agent = live.engine(tmp_path, config, script=script)
    found.workflow = base.flow('take task', 'branch', 'stand preparation', 'worker')
    node = found.workflow.scheme.nodes['stand preparation']
    found.workflow.scheme.nodes['stand preparation'] = replace(node, kind='action', role='', do='stands up', args={'role': 'worker'})
    base.engine_step(found)
    base.engine_step(found)
    base.journal(tmp_path).append({'step': 'stand preparation', 'result': 'ok', 'source': 'engine',
                                   'data': {'surfaces': ['web'], 'stands': [], 'unavailable': []}})
    return found, agent


def test_surface_secret_absent_from_role_started_entry(tmp_path, monkeypatch):
    found, agent = engine_with_surface(tmp_path, monkeypatch)
    assert base.engine_step(found).result == 'started'
    started = next(e for e in base.journal(tmp_path).read() if e.get('started') == 'worker' and e.get('handle'))
    assert agent.started[0]['env'] == {'QA_PASSWORD': 'password-secret'}
    assert 'password-secret' not in agent.started[0]['prompt']
    assert 'password-secret' not in str(started)


def test_surface_secret_scrubbed_from_recorded_role_result(tmp_path, monkeypatch):
    script = {**base.SCRIPT, 'worker': [('done', {'summary': 'password-secret'})]}
    found, agent = engine_with_surface(tmp_path, monkeypatch, script)
    assert base.engine_step(found).result == 'started'
    received = []
    read_result = agent.result
    def result_with_hidden(handle, hidden=()):
        received.extend(hidden)
        return read_result(handle, hidden)
    monkeypatch.setattr(agent, 'result', result_with_hidden)
    assert base.engine_step(found).result == 'done'
    assert 'password-secret' in received
    result = next(e for e in base.journal(tmp_path).read() if e.get('step') == 'worker')
    assert result['data']['summary'] == '***'
    assert 'password-secret' not in str(result)


def test_stopped_role_scrub_uses_pinned_stand_result(tmp_path, monkeypatch):
    found, agent = engine_with_surface(tmp_path, monkeypatch)
    assert base.engine_step(found).result == 'started'
    entries = base.journal(tmp_path).read()
    started = next(e for e in entries if e.get('started') == 'worker' and e.get('handle'))
    received = []
    monkeypatch.setattr(agent, 'scrub', lambda handle, hidden: received.extend(hidden or []) or True, raising=False)
    found.workflow = None
    assert run.scrub_stopped(found, entries, {'stopping': [{'step': 'worker', 'handle': started['handle']}]})
    assert 'password-secret' in received
