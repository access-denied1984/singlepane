"""The choice of surfaces (`surfaces.configured`, `choose`, `tags_of`)."""
from types import SimpleNamespace

from vataga.engine import surfaces
from vataga.engine.walk.scenarios import Scenario, Selection
from tests.engine.cases import facts
from tests.engine.test_settings import Home, home  # noqa: F401  (fixture)

STAND = '[stands.app]\nup = "u"\ndown = "d"\n'
TEXT = STAND + '''
[repositories."owner/app".live_check.surfaces.web]
stand = "app"
when = "touched('web/**') || 'web' in scenario_tags"
tools = ["browser"]
[repositories."owner/app".live_check.surfaces.web.env]
LOGIN = "{file:/tmp/login}"
[repositories."owner/app".live_check.surfaces.api]
stand = "app"
when = "touched('server/**') || 'api' in scenario_tags"
[repositories."owner/app".live_check.surfaces.docs]
stand = ""
'''


class Git:
    def __init__(self, paths=()):
        self.paths, self.calls = list(paths), []

    def changed_paths(self, base, head):
        self.calls.append((base, head))
        return self.paths


def selection(*tags):
    return Selection([Scenario("s", "f", [], tuple(tags))])


def context(home, text=TEXT, paths=(), **kw):
    home.machine_layer(text)
    loaded = home.load()
    engine = SimpleNamespace(repository="owner/app", loaded=loaded, git=Git(paths))
    flow = SimpleNamespace(name="task")
    return SimpleNamespace(loaded=loaded, engine=engine, flow=flow, facts=facts(**kw))


def names(chosen):
    return [s.name for s in chosen]


def test_tags_of_selection():
    sel = Selection([Scenario("a", "f", [], ("web", "x")), Scenario("b", "f", [], ("@api", "web"))])
    assert surfaces.tags_of(sel) == ("api", "web", "x")
    assert surfaces.tags_of(Selection()) == ()


def test_configured_reads_surface(home):
    found = {s.name: s for s in surfaces.configured(context(home).loaded, "owner/app")}
    assert found["web"].stand == "app" and found["web"].tools == ("browser",) and found["web"].env == {"LOGIN": "{file:/tmp/login}"}


def test_choose_by_touched(home):
    ctx = context(home, changed_paths=("web/a.ts",))
    assert names(surfaces.choose(ctx, selection())[0]) == ["docs", "web"]
    ctx = context(home, changed_paths=("server/x.go",))
    assert names(surfaces.choose(ctx, selection())[0]) == ["api", "docs"]


def test_choose_by_scenario_tags(home):
    ctx = context(home)
    chosen, reasons = surfaces.choose(ctx, selection("api"))
    assert names(chosen) == ["api", "docs"] and reasons == []


def test_surface_without_when_always(home):
    assert "docs" in names(surfaces.choose(context(home), selection())[0])


def test_choose_reads_changed_paths_when_flow_did_not(home):
    ctx = context(home, paths=["web/a.ts"], commit="c1", base="master")
    chosen, _ = surfaces.choose(ctx, selection())
    assert names(chosen) == ["docs", "web"]
    assert ctx.engine.git.calls == [(f"{ctx.loaded.repository_value('owner/app', 'remote')}/master", "c1")]


def test_no_read_when_no_when_names_touched(home):
    ctx = context(home, STAND + '[repositories."owner/app".live_check.surfaces.web]\nwhen = "\'web\' in scenario_tags"\n', commit="c1")
    surfaces.choose(ctx, selection("web"))
    assert ctx.engine.git.calls == []


def test_condition_error_fails_closed(home):
    ctx = context(home, STAND + '[repositories."owner/app".live_check.surfaces.web]\nwhen = "head"\n')
    chosen, reasons = surfaces.choose(ctx, selection())
    assert chosen == [] and len(reasons) == 1 and "web" in reasons[0]
