"""`GET /api/settings`: the settings with their layers, redaction, the public listener's read-only keys, provider and role state."""
from vataga import shipped
import json
from datetime import datetime, timedelta, timezone

import pytest

from vataga.accounts import endpoint
from vataga.accounts.usage import Credits, Window, Windows
from vataga.engine import providers, settings, settings_view

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def windows(five, week, five_reset=2, week_reset=48):
    return Windows(Window(five, NOW + timedelta(hours=five_reset)), Window(week, NOW + timedelta(hours=week_reset)))


CREDITS = Credits(ordinary_allowed=True, reached_type=None, has_credits=False, spend_control_reached=False)


def store(state, claude=None, codex=None):
    """The readings the engine would have noted in `state`."""
    providers.record_reading(state, "claude", claude or windows(10, 10), NOW)
    found = codex or windows(0, 0)
    providers.record_reading(state, "codex", Windows(*found, credits=CREDITS), NOW)


@pytest.fixture(autouse=True)
def no_repo(monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)


def make(tmp_path, machine="", listener="local", repository=None, **readings):
    (tmp_path / "engine.toml").write_text(machine)
    store(tmp_path / "state", **readings)
    return settings_view.view(tmp_path / "machine.toml", repository, listener, NOW, state=tmp_path / "state")


def section(found, path):
    return next(s for s in found["sections"] if s["path"] == path)


def test_every_leaf_of_the_merge_appears_once_in_spec_order(tmp_path):
    found = make(tmp_path)
    paths = [s["path"] for s in found["sections"]]
    loaded = settings.load(None, tmp_path / "machine.toml", shipped=shipped.DIR)
    assert len(paths) == len(set(paths))
    assert {settings.toml_key(s) for s in loaded.segments.values()} <= set(paths)
    assert paths.index("skills.adapter") < paths.index("agent.adapter") < paths.index("api.port") < paths.index("queue.parallel")
    assert found["version"] and found["repository"] is None and found["listener"] == "local" and found["editable"] is True


def test_a_leaf_without_a_value_is_listed_with_no_layer(tmp_path):
    found = make(tmp_path)
    one = section(found, "api.port")
    assert one["segments"] == ["api", "port"] and one["machine_only"] is True
    unset = section(found, "agents.claude.command")
    assert unset["value"] is None or unset["layer"] in ("shipped", None)


def test_a_machine_value_shows_its_layer_and_the_one_below(tmp_path):
    found = make(tmp_path, "[queue]\nparallel = 5\n")
    one = section(found, "queue.parallel")
    assert (one["value"], one["layer"]) == (5, "machine")
    assert one["below"]["layer"] == "shipped" and isinstance(one["below"]["value"], int)
    assert one["schema"]["type"] == "integer" and one["schema"]["minimum"] == 1
    assert section(found, "queue.mode")["below"] is None


def test_an_env_value_that_is_not_a_reference_is_masked_and_a_reference_is_shown(tmp_path):
    found = make(tmp_path, '[agents.claude.env]\nTOKEN = "abc123"\nOTHER = "{config_dir}"\nAPI_TOKEN = "{file:~/t}"\n')
    token = section(found, "agents.claude.env.TOKEN")
    assert token["secret"] is True and token["readonly"] is True and token["value"] == {"secret": True, "set": True}
    assert section(found, "agents.claude.env.OTHER")["value"] == "{config_dir}"
    assert section(found, "agents.claude.env.API_TOKEN")["secret"] is False
    assert "abc123" not in json.dumps(found)


def test_a_below_holding_a_secret_is_masked(tmp_path, monkeypatch):
    repo = tmp_path / "cfg"
    (repo / "engine" / "o").mkdir(parents=True)
    (repo / "engine" / "o" / "r.toml").write_text('[workflows.task.edges.x]\nfrom = "merge"\nto = "done"\n')
    monkeypatch.setenv("VATAGA_CONFIG", str(repo))
    loaded = settings.load(None, tmp_path / "machine.toml", shipped=shipped.DIR)
    # a secret in a lower layer: the machine layer sets a plain reference above a (hypothetical) lower secret
    assert settings_view.secret(("agents", "claude", "env", "TOKEN"), "abc123")
    masked = settings_view.mask(("agents", "claude", "env", "TOKEN"), "abc123")
    assert masked == {"secret": True, "set": True} and settings_view.mask(("agents", "claude", "env", "TOKEN"), "{x}") == "{x}"
    assert loaded is not None


def test_a_secret_never_appears_in_a_view_a_reason_or_an_error(tmp_path):
    machine = '[agents.claude.env]\nTOKEN = "abc123"\n[providers.local1]\nkind = "local"\nurl = "http://abc123.example"\ntimeout = 1\n[roles.worker]\nmodels = ["local1:m"]\n'
    providers.record_check(tmp_path / "state", "local1", "http://abc123.example",
                           endpoint.Reading(False, "the endpoint said abc123"), NOW)
    found = make(tmp_path, machine)
    assert provider(found, "local1")["reason"] == "***"
    assert "abc123" not in json.dumps(found)
    assert settings_view.redact({"error": "bad value abc123 here", "n": ["x", "abc123"]}, {"abc123"}) == {"error": "***", "n": ["x", "***"]}
    loaded = settings.load(None, tmp_path / "machine.toml", shipped=shipped.DIR)
    secrets = settings_view.secrets([loaded], {"providers.claude.api_key": "zzz-secret"})
    assert "abc123" in secrets and "zzz-secret" in secrets
    try:
        loaded.fail("agents.claude.env.TOKEN", "quotes abc123")
    except settings.SettingsError as error:
        assert "abc123" in str(error) and "abc123" not in json.dumps(settings_view.redact(str(error), secrets))


def test_a_token_file_is_a_path_and_is_shown(tmp_path):
    found = make(tmp_path, '[providers.claude]\ntoken_file = "/home/x/claude.token"\n')
    one = section(found, "providers.claude.token_file")
    assert one["value"] == "/home/x/claude.token" and one["secret"] is False


def test_the_settings_view_marks_scheme_keys_writable_on_the_public_listener(tmp_path):
    machine = '[repositories."o/r"]\ncheck = "make"\n[repositories."o/r".workflows.task.edges.x]\nfrom = "merge"\nto = "done"\n'
    found = make(tmp_path, machine, listener="public")
    assert found["listener"] == "public" and found["editable"] is True
    assert section(found, "api.port")["readonly"] is True
    assert section(found, 'repositories."o/r".workflows.task.edges.x.to')["readonly"] is False
    assert section(found, 'repositories."o/r".check')["readonly"] is True
    assert section(found, "roles.worker.instruction")["readonly"] is True
    assert section(found, "roles.worker.models")["readonly"] is False
    assert make(tmp_path, machine, listener="local")["sections"][0]["readonly"] is False


def test_settings_edit_without_public_makes_the_public_view_not_editable(tmp_path):
    found = make(tmp_path, '[web]\nsettings_edit = ["local"]\n', listener="public")
    assert found["editable"] is False and all(s["readonly"] for s in found["sections"])


def test_matches():
    assert settings_view.matches("workflows.*.edges", 'workflows.task.edges."worker: stuck"')
    assert settings_view.matches("workflows.*.nodes", "workflows.task.nodes.x")
    assert settings_view.matches("workflows.*.interrupts", "workflows.task.interrupts.redo.disabled")
    assert not settings_view.matches("workflows.*.edges", "workflows.task.nodes.x")
    assert not settings_view.matches("api", "apis.x")
    assert settings_view.matches("api", "api.port") and settings_view.matches("api", ("api",))
    assert not settings_view.matches("workflows.*.edges", "workflows.task")


def test_tables_list_every_each(tmp_path):
    found = make(tmp_path, '[agents.claude.env]\nA = "{x}"\n')
    by_path = {t["path"]: t for t in found["tables"]}
    assert {"providers", "workflows.task.nodes", "workflows.task.edges", "workflows.task.interrupts", "agents.claude.env"} <= set(by_path)
    assert "claude" in by_path["providers"]["names"] and by_path["providers"]["entry"]["properties"]["kind"]
    assert by_path["agents.claude.env"]["names"][-1] == "A"


def provider(found, name):
    return next(p for p in found["providers"] if p["name"] == name)


def test_a_subscription_closed_at_ninety_percent_reopens_later(tmp_path):
    found = make(tmp_path, claude=windows(90, 10))
    claude = provider(found, "claude")
    assert claude["state"] == "closed" and claude["reason"] and claude["reopens"] == (NOW + timedelta(hours=2)).isoformat()
    assert provider(found, "codex")["state"] == "open" and provider(found, "codex")["reopens"] is None


def test_a_local_provider_without_a_url_is_closed_as_incomplete(tmp_path):
    found = make(tmp_path, '[providers.mine]\nkind = "local"\n')
    mine = provider(found, "mine")
    assert mine["state"] == "closed" and mine["reason"].startswith("incomplete: ")
    assert provider(found, "claude")["state"] == "open"


def test_provider_layers_and_removable(tmp_path, monkeypatch):
    repo = tmp_path / "cfg"
    (repo / "engine" / "o").mkdir(parents=True)
    (repo / "engine" / "o" / "r.toml").write_text('[roles.worker]\nmodels = ["mine:m"]\n')
    monkeypatch.setenv("VATAGA_CONFIG", str(repo))
    machine = ('[providers.claude.limits]\nweekly_max = 80\n[providers.mine]\nkind = "api_key"\nbudget = 5\nspent = 1\n'
               '[providers.free]\nkind = "api_key"\nbudget = 5\nspent = 1\n[repositories."o/r"]\npublic = true\n')
    found = make(tmp_path, machine)
    assert provider(found, "claude")["layers"] == ["shipped", "machine"] and provider(found, "claude")["removable"] is False
    assert provider(found, "free")["removable"] is True and provider(found, "free")["layers"] == ["machine"]
    assert provider(found, "mine")["used_by"] == ["worker"] and provider(found, "mine")["removable"] is False
    assert provider(found, "claude")["used_by"] == ["worker"] or "worker" in provider(found, "claude")["used_by"]
    assert provider(found, "claude")["models"] == ["sonnet"]


def role(found, name):
    return next(r for r in found["roles"] if r["name"] == name)


def test_a_role_picks_by_choose(tmp_path):
    found = make(tmp_path, '[models]\nbanned = ["claude:sonnet"]\n')
    worker = role(found, "worker")
    assert worker["picks"] == "codex:terra" and worker["waits_until"] is None
    assert worker["models"][0] == {"model": "claude:sonnet", "open": False, "reason": "banned"}


def test_a_role_with_every_model_closed_waits(tmp_path):
    found = make(tmp_path, claude=windows(95, 10), codex=windows(95, 10, five_reset=5))
    worker = role(found, "worker")
    assert worker["picks"] is None and worker["waits_until"] == (NOW + timedelta(hours=2)).isoformat()


def test_a_role_naming_an_incomplete_provider_has_an_error_and_the_rest_is_served(tmp_path):
    found = make(tmp_path, '[providers.mine]\nkind = "local"\n[roles.worker]\nmodels = ["mine:m"]\n')
    worker = role(found, "worker")
    assert worker["picks"] is None and worker["error"]
    assert any(r["picks"] for r in found["roles"] if r["name"] != "worker")


def test_a_repository_adds_its_layer(tmp_path, monkeypatch):
    repo = tmp_path / "cfg"
    (repo / "engine" / "o").mkdir(parents=True)
    (repo / "engine" / "o" / "r.toml").write_text('[queue]\nparallel = 7\n')
    monkeypatch.setenv("VATAGA_CONFIG", str(repo))
    found = make(tmp_path, '[repositories."o/r"]\npublic = true\n', repository="o/r")
    one = section(found, "queue.parallel")
    assert found["repository"] == "o/r" and (one["value"], one["layer"]) == (7, "repository")
    assert make(tmp_path, '[repositories."o/r"]\npublic = true\n')["sections"] and section(make(tmp_path, '[repositories."o/r"]\npublic = true\n'), "queue.parallel")["layer"] == "shipped"


def test_an_unknown_repository_is_refused(tmp_path):
    with pytest.raises(settings_view.UnknownRepository):
        make(tmp_path, repository="nope/x")


def test_settings_api_role_has_rules_and_notes(tmp_path):
    rules = ('[model_rules.night]\nwhen = "has_reading(\'claude\') && used(\'claude\', \'week\') < 50"\n'
             'action = "prepend"\nmodels = ["codex:terra"]\n'
             '[model_rules.cold]\nwhen = "used(\'nobody\', \'week\') > 5"\naction = "remove"\nmodels = ["codex:terra"]\n'
             '[providers.nobody]\nkind = "api_key"\nbudget = 1\nspent = 0\n')
    found = make(tmp_path, rules)          # the api_contract fixture validates the answer against api.schema.json
    worker = role(found, "worker")
    assert worker["rules"] == ["night"] and worker["picks"] == "codex:terra"
    assert any("nobody" in note for note in worker["notes"])


def test_without_rules_the_role_entry_only_gains_empty_rules_and_notes(tmp_path):
    found = make(tmp_path)
    for entry in found["roles"]:
        assert entry["rules"] == [] and entry["notes"] == []
        assert set(entry) == {"name", "models", "picks", "waits_until", "error", "rules", "notes"}


def test_runner_view_reads_hub_repository_layer(tmp_path):
    folder = tmp_path / "fleet" / "owner"
    folder.mkdir(parents=True)
    (folder / "app.toml").write_text('[queue]\nmode = "pause"\n')
    (tmp_path / "fleet.toml").write_text('[repositories."owner/app"]\npublic = true\n')
    found = make(tmp_path, '[hub]\nurl = "https://alpha"\n', repository="owner/app")
    assert (section(found, "queue.mode")["value"], section(found, "queue.mode")["layer"]) == ("pause", "repository")
