"""Choice and ownership of stands for a live check."""
from types import SimpleNamespace

import pytest

from vataga.engine import run, stands, surfaces, tools, walk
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


def test_qa_walks_journalled_selection(context, monkeypatch):
    ctx = context()
    record = {'scenarios': [{'name': 'original', 'source': 'body', 'steps': [{'keyword': 'Then', 'text': 'ready'}]}]}
    monkeypatch.setattr(run, 'stands_of_round', lambda ctx: {'check': record})
    monkeypatch.setattr(walk, 'select', lambda *args: pytest.fail('selection read again'))
    found = run.check_selection(ctx, 'qa', '/tmp')
    assert walk.record(found, lambda text: text) == record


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
    monkeypatch.setattr(run, 'stands_of_round', lambda ctx: previous)
    monkeypatch.setattr(walk, 'select', lambda *args: pytest.fail('selection read again'))
    result = action(ctx)
    assert result.result == 'ok'
    assert result.data['unavailable'] == ['api']
    assert result.data['stands'][0]['stand'] == 'app'
