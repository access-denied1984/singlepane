"""Settings of stands, surfaces and tools (`stands`, `live_check.surfaces`, `roles.<r>.tools`, `tools`)."""
import json

import pytest

from vataga.engine import settings, tools
from tests.engine.test_settings import Home, home  # noqa: F401  (fixture)

STAND = '[stands.app]\nup = "scripts/stand.sh up"\ndown = "scripts/stand.sh down"\nslots = 2\n[stands.app.outputs]\nurl = "http://localhost"\n'
WEB_WHEN = "touched('web/**') || 'web' in scenario_tags"
API_WHEN = "touched('server/**') || 'api' in scenario_tags"


def surface(when=WEB_WHEN, stand="app", extra=""):
    return (f'[repositories."owner/app".live_check.surfaces.web]\nstand = "{stand}"\n' + (f'when = "{when}"\n' if when is not None else "")
            + 'tools = ["browser"]\ninstructions = "worktree:docs/qa.md"\n' + extra
            + '[repositories."owner/app".live_check.surfaces.web.env]\nLOGIN = "{file:/tmp/login}"\n')


def refused(home_, text):
    home_.machine_layer(text)
    with pytest.raises(settings.SettingsError) as error:
        home_.load()
    return error.value


def test_stand_and_surface_load(home):
    home.machine_layer(STAND + surface())
    loaded = home.load()
    assert loaded.value("stands.app.up") == "scripts/stand.sh up"
    assert loaded.value("stands.app.down") == "scripts/stand.sh down"
    assert loaded.value("stands.app.slots") == 2
    assert loaded.value("stands.app.outputs.url") == "http://localhost"
    base = 'repositories.owner/app.live_check.surfaces.web.'
    assert loaded.value(base + "stand") == "app" and loaded.value(base + "when") == WEB_WHEN
    assert loaded.value(base + "tools") == ["browser"] and loaded.value(base + "instructions") == "worktree:docs/qa.md"
    assert loaded.value(base + "env.LOGIN") == "{file:/tmp/login}"


def test_spec_examples_load(home):
    for when in (WEB_WHEN, API_WHEN):
        home.machine_layer(STAND + surface(when))
        home.load()


def test_stand_defaults_shipped(home):
    loaded = home.load()
    assert loaded.value("stand_defaults.slots") == 1 and loaded.value("stand_defaults.timeout") == 900
    assert loaded.value("tools.check_ttl") == 600 and loaded.value("tools.check_timeout") == 60


def test_surface_unknown_stand_refused(home):
    error = refused(home, STAND + surface(stand="other"))
    assert "surfaces.web.stand" in str(error) and "stands" in str(error)


def test_surface_empty_stand_allowed(home):
    home.machine_layer(surface(stand=""))
    home.load()


def test_surface_defaults_unknown_stand_refused(home):
    error = refused(home, '[repository_defaults.live_check.surfaces.web]\nstand = "other"\n')
    assert "surfaces.web.stand" in str(error)


def test_surface_when_unknown_fact_refused(home):
    error = refused(home, STAND + surface("nope == 1"))
    assert "surfaces.web.when" in str(error) and "nope" in str(error)


def test_surface_when_wrong_arity_refused(home):
    assert "touched" in str(refused(home, STAND + surface("touched('a', 'b')")))


def test_surface_when_journal_fact_refused(home):
    assert "passed" in str(refused(home, STAND + surface("passed('qa')")))


def test_surface_when_double_quotes_refused(home):
    error = refused(home, STAND + surface('touched(\\"web/**\\")'))
    assert "surfaces.web.when" in str(error)


def test_surface_env_literal_refused(home):
    error = refused(home, STAND + surface(extra="").replace("{file:/tmp/login}", "hunter2"))
    assert "surfaces.web.env.LOGIN" in str(error) and "hunter2" not in str(error)
    assert "{file:PATH}" in str(error)


def test_surface_worktree_instructions_with_dotdot_refused(home):
    for bad in ("worktree:../x.md", "worktree:/etc/x", "worktree:"):
        error = refused(home, STAND + surface().replace("worktree:docs/qa.md", bad))
        assert "surfaces.web.instructions" in str(error)


def test_unknown_tool_refused(home):
    assert "fax" in str(refused(home, '[roles.qa]\ntools = ["fax"]\n'))
    error = refused(home, STAND + surface().replace('["browser"]', '["fax"]'))
    assert "surfaces.web.tools" in str(error) and "fax" in str(error)


def test_role_tools_load(home):
    home.machine_layer('[roles.qa]\ntools = ["browser"]\n')
    assert home.load().value("roles.qa.tools") == ["browser"]


def test_stand_keys_machine_only(home):
    home.repository_layer("[stands.app]\nup = \"x\"\n")
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "stands.app.up" in str(error.value)


def test_stand_output_name_refused(home):
    assert "Bad" in str(refused(home, '[stands.app.outputs]\nBad = "x"\n'))


def test_stand_numbers_refused(home):
    refused(home, "[stands.app]\nslots = 0\n")
    refused(home, "[stands.app]\ntimeout = 0\n")


def test_tools_table():
    assert "browser" in tools.TOOLS


def test_keys_are_own_machine_keys():
    for key in ("stands.app.up", "stands.app.outputs.url", "stands.app.slots", "stand_defaults.timeout", "tools.check_ttl",
                "roles.qa.tools", "agents.codex.tools.browser.args", "repositories.\"o/a\".live_check.surfaces.web.env.X"):
        assert settings.is_own(key) and settings.leaf_of(settings.parse_key(key)).machine, key


def test_schema_file_written():
    assert json.loads(settings.SCHEMA_FILE.read_text()) == settings.schema()
    assert "stands" in settings.schema()["properties"]
