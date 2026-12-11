"""Surface instructions and secret variables supplied to live-check roles."""
from types import SimpleNamespace

import pytest

from vataga.engine import run, surfaces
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
    return SimpleNamespace(loaded=loaded, engine=SimpleNamespace(repository='owner/app'),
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
