"""Choice and ownership of stands for a live check."""
from types import SimpleNamespace
from functools import partial
from datetime import datetime, timedelta, timezone

import pytest

from vataga.engine import providers, run, stands, surfaces, tools, walk
from vataga.accounts.usage import Window, Windows
from vataga.engine.walk.scenarios import Scenario, Selection, Step
from tests.engine.cases import facts
from tests.engine.test_settings import home  # noqa: F401


CONFIG = '''
[stands.app]
up = ""
down = ""
[stands.app.outputs]
url = "ready"
[repositories."owner/app".live_check]
roles = ["qa"]
[repositories."owner/app".live_check.surfaces.web]
stand = "app"
'''


class Journal:
    def __init__(self):
        self.entries = []

    def append(self, entry):
        self.entries.append(entry)

    def read(self):
        return self.entries


@pytest.fixture
def context(home, tmp_path, monkeypatch):
    def make(config=CONFIG):
        home.machine_layer(config)
        loaded = home.load()
        engine = SimpleNamespace(repository="owner/app", loaded=loaded, state=tmp_path, now=lambda: 42)
        ctx = SimpleNamespace(loaded=loaded, engine=engine, args={"role": "qa"}, entries=[], round=[],
                              ref=SimpleNamespace(text=lambda: "owner/app#12"), branch="task/12",
                              facts=facts(head="abc"), flow=SimpleNamespace(per_of=lambda step: []), journal=Journal())
        monkeypatch.setattr(run, "workspace", lambda ctx: str(tmp_path))
        monkeypatch.setattr(walk, "select", lambda *args: Selection([Scenario("example", "body", [Step("Then", "ready")])]))
        monkeypatch.setattr(tools, "pick", lambda *args: "ok")
        monkeypatch.setattr(run, "marks", lambda *args: {})
        return ctx
    return make


def action(ctx):
    return run.ACTIONS["stands up"].run(ctx, "bring up")


def test_no_surfaces_is_none_without_reads(context, monkeypatch):
    ctx = context('[repositories."owner/app".live_check]\nroles = ["qa"]\n')
    monkeypatch.setattr(walk, "select", lambda *args: pytest.fail("read scenarios"))
    assert action(ctx).result == "none"
    assert not (stands.folder(ctx.loaded) / "stands.lock").exists()


def test_no_surfaces_allows_next_role_with_engine_secret(tmp_path, monkeypatch):
    from tests.engine.test_scheme_run import PROBE, REF, journal, probe
    from tests.engine.test_qa_prompt import feature

    secret = tmp_path / 'password'
    secret.write_text('engine')
    nodes = '''
[workflows."probe".nodes."bring up"]
kind = "action"
do = "stands up"
args = { role = "qa" }
passes = ["none"]
next = "reviewer"
'''
    text = PROBE.replace('next = "reviewer"', 'next = "bring up"', 1)
    text = text.replace('role = "reviewer"', 'role = "qa"', 1).replace("result == 'no_go'", "result == 'fail'") + nodes
    repository = f'live_check = {{ roles = ["qa"], env = {{ PASSWORD = "{{file:{secret}}}" }} }}\n'
    world, agent, engine = probe(tmp_path, text, {'worker': [('done', {})], 'qa': [('pass', {})]}, repository)
    original_start = agent.start
    monkeypatch.setattr(agent, 'start', lambda *args, env=None, **kwargs: original_start(*args, **kwargs))
    for _ in range(20):
        outcome = run.step(engine, REF)
        if getattr(outcome.decision, 'name', None) == 'worker' and outcome.result == 'started':
            feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'original')
        if getattr(outcome.decision, 'name', None) == 'reviewer' and outcome.result == 'started':
            break
    else:
        pytest.fail(f'role did not start: {outcome}')
    assert any(e.get('step') == 'bring up' and e.get('result') == 'none' for e in journal(engine))
    assert any(item['role'] == 'qa' for item in agent.started)


def test_unlisted_role_allows_next_role_with_engine_secret(tmp_path, monkeypatch):
    from tests.engine.test_scheme_run import PROBE, REF, journal, probe
    from tests.engine.test_qa_prompt import feature

    secret = tmp_path / 'password'
    secret.write_text('engine')
    nodes = '''
[workflows."probe".nodes."bring up"]
kind = "action"
do = "stands up"
args = { role = "qa" }
passes = ["none"]
next = "reviewer"
'''
    text = PROBE.replace('next = "reviewer"', 'next = "bring up"', 1)
    text = text.replace('role = "reviewer"', 'role = "qa"', 1).replace("result == 'no_go'", "result == 'fail'") + nodes
    repository = f'live_check = {{ roles = [], surfaces = {{ web = {{ env = {{ PASSWORD = "{{file:{secret}}}" }} }} }} }}\n'
    world, agent, engine = probe(tmp_path, text, {'worker': [('done', {})], 'qa': [('pass', {})]}, repository)
    original_start = agent.start
    monkeypatch.setattr(agent, 'start', lambda *args, env=None, **kwargs: original_start(*args, **kwargs))
    for _ in range(20):
        outcome = run.step(engine, REF)
        if getattr(outcome.decision, 'name', None) == 'worker' and outcome.result == 'started':
            feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'original')
        if getattr(outcome.decision, 'name', None) == 'reviewer' and outcome.result == 'started':
            break
    else:
        pytest.fail(f'role did not start: {outcome}')
    assert any(e.get('step') == 'bring up' and e.get('result') == 'none' for e in journal(engine))
    assert any(item['role'] == 'qa' for item in agent.started)


def test_role_not_listed_is_none(context, monkeypatch):
    ctx = context(CONFIG.replace('roles = ["qa"]', 'roles = []'))
    monkeypatch.setattr(walk, "select", lambda *args: pytest.fail("read scenarios"))
    assert action(ctx).result == "none"
    assert not (stands.folder(ctx.loaded) / "stands.lock").exists()


def test_no_scenario_fails_closed(context, monkeypatch):
    ctx = context()
    monkeypatch.setattr(walk, "select", lambda *args: Selection(errors=["no Then"]))
    assert action(ctx).result == "no scenario"
    assert not (stands.folder(ctx.loaded) / "stands.lock").exists()


def test_no_then_in_qa_section_fails_closed(tmp_path, monkeypatch):
    from dataclasses import replace
    from tests.engine.test_scheme_run import PROBE, REF, journal, probe

    nodes = '''
[workflows."probe".nodes."bring up"]
kind = "action"
do = "stands up"
args = { role = "qa" }
passes = ["ok"]
next = "reviewer"
'''
    text = PROBE.replace('next = "reviewer"', 'next = "bring up"', 1) + nodes
    text += '\n[stands.app]\nup = ""\ndown = ""\n'
    repository = 'live_check = { roles = ["qa"], surfaces = { web = { stand = "app" } } }\n'
    world, agent, engine = probe(tmp_path, text, repository=repository)
    monkeypatch.setattr(tools, 'pick', lambda *args: 'ok')
    task = engine.tracker.task
    monkeypatch.setattr(engine.tracker, 'task', lambda number: replace(
        task(number), body='## QA\nScenario: incomplete\n  Given a running service\n  When a request arrives\n'))

    for _ in range(20):
        outcome = run.step(engine, REF)
        if outcome.decision.name == 'bring up':
            break
    else:
        pytest.fail('stand action did not run')

    assert outcome.result == 'no scenario'
    result = next(e for e in journal(engine) if e.get('step') == 'bring up')
    assert any('has no Then step' in error for error in result['data']['errors'])
    assert not (stands.folder(engine.loaded) / 'stands.lock').exists()


def test_env_conflict_takes_nothing(context):
    ctx = context(CONFIG + '\n[repositories."owner/app".live_check.env]\nPASSWORD = "{file:/tmp/a}"\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{file:/tmp/b}"\n')
    result = action(ctx)
    assert result.result == "failed" and "PASSWORD" in str(result.data)
    assert not (stands.folder(ctx.loaded) / "stands.lock").exists()


@pytest.mark.parametrize("choice, expected", [("no tool", "no tool"), ("closed", None)])
def test_tool_choice_takes_nothing(context, monkeypatch, choice, expected):
    ctx = context()
    monkeypatch.setattr(tools, "pick", lambda *args: choice)
    result = action(ctx)
    assert (result.result if isinstance(result, run.Done) else None) == expected
    assert not (stands.folder(ctx.loaded) / "stands.lock").exists()


def test_chosen_surface_takes_slot(context):
    ctx = context()
    result = action(ctx)
    assert result.result == "ok"
    assert result.data["stands"] == [{"stand": "app", "slot": 1, "outputs": {"url": "ready"}}]
    assert stands.read(stands.folder(ctx.loaded))[0].state == "held"
    assert ctx.journal.entries[0]["handle"] is None


def test_busy_stand_waits_with_holder(context):
    ctx = context()
    where = stands.folder(ctx.loaded)
    stands.take(where, {"app": 1}, ("owner/app", "owner/app#13", 0), {}, 1)
    result = action(ctx)
    assert result.note == "waiting for stand app (held by owner/app#13)"
    assert stands.take_waiters(where, "app") == [("owner/app", "owner/app#12")]


def test_crash_after_take_before_entry(context):
    ctx = context()
    def crash(entry):
        raise RuntimeError("crash")
    ctx.journal.append = crash
    with pytest.raises(RuntimeError):
        action(ctx)
    ctx.journal = Journal()
    assert action(ctx).result == "ok"
    claims = stands.read(stands.folder(ctx.loaded))
    assert len(claims) == 1 and claims[0].round == 0



def test_crash_then_end_without_started_keeps_round_before_end(context, monkeypatch):
    ctx = context()
    ctx.entries = [{"step": "gate", "result": "ok"}]
    ctx.journal.entries = list(ctx.entries)
    ctx.flow.on_end = lambda: None
    ctx.flow.again_when = lambda: False
    def crash(entry):
        raise RuntimeError("crash")
    append = ctx.journal.append
    ctx.journal.append = crash
    with pytest.raises(RuntimeError):
        action(ctx)
    ctx.journal.append = append
    monkeypatch.setattr(run, "release_branch", lambda ctx: None)
    monkeypatch.setattr(run, "again_value", lambda ctx: None)
    run.ended(ctx, SimpleNamespace(reason="stopped"))
    claim = stands.read(stands.folder(ctx.loaded))[0]
    ended = next(i for i, entry in enumerate(ctx.journal.entries) if "ended" in entry)
    assert not any("started" in entry for entry in ctx.journal.entries)
    assert claim.round < ended

def test_records_masked(context, tmp_path, monkeypatch):
    secret = tmp_path / "password"
    secret.write_text("private-value\n")
    ctx = context(CONFIG.replace('url = "ready"', 'url = "private-value"') + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    monkeypatch.setattr(walk, "select", lambda *args: Selection([Scenario("private-value", "body", [Step("Then", "private-value")])]))
    result = action(ctx)
    assert "private-value" not in str((result.data, ctx.journal.entries))
    assert "***" in str((result.data, ctx.journal.entries))


def test_folder_uses_machine_settings(context):
    ctx = context()
    from vataga.engine import settings
    assert stands.folder(ctx.loaded) == ctx.loaded.files[settings.MACHINE].parent


def test_qa_walks_journalled_selection(tmp_path, monkeypatch):
    from tests.engine.test_scheme_run import PROBE, REF, journal, probe
    from tests.engine.test_qa_prompt import feature

    nodes = """
[workflows."probe".nodes."qa gate"]
kind = "wait"
until = "true"
next = "bring up"

[workflows."probe".nodes."bring up"]
kind = "action"
do = "stands up"
args = { role = "qa" }
passes = ["ok"]
next = "reviewer"
"""
    text = PROBE.replace('next = "reviewer"', 'next = "qa gate"', 1)
    text = text.replace('role = "reviewer"', 'role = "qa"', 1).replace("result == 'no_go'", "result == 'fail'") + nodes
    text += '\n[stands.app]\nup = ""\ndown = ""\n'
    repository = 'live_check = { roles = ["qa"], surfaces = { web = { stand = "app" } } }\n'
    world, agent, engine = probe(tmp_path, text, {"worker": [("done", {})], "qa": [("pass", {})]}, repository)
    monkeypatch.setattr(tools, 'pick', lambda *args: 'ok')
    for _ in range(20):
        outcome = run.step(engine, REF)
        if outcome.decision.name == 'worker' and outcome.result == 'started':
            feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'original')
        if outcome.decision.name == 'bring up' and outcome.result == 'ok':
            break
    else:
        pytest.fail('stand action did not finish')
    recorded = next(e['data']['check'] for e in journal(engine) if e.get('step') == 'bring up')
    feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'changed')
    for _ in range(5):
        outcome = run.step(engine, REF)
        if outcome.decision.name == 'reviewer' and outcome.result == 'started':
            break
    else:
        pytest.fail('role did not start')
    started = next(e for e in journal(engine) if e.get('started') == 'reviewer' and 'check' in e)
    assert started['check'] == recorded
    assert 'Scenario: original' in agent.started[-1]['prompt']
    assert 'Scenario: changed' not in agent.started[-1]['prompt']


def test_command_stand_fails_with_explanation(context):
    ctx = context(CONFIG.replace('up = ""', 'up = "start"'))
    result = action(ctx)
    assert result.result == 'failed'
    assert result.data['reason'] == 'stand commands arrive with #765'


def test_no_chosen_surface_does_not_take(context, monkeypatch):
    ctx = context()
    monkeypatch.setattr(surfaces, 'choose', lambda *args: ([], []))
    result = action(ctx)
    assert result.result == 'none'
    assert result.data['check']['scenarios'][0]['name'] == 'example'
    assert not (stands.folder(ctx.loaded) / 'stands.lock').exists()


def test_without_uses_previous_failed_stands(context, monkeypatch):
    ctx = context()
    where = stands.folder(ctx.loaded)
    claims = stands.take(where, {'app': 1}, ('owner/app', 'owner/app#12', 0), {}, 1)
    stands.update(where, 'app', claims[0].slot, state='held')
    previous = {'surfaces': ['web'], 'check': {'scenarios': []}, 'stands': [],
                'failed': [{'stand': 'api', 'slot': 1, 'exit': 1, 'tail': ''}]}
    ctx.args['without'] = True
    monkeypatch.setattr(run, 'stands_of_round', lambda ctx, role=None, result=None: previous)
    monkeypatch.setattr(walk, 'select', lambda *args: pytest.fail('selection read again'))
    result = action(ctx)
    assert result.result == 'ok'
    assert result.data['unavailable'] == ['api']
    assert result.data['stands'][0]['stand'] == 'app'


def test_release_during_waiter_registration_retries_claim(context, monkeypatch):
    ctx = context()
    where = stands.folder(ctx.loaded)
    stands.take(where, {"app": 1}, ("owner/app", "owner/app#13", 0), {}, 1)
    add = stands.add_waiter
    def release_before_register(folder, name, repository, ref):
        stands.release(folder, name, 1)
        add(folder, name, repository, ref)
    monkeypatch.setattr(stands, "add_waiter", release_before_register)
    assert action(ctx).result == "ok"
    assert stands.read(where)[0].ref == "owner/app#12"




def test_masks_output_key(context, tmp_path):
    secret = tmp_path / "password"
    secret.write_text("url")
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    result = action(ctx)
    assert "url" not in str((result.data, ctx.journal.entries))


def test_real_tool_choice_banned_capable_and_open_incapable(context, monkeypatch):
    config = CONFIG + """
[roles.qa]
tools = ["browser"]
[models]
banned = ["claude:sonnet"]
[agents.claude.tools.browser]
args = []
check = "true"
install = "install browser"
"""
    ctx = context(config)
    now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    windows = Windows(Window(0, now + timedelta(hours=2)), Window(0, now + timedelta(hours=48)))
    ctx.engine.now = lambda: now
    ctx.engine.choose = partial(providers.choose, readers={"claude": lambda *a: windows, "codex": lambda *a: windows})
    monkeypatch.undo()
    monkeypatch.setattr(run, "workspace", lambda ctx: "/tmp")
    monkeypatch.setattr(walk, "select", lambda *args: Selection([Scenario("example", "body", [Step("Then", "ready")])]))
    result = action(ctx)
    assert result.result == "no tool"
    assert result.data["tools"] == ["browser"]
    assert not (stands.folder(ctx.loaded) / "stands.lock").exists()


def test_real_tool_choice_closed_capable_waits(context, monkeypatch):
    config = CONFIG + """
[roles.qa]
tools = ["browser"]
models = ["claude:sonnet"]
[agents.claude.tools.browser]
args = []
check = "true"
install = "install browser"
"""
    ctx = context(config)
    now = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    windows = Windows(Window(100, now + timedelta(hours=2)), Window(0, now + timedelta(hours=48)))
    ctx.engine.now = lambda: now
    ctx.engine.choose = partial(providers.choose, readers={"claude": lambda *a: windows})
    monkeypatch.undo()
    monkeypatch.setattr(run, "workspace", lambda ctx: "/tmp")
    monkeypatch.setattr(walk, "select", lambda *args: Selection([Scenario("example", "body", [Step("Then", "ready")])]))
    result = action(ctx)
    assert isinstance(result, run.Pending)
    assert "reopens 2026-12-04 14:00 UTC" in result.note
    assert not (stands.folder(ctx.loaded) / "stands.lock").exists()


@pytest.mark.parametrize('value', ['scenarios', '1'])
def test_secret_matching_schema_or_slot_preserves_record_shape(context, tmp_path, value, monkeypatch):
    secret = tmp_path / 'password'
    secret.write_text(value)
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    ctx.ref = SimpleNamespace(text=lambda: 'owner/app#two')
    ctx.branch = 'task/two'
    monkeypatch.setattr(run, 'workspace', lambda ctx: '/tmp/safe')
    result = action(ctx)
    assert result.result == 'ok'
    assert result.data['check']['scenarios'][0]['steps'][0]['keyword'] == 'Then'
    assert result.data['stands'][0]['slot'] == 1
    assert ctx.journal.entries[0]['check']['scenarios']
    assert ctx.journal.entries[0]['stands'][0]['slot'] == 1





@pytest.mark.parametrize('value', ['scenarios', '1'])
def test_record_preserves_selection_when_node_is_role(context, tmp_path, monkeypatch, value):
    secret = tmp_path / 'password'
    secret.write_text(value)
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.env]\nPASSWORD = "{{file:{secret}}}"\n')
    ctx.ref = SimpleNamespace(text=lambda: 'owner/app#two')
    ctx.branch = 'task/two'
    ctx.do = 'stands up'
    ctx.fresh_head = lambda: ctx.facts.head
    ctx.per = lambda head: {}
    monkeypatch.setattr(run, 'workspace', lambda ctx: '/tmp/safe')
    monkeypatch.setattr(walk, 'select', lambda *args: Selection([Scenario('original', 'body', [Step('Then', f'ready {value}')])]))
    result = run.ACTIONS['stands up'].run(ctx, 'qa')
    run.record(ctx, 'qa', result)
    entry = ctx.journal.entries[-1]
    assert entry['data']['stands'][0]['slot'] == 1
    assert entry['data']['check']['scenarios'][0]['steps'][0]['text'] == 'ready ***'
    ctx.round = ctx.journal.entries
    monkeypatch.setattr(run, 'action_of', lambda flow, node: ('stands up', {'role': 'qa'}) if node == 'qa' else None)
    monkeypatch.setattr(walk, 'select', lambda *args: pytest.fail('selected again'))
    selected = run.check_selection(ctx, 'qa', '/tmp/safe')
    assert selected.scenarios[0].name == 'original'
    assert selected.scenarios[0].steps[0].text == 'ready ***'


def test_recover_after_started_uses_original_selection_and_claim(context, monkeypatch):
    ctx = context()
    update = stands.update
    def crash(*args, **kwargs):
        raise RuntimeError('crash after started')
    monkeypatch.setattr(stands, 'update', crash)
    with pytest.raises(RuntimeError):
        action(ctx)
    started = ctx.journal.entries[:]
    monkeypatch.setattr(stands, 'update', update)
    monkeypatch.setattr(walk, 'select', lambda *args: pytest.fail('selected again'))
    monkeypatch.setattr(surfaces, 'choose', lambda *args: pytest.fail('chose again'))
    result = run.ACTIONS['stands up'].recover(ctx, 'bring up', started)
    assert result.result == 'ok'
    assert result.data['check'] == started[-1]['check']
    assert result.data['stands'][0]['outputs'] == {'url': 'ready'}
    assert len(stands.read(stands.folder(ctx.loaded))) == 1




def test_engine_recovers_started_after_scenario_change(tmp_path, monkeypatch):
    from tests.engine.test_scheme_run import PROBE, REF, journal, probe
    from tests.engine.test_qa_prompt import feature

    nodes = '''
[workflows."probe".nodes."bring up"]
kind = "action"
do = "stands up"
args = { role = "qa" }
passes = ["ok"]
next = "reviewer"
'''
    text = PROBE.replace('next = "reviewer"', 'next = "bring up"', 1)
    text = text.replace('role = "reviewer"', 'role = "qa"', 1).replace("result == 'no_go'", "result == 'fail'") + nodes
    text += '\n[stands.app]\nup = ""\ndown = ""\n'
    repository = 'live_check = { roles = ["qa"], surfaces = { web = { stand = "app" } } }\n'
    world, agent, engine = probe(tmp_path, text, {'worker': [('done', {})], 'qa': [('pass', {})]}, repository)
    monkeypatch.setattr(tools, 'pick', lambda *args: 'ok')
    update = stands.update
    def crash(*args, **kwargs):
        raise RuntimeError('crash after started')
    for _ in range(20):
        try:
            outcome = run.step(engine, REF)
        except RuntimeError as error:
            assert str(error) == 'crash after started'
            break
        if outcome.decision.name == 'worker' and outcome.result == 'started':
            feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'original')
            monkeypatch.setattr(stands, 'update', crash)
    else:
        pytest.fail('stand action did not crash')
    recorded = next(e['check'] for e in journal(engine) if e.get('started') == 'bring up' and 'check' in e)
    feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'changed')
    monkeypatch.setattr(stands, 'update', update)
    monkeypatch.setattr(surfaces, 'choose', lambda *args: pytest.fail('chose again'))
    outcome = run.step(engine, REF)
    assert outcome.result == 'ok'
    result = next(e for e in journal(engine) if e.get('step') == 'bring up')
    assert result['data']['check'] == recorded
    for _ in range(5):
        outcome = run.step(engine, REF)
        if outcome.decision.name == 'reviewer' and outcome.result == 'started':
            break
    assert 'Scenario: original' in agent.started[-1]['prompt']
    assert 'Scenario: changed' not in agent.started[-1]['prompt']


def test_role_starts_after_stand_with_source_secret(tmp_path, monkeypatch):
    from tests.engine.test_scheme_run import PROBE, REF, journal, probe
    from tests.engine.test_qa_prompt import feature

    secret = tmp_path / 'password'
    secret.write_text('engine')
    nodes = '''
[workflows."probe".nodes."bring up"]
kind = "action"
do = "stands up"
args = { role = "qa" }
passes = ["ok"]
next = "reviewer"
'''
    text = PROBE.replace('next = "reviewer"', 'next = "bring up"', 1)
    text = text.replace('role = "reviewer"', 'role = "qa"', 1).replace("result == 'no_go'", "result == 'fail'") + nodes
    text += '\n[stands.app]\nup = ""\ndown = ""\n'
    repository = f'live_check = {{ roles = ["qa"], surfaces = {{ web = {{ stand = "app", env = {{ PASSWORD = "{{file:{secret}}}" }} }} }} }}\n'
    world, agent, engine = probe(tmp_path, text, {'worker': [('done', {})], 'qa': [('pass', {})]}, repository)
    monkeypatch.setattr(tools, 'pick', lambda *args: 'ok')
    original_start = agent.start
    monkeypatch.setattr(agent, 'start', lambda *args, env=None, **kwargs: original_start(*args, **kwargs))
    for _ in range(20):
        outcome = run.step(engine, REF)
        if getattr(outcome.decision, 'name', None) == 'worker' and outcome.result == 'started':
            feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'original')
        if getattr(outcome.decision, 'name', None) == 'bring up' and outcome.result == 'ok':
            recorded = next(e['data']['check'] for e in journal(engine) if e.get('step') == 'bring up')
            feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'changed')
        if getattr(outcome.decision, 'name', None) == 'reviewer' and outcome.result == 'started':
            break
    else:
        pytest.fail('role did not start after stand')
    started = next(e for e in journal(engine) if e.get('started') == 'reviewer' and e.get('runs') == 'agent')
    assert started['check'] == recorded
    assert started['source'] == '***'
    assert 'Scenario: original' in agent.started[-1]['prompt']
    assert 'Scenario: changed' not in agent.started[-1]['prompt']
    assert 'engine' not in str(started)




def test_secret_keyword_is_masked_and_verdict_remains_checkable(context, tmp_path):
    secret = tmp_path / 'password'
    secret.write_text('Then')
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    result = action(ctx)
    record = result.data['check']
    assert 'Then' not in str((result.data, ctx.journal.entries))
    report = {'scenarios': [{'scenario': 'example', 'steps': [{'step': 'ready', 'result': 'pass', 'evidence': 'ok'}]}], 'findings': []}
    assert walk.problems('pass', report, record) == []





@pytest.mark.parametrize('value', ['web', 'app', 'bring', 'failed'])
def test_identifier_secret_collision_refuses_without_claim(context, tmp_path, value):
    secret = tmp_path / 'password'
    secret.write_text(value)
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    with pytest.raises(run.LiveCheckError) as error:
        action(ctx)
    assert value not in str(error.value)
    assert not ctx.journal.entries
    assert not (stands.folder(ctx.loaded) / 'stands.lock').exists()


def test_engine_refuses_node_collision_before_started(context, tmp_path, monkeypatch):
    secret = tmp_path / 'password'
    secret.write_text('bring')
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    def executor(ctx, step):
        ctx.do = 'stands up'
        return run.KINDS['action']
    monkeypatch.setattr(run, 'executor', executor)
    outcome = run.run_step(ctx, 'bring up')
    assert isinstance(outcome.decision, run.Wait)
    assert 'configuration' in outcome.note.lower()
    assert 'bring' not in outcome.note
    assert not ctx.journal.entries
    assert not (stands.folder(ctx.loaded) / 'stands.lock').exists()


def test_multiple_command_stands_all_leave_starting(context):
    config = CONFIG.replace('up = ""', 'up = "start"') + '''
[stands.api]
up = "start-api"
down = ""
[repositories."owner/app".live_check.surfaces.api]
stand = "api"
'''
    ctx = context(config)
    result = action(ctx)
    assert result.result == 'failed'
    assert {item['stand'] for item in result.data['failed']} == {'app', 'api'}
    assert {claim.state for claim in stands.read(stands.folder(ctx.loaded))} == {'stopping'}


@pytest.mark.parametrize('change', ['released', 'replaced', 'stopping'])
def test_changed_claim_is_not_marked_held(context, monkeypatch, change):
    ctx = context()
    where = stands.folder(ctx.loaded)
    append = ctx.journal.append
    def change_after_take(entry):
        append(entry)
        if change != 'stopping':
            stands.release(where, 'app', 1)
            if change == 'replaced':
                stands.take(where, {'app': 1}, ('owner/app', 'owner/app#13', 0), {}, 1)
        else:
            stands.update(where, 'app', 1, state='stopping')
    monkeypatch.setattr(ctx.journal, 'append', change_after_take)
    result = action(ctx)
    assert result.result != 'ok'
    claims = stands.read(where)
    if change == 'replaced':
        assert claims[0].ref == 'owner/app#13' and claims[0].state == 'starting'
    if change == 'stopping':
        assert claims[0].state == 'stopping'


def test_engine_masks_general_started_fields(context, tmp_path, monkeypatch):
    secret = tmp_path / 'password'
    secret.write_text('private-value')
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    ctx.branch = 'task/private-value'
    ctx.facts = facts(head='head-private-value')
    ctx.fresh_head = lambda: ctx.facts.head
    ctx.per = lambda head: {}
    def executor(ctx, step):
        ctx.do = 'stands up'
        return run.KINDS['action']
    monkeypatch.setattr(run, 'executor', executor)
    outcome = run.run_step(ctx, 'bring up')
    assert outcome.result is None
    assert 'private-value' not in str(ctx.journal.entries)
    path = stands.folder(ctx.loaded) / 'stands.json'
    assert not path.exists() or 'private-value' not in path.read_text()


@pytest.mark.parametrize('field', ['branch', 'head', 'down', 'ref'])
def test_secret_in_claim_context_refuses_before_write(context, tmp_path, field):
    secret = tmp_path / 'password'
    secret.write_text('private-value')
    config = CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n'
    if field == 'down':
        config = config.replace('down = ""', 'down = "private-value"')
    ctx = context(config)
    if field == 'branch':
        ctx.branch = 'task/private-value'
    elif field == 'head':
        ctx.facts = facts(head='head-private-value')
    elif field == 'ref':
        ctx.ref = SimpleNamespace(text=lambda: 'owner/app#private-value')
    with pytest.raises(run.LiveCheckError):
        action(ctx)
    path = stands.folder(ctx.loaded) / 'stands.json'
    assert not path.exists() or 'private-value' not in path.read_text()
    assert not ctx.journal.entries


@pytest.mark.parametrize('collision', ['remote', 'thread', 'comment'])
def test_role_started_record_refuses_surface_secret(tmp_path, monkeypatch, collision):
    from tests.engine.test_scheme_run import PROBE, REF, journal, probe
    from tests.engine.test_qa_prompt import feature

    secret = tmp_path / 'password'
    secret.write_text('private-value')
    nodes = '''
[workflows."probe".nodes."bring up"]
kind = "action"
do = "stands up"
args = { role = "qa" }
passes = ["ok"]
next = "reviewer"
'''
    text = PROBE.replace('next = "reviewer"', 'next = "bring up"', 1)
    text = text.replace('role = "reviewer"', 'role = "qa"', 1).replace("result == 'no_go'", "result == 'fail'") + nodes
    text += '\n[stands.app]\nup = ""\ndown = ""\n'
    repository = f'live_check = {{ roles = ["qa"], surfaces = {{ web = {{ stand = "app", env = {{ PASSWORD = "{{file:{secret}}}" }} }} }} }}\n'
    world, agent, engine = probe(tmp_path, text, {'worker': [('done', {})], 'qa': [('pass', {})]}, repository)
    monkeypatch.setattr(tools, 'pick', lambda *args: 'ok')
    for _ in range(20):
        outcome = run.step(engine, REF)
        if outcome.decision.name == 'worker' and outcome.result == 'started':
            feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'original')
        if outcome.decision.name == 'bring up' and outcome.result == 'ok':
            break
    else:
        pytest.fail('stand action did not finish')
    if collision == 'remote':
        monkeypatch.setattr(run, 'remote_head', lambda ctx: 'remote-private-value')
    else:
        snapshot = {'thread-private-value': {'comment': 'updated'}} if collision == 'thread' else {'thread': {'comment-private-value': 'updated'}}
        monkeypatch.setattr(run, 'snapshot_of', lambda ctx, role: snapshot)
    original_start = agent.start
    monkeypatch.setattr(agent, 'start', lambda *args, env=None, **kwargs: original_start(*args, **kwargs))
    outcome = run.step(engine, REF)
    assert outcome.result is None
    assert 'private-value' not in str(journal(engine))
    assert not any(e.get('started') == 'reviewer' and e.get('runs') == 'agent' for e in journal(engine))
    assert not any(item['role'] == 'qa' for item in agent.started)


def test_engine_recovery_waits_on_identifier_collision(context, tmp_path, monkeypatch):
    secret = tmp_path / 'password'
    secret.write_text('web')
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    ctx.entries = [{'started': 'bring up', 'surfaces': ['web'], 'check': {}, 'stands': []}]
    ctx.journal.entries = list(ctx.entries)
    ctx.token = ''
    def executor(ctx, step):
        ctx.do = 'stands up'
        return run.KINDS['action']
    monkeypatch.setattr(run, 'executor', executor)
    outcome = run.recover(ctx)
    assert outcome.pending is not None
    assert 'configuration' in outcome.pending.note.lower()
    assert 'web' not in outcome.pending.note
    assert len(ctx.journal.entries) == 1


def test_waiting_record_masks_source_and_deduplicates(context, tmp_path, monkeypatch):
    secret = tmp_path / 'password'
    secret.write_text('engine')
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    ctx.fresh_head = lambda: ctx.facts.head
    ctx.per = lambda head: {}
    def executor(ctx, step):
        ctx.do = 'stands up'
        return run.KINDS['action']
    monkeypatch.setattr(run, 'executor', executor)
    stands.take(stands.folder(ctx.loaded), {'app': 1}, ('owner/app', 'owner/app#13', 0), {}, 1)
    run.run_step(ctx, 'bring up')
    run.run_step(ctx, 'bring up')
    waiting = [e for e in ctx.journal.entries if e.get('waiting') == 'bring up']
    assert len(waiting) == 1
    assert waiting[0]['source'] == '***'
    assert 'engine' not in str(waiting)


@pytest.mark.parametrize('secret_value', ['branch-token', 'token'])
def test_token_secret_collision_refuses_start_and_recovery(context, tmp_path, monkeypatch, secret_value):
    secret = tmp_path / 'password'
    secret.write_text(secret_value)
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    ctx.token = 'branch-token'
    ctx.fresh_head = lambda: ctx.facts.head
    ctx.per = lambda head: {}
    def executor(ctx, step):
        ctx.do = 'stands up'
        return run.KINDS['action']
    monkeypatch.setattr(run, 'executor', executor)
    outcome = run.run_step(ctx, 'bring up')
    assert isinstance(outcome.decision, run.Wait)
    assert not ctx.journal.entries
    assert not (stands.folder(ctx.loaded) / 'stands.lock').exists()
    ctx.entries = [{'started': 'bring up', 'token': 'branch-token', 'surfaces': ['web'], 'check': {}, 'stands': []}]
    ctx.journal.entries = list(ctx.entries)
    recovered = run.recover(ctx)
    assert recovered.pending is not None
    assert recovered.running == (('configuration', 'branch-token'),)
    assert len(ctx.journal.entries) == 1


def test_result_refuses_token_collision_after_secret_changes(context, tmp_path, monkeypatch):
    secret = tmp_path / 'password'
    secret.write_text('unrelated')
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    ctx.token = 'branch-token'
    ctx.do = 'stands up'
    ctx.fresh_head = lambda: ctx.facts.head
    ctx.per = lambda head: {}
    ctx.journal.entries = [{'started': 'bring up', 'token': 'branch-token'}]
    secret.write_text('token')
    outcome = run.settle(ctx, 'bring up', run.Done('ok', {}))
    assert isinstance(outcome.decision, run.Wait)
    assert len(ctx.journal.entries) == 1
    assert run.unfinished(ctx.journal.entries)


def test_masked_output_keys_keep_all_outputs(context, tmp_path):
    first = tmp_path / 'first'
    second = tmp_path / 'second'
    first.write_text('foo')
    second.write_text('bar')
    config = CONFIG.replace('url = "ready"', 'foo = "one"\nbar = "two"')
    config += f'\n[repositories."owner/app".live_check.surfaces.web.env]\nFIRST = "{{file:{first}}}"\nSECOND = "{{file:{second}}}"\n'
    ctx = context(config)
    result = action(ctx)
    outputs = result.data['stands'][0]['outputs']
    assert sorted(outputs.values()) == ['one', 'two']
    assert 'foo' not in str(outputs) and 'bar' not in str(outputs)


def test_non_walk_role_records_its_own_check(tmp_path, monkeypatch):
    from tests.engine.test_scheme_run import PROBE, REF, journal, probe
    from tests.engine.test_qa_prompt import feature

    nodes = '''
[workflows."probe".nodes."bring up"]
kind = "action"
do = "stands up"
args = { role = "qa" }
passes = ["ok"]
next = "reviewer"
'''
    text = PROBE.replace('next = "reviewer"', 'next = "bring up"', 1)
    text = text.replace('role = "reviewer"', 'role = "qa"', 1).replace("result == 'no_go'", "result == 'fail'") + nodes
    text += '\n[stands.app]\nup = ""\ndown = ""\n[roles.qa]\ncheck = "cards"\n'
    repository = 'live_check = { roles = ["qa"], surfaces = { web = { stand = "app" } } }\n'
    world, agent, engine = probe(tmp_path, text, {'worker': [('done', {})], 'qa': [('pass', {})]}, repository)
    monkeypatch.setattr(tools, 'pick', lambda *args: 'ok')
    for _ in range(20):
        outcome = run.step(engine, REF)
        if outcome.decision.name == 'worker' and outcome.result == 'started':
            feature(tmp_path / 'sp-7', 'product/a.feature', 'task-7', 'original')
        if outcome.decision.name == 'reviewer' and outcome.result == 'started':
            break
    else:
        pytest.fail('role did not start')
    started = next(e for e in journal(engine) if e.get('started') == 'reviewer' and 'check' in e)
    assert started['check'] == {}


def test_masked_stand_records_preserve_answered_role_history(context, tmp_path, monkeypatch):
    secret = tmp_path / 'password'
    secret.write_text('engine')
    ctx = context(CONFIG + f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n')
    ctx.fresh_head = lambda: ctx.facts.head
    ctx.per = lambda head: {}
    def executor(ctx, step):
        ctx.do = 'stands up'
        return run.KINDS['action']
    monkeypatch.setattr(run, 'executor', executor)
    outcome = run.run_step(ctx, 'bring up')
    assert outcome.result == 'ok'
    recorded = ctx.journal.entries
    assert all(entry['source'] == '***' for entry in recorded)
    assert 'engine' not in str(recorded)
    entries = [
        {'step': 'reviewer', 'role': 'qa', 'source': 'role', 'result': 'ask', 'data': {'question': 'Which option?'}},
        *recorded,
        {'asked': 'reviewer', 'source': 'engine'},
        {'step': 'reviewer', 'source': 'owner', 'result': 'yes', 'data': {'text': 'Proceed'}},
    ]
    history = run.history(entries, 'qa')
    assert 'Which option?' in history
    assert 'Proceed' in history


def test_role_uses_its_own_stand_result_across_round(context, monkeypatch, tmp_path):
    secret = tmp_path / 'password'
    secret.write_text('surface-secret')
    config = CONFIG.replace('roles = ["qa"]', 'roles = ["qa", "reviewer"]').replace('stand = "app"', 'stand = "app"\ntools = ["browser"]')
    config += f'\n[repositories."owner/app".live_check.surfaces.web.env]\nPASSWORD = "{{file:{secret}}}"\n'
    ctx = context(config)
    qa = action(ctx).data
    other = {'surfaces': [], 'stands': [], 'unavailable': [], 'check': {'scenarios': []}}
    ctx.round = [{'step': 'first', 'result': 'ok', 'data': qa},
                 {'step': 'second', 'result': 'ok', 'data': other}]
    monkeypatch.setattr(run, 'action_of', lambda flow, node: ('stands up', {'role': {'first': 'qa', 'second': 'reviewer'}[node]}))
    assert run.check_selection(ctx, 'qa', tmp_path).scenarios[0].name == 'example'
    assert 'Surface web' in run.live_check_text(ctx, 'qa', tmp_path)
    assert 'Surface web' not in run.live_check_text(ctx, 'reviewer', tmp_path)
    ctx.flow.role_of_node = lambda step: step
    ctx.engine.choose = lambda *args, **kwargs: providers.Pick('codex:terra')
    monkeypatch.setattr(run, 'skills_missing', lambda *args: None)
    run.role_ready(ctx, 'qa')
    assert ctx.tools == ['browser']
    run.role_ready(ctx, 'reviewer')
    assert ctx.tools == []
    assert run.live_check_env(ctx, 'qa') == {'PASSWORD': 'surface-secret'}
    assert run.live_check_env(ctx, 'reviewer') == {}
    assert run.stands_of_round(ctx, 'qa') == qa
    assert run.stands_of_round(ctx, 'reviewer') == other
    assert run.stands_of_round(ctx, 'worker') is None


def test_recovery_ignores_other_stands_in_same_round(context, monkeypatch):
    ctx = context(CONFIG + '\n[stands.api]\nup = ""\ndown = ""\n')
    where = stands.folder(ctx.loaded)
    owner = ('owner/app', 'owner/app#12', 0)
    stands.take(where, {'api': 1}, owner, {}, 1)
    stands.update(where, 'api', 1, state='held')
    update = stands.update
    monkeypatch.setattr(stands, 'update', lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('crash')))
    with pytest.raises(RuntimeError):
        action(ctx)
    monkeypatch.setattr(stands, 'update', update)
    result = run.ACTIONS['stands up'].recover(ctx, 'bring up', ctx.journal.entries)
    assert result.result == 'ok'
    assert [item['stand'] for item in result.data['stands']] == ['app']
    assert {claim.stand: claim.state for claim in stands.read(where)} == {'api': 'held', 'app': 'held'}


def test_without_keeps_only_stands_for_served_role(context, monkeypatch):
    ctx = context(CONFIG + '\n[stands.api]\nup = ""\ndown = ""\n')
    where = stands.folder(ctx.loaded)
    owner = ('owner/app', 'owner/app#12', 0)
    stands.take(where, {'app': 1, 'api': 1}, owner, {}, 1)
    for name in ('app', 'api'):
        stands.update(where, name, 1, state='held')
    qa = {'surfaces': ['web'], 'check': {'scenarios': []}, 'stands': [{'stand': 'app', 'slot': 1, 'outputs': {}}], 'failed': []}
    other = {'surfaces': [], 'check': {'scenarios': []}, 'stands': [{'stand': 'api', 'slot': 1, 'outputs': {}}], 'failed': []}
    ctx.round = [{'step': 'first', 'result': 'failed', 'data': qa}, {'step': 'second', 'result': 'failed', 'data': other}]
    monkeypatch.setattr(run, 'action_of', lambda flow, node: ('stands up', {'role': {'first': 'qa', 'second': 'reviewer'}[node]}))
    ctx.args['without'] = True
    result = action(ctx)
    assert [item['stand'] for item in result.data['stands']] == ['app']
    assert result.data['surfaces'] == ['web']


@pytest.mark.parametrize('change', ['released', 'replaced', 'stopping'])
def test_recovery_rejects_missing_or_changed_recorded_claim(context, change):
    ctx = context()
    action(ctx)
    where = stands.folder(ctx.loaded)
    if change in ('released', 'replaced'):
        stands.release(where, 'app', 1)
        if change == 'replaced':
            stands.take(where, {'app': 1}, ('owner/app', 'owner/app#13', 0), {}, 1)
    else:
        stands.update(where, 'app', 1, state='stopping')
    result = run.ACTIONS['stands up'].recover(ctx, 'bring up', ctx.journal.entries)
    assert result.result == 'failed'
    if change == 'replaced':
        assert stands.read(where)[0].ref == 'owner/app#13'
    if change == 'stopping':
        assert stands.read(where)[0].state == 'stopping'


@pytest.mark.parametrize('intervening', ['no tool', 'no scenario'])
def test_without_uses_latest_failed_result_after_retry(context, monkeypatch, intervening):
    ctx = context()
    where = stands.folder(ctx.loaded)
    owner = ('owner/app', 'owner/app#12', 0)
    stands.take(where, {'app': 1}, owner, {}, 1)
    stands.update(where, 'app', 1, state='held')
    failed = {'surfaces': ['web'], 'check': {'scenarios': [{'name': 'recorded'}]},
              'stands': [{'stand': 'app', 'slot': 1, 'outputs': {'url': 'saved'}}],
              'failed': [{'stand': 'api', 'slot': 1, 'exit': 1, 'tail': ''}]}
    ctx.round = [{'step': 'bring up', 'result': 'failed', 'data': failed},
                 {'step': 'bring up', 'result': intervening, 'data': {}}]
    monkeypatch.setattr(run, 'action_of', lambda flow, node: ('stands up', {'role': 'qa'}))
    ctx.args['without'] = True
    result = action(ctx)
    assert result.result == 'ok'
    assert result.data == {'surfaces': ['web'], 'check': {'scenarios': [{'name': 'recorded'}]},
                           'stands': [{'stand': 'app', 'slot': 1, 'outputs': {'url': 'saved'}}],
                           'unavailable': ['api']}
