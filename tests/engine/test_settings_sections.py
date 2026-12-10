"""`GET /api/settings` by section: the list of sections, one section on request, providers and roles from the stored readings."""
from vataga import shipped
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from vataga.accounts import endpoint
from vataga.accounts.usage import Window, Windows
from vataga.engine import api, providers, settings, settings_view


@pytest.fixture(autouse=True)
def no_probe(monkeypatch):
    """Every reader records its call: a settings read that probes is a failure."""
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    calls = []

    def probe(*args):
        calls.append(args)
        return Windows(Window(1, None), Window(1, None))
    monkeypatch.setattr(providers, "READERS", {"claude": probe, "codex": probe, "local": probe})
    return calls


def machine_text():
    """A machine file of the size and shape of a real one: about 3.4 KB, seven providers, four roles, four agents' settings and a
    repository."""
    parts = ['[queue]\nparallel = 3\nmode = "schedule"\nschedule = ["22:00-07:00"]\n',
             '[telegram]\nowners = [11, 22]\nnotify = ["all"]\n', '[agents.claude.env]\nTOKEN = "abc123"\n',
             '[repositories."owner/project0"]\nengine = "new"\ncheck = "python -m pytest -q"\n'
             'setup = "python -m venv .venv && .venv/bin/pip install -e ."\n']
    for n in range(2):
        parts.append(f'[providers.local{n}]\nkind = "local"\nurl = "http://127.0.0.1:{9000 + n}/v1"\ntimeout = 5\nmodels = ["m"]\n')
        parts.append(f'[providers.paid{n}]\nkind = "api_key"\nbudget = 100\nspent = 1\nmodels = ["m"]\n')
    for n in range(4):
        parts.append(f'# the helper number {n}: a role of the owner\'s own, with its fallbacks in the order they are tried\n'
                     f'[roles.helper{n}]\ninstruction = "roles/worker.md"\nmodels = ["paid0:m", "local0:m", "claude:sonnet"]\n')
    text = "\n".join(parts)
    return text + "\n" + "# a note the owner keeps next to the settings it explains, as a hand-edited file has them\n" * 25


def server_of(tmp_path, machine=None, readings=()):
    (tmp_path / "engine.toml").write_text(machine_text() if machine is None else machine)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "providers.jsonl").write_text("".join(json.dumps(r) + "\n" for r in readings))
    return SimpleNamespace(daemon=SimpleNamespace(machine_file=tmp_path / "machine.toml", state=state, reload=lambda **k: None),
                           loaded=settings.load(None, tmp_path / "machine.toml", shipped=shipped.DIR), events=SimpleNamespace(append=lambda *a: None))


def get(server, query=None, path="/api/settings"):
    return api.ROUTES[("GET", path)](server, query or {}, {}, b"")


def reading(provider, five, week, at=None, resets=None, **more):
    at = at or datetime.now(timezone.utc) - timedelta(minutes=1)
    return {"at": at.isoformat(), "provider": provider, "five_hour": five, "week": week,
            "five_hour_resets": resets and resets.isoformat(), "week_resets": None, **more}


def test_sections_list_is_small(tmp_path, no_probe):
    status, found = get(server_of(tmp_path))
    assert status == 200 and set(found) == {"version", "sections"}
    assert all(set(one) == {"path", "title"} for one in found["sections"])
    paths = [one["path"] for one in found["sections"]]
    assert paths == list(settings.SPEC.keys) and {"queue", "look", "repository_defaults"} <= set(paths)
    assert {one["path"]: one["title"] for one in found["sections"]}["repository_defaults"] == "Repository defaults"
    assert len(json.dumps(found)) < 3000 and no_probe == []


def test_section_read_returns_only_that_section(tmp_path):
    server = server_of(tmp_path)
    status, found = get(server, {"section": "queue"})
    assert status == 200 and found["section"] == "queue" and found["version"] and found["editable"] is True
    assert found["listener"] == "local" and found["repository"] is None
    assert found["sections"] and {s["segments"][0] for s in found["sections"]} == {"queue"}
    assert all(t["path"].split(".")[0] == "queue" for t in found["tables"])
    assert "providers" not in found and "roles" not in found
    repos = get(server, {"section": "repositories"})[1]
    assert [t["names"] for t in repos["tables"] if t["path"] == "repositories"][0][0] == "owner/project0"
    full = settings_view.view(server.daemon.machine_file, None, "local", state=server.daemon.state)
    for name in settings.SPEC.keys:
        one = get(server, {"section": name})[1]
        assert one["sections"] == [s for s in full["sections"] if s["segments"][0] == name], name


def test_providers_and_roles_sections_carry_their_state(tmp_path):
    server = server_of(tmp_path)
    found = get(server, {"section": "providers"})[1]
    assert [p["name"] for p in found["providers"]] and "roles" not in found
    found = get(server, {"section": "roles"})[1]
    assert [r["name"] for r in found["roles"]] and [p["name"] for p in found["providers"]]


def test_a_section_read_holds_no_secret(tmp_path):
    found = get(server_of(tmp_path), {"section": "agents"})[1]
    assert found["sections"] and "abc123" not in json.dumps(found)


def test_unknown_section_and_repository_are_404(tmp_path):
    server = server_of(tmp_path)
    assert get(server, {"section": "nope"})[0] == 404
    assert get(server, {"section": "queue", "repository": "no/such"})[0] == 404
    found = get(server, {"section": "queue", "repository": "owner/project0"})
    assert found[0] == 200 and found[1]["repository"] == "owner/project0"


def test_view_without_section_unchanged_for_cli(tmp_path):
    server = server_of(tmp_path)
    keys = {"version", "repository", "listener", "editable", "sections", "tables", "providers", "roles"}
    direct = settings_view.view(server.daemon.machine_file, None, "local", state=server.daemon.state)
    assert set(direct) == keys and len({s["segments"][0] for s in direct["sections"]}) > 5
    status, found = get(server, {"repository": "owner/project0"})
    assert status == 200 and set(found) == keys and found["repository"] == "owner/project0"
    body = json.dumps({"version": found["version"], "set": {"queue.parallel": 4}}).encode()
    status, written = api.ROUTES[("PUT", "/api/settings")](server, {}, {}, body)
    assert status == 200 and set(written) == keys


def test_providers_use_stored_readings_no_probe(tmp_path, no_probe):
    server = server_of(tmp_path, readings=[reading("claude", 99, 10)])
    found = {p["name"]: p for p in get(server, {"section": "providers"})[1]["providers"]}
    assert found["claude"]["state"] == "closed" and "99%" in found["claude"]["reason"]
    assert (found["codex"]["state"], found["codex"]["reason"]) == ("closed", "not read yet")
    assert (found["local0"]["state"], found["local0"]["reason"]) == ("closed", "not read yet")
    assert found["paid0"]["state"] == "open"
    roles = {r["name"]: r for r in get(server, {"section": "roles"})[1]["roles"]}
    assert roles["helper0"]["picks"] == "paid0:m"
    version = get(server)[1]["version"]
    assert get(server, {"repository": "owner/project0"})[0] == 200
    assert get(server, path="/api/providers")[0] == 200
    body = json.dumps({"version": version, "set": {"queue.parallel": 4}}).encode()
    assert api.ROUTES[("PUT", "/api/settings")](server, {}, {}, body)[0] == 200
    assert no_probe == []


LOCAL_ROLE = '[roles.near]\nmodels = ["local0:m", "paid0:m"]\n'


def engine_choose(server, up, reason):
    """The engine's own choice for the role `near`: it probes the local provider and notes the check in its state."""
    found = {"local": lambda pool: endpoint.Reading(up, reason)}
    loaded = settings.load(None, server.daemon.machine_file, shipped=shipped.DIR)
    return providers.choose("near", loaded, providers.now(), found, state=server.daemon.state)


def near(server):
    found = get(server, {"section": "roles"})[1]
    local = next(p for p in found["providers"] if p["name"] == "local0")
    return next(r for r in found["roles"] if r["name"] == "near")["picks"], local["state"], local["reason"]


def test_a_local_check_of_the_engine_is_what_a_settings_read_shows(tmp_path, no_probe):
    server = server_of(tmp_path, machine_text() + LOCAL_ROLE)
    assert engine_choose(server, True, "ok") == providers.Pick("local0:m")
    assert near(server) == ("local0:m", "open", "ok")
    engine_choose(server, False, "endpoint not answering (refused)")
    assert near(server) == ("paid0:m", "closed", "endpoint not answering (refused)")
    assert no_probe == []


def test_local_checks_stay_out_of_the_subscription_readings(tmp_path):
    server = server_of(tmp_path, machine_text() + LOCAL_ROLE)
    engine_choose(server, True, "ok")
    assert providers.readings(server.daemon.state) == []
    found = {p["name"]: p for p in get(server, path="/api/providers")[1]}
    assert found["local0"]["state"] == "open" and found["local0"]["reading"] is None


def test_a_check_of_another_url_does_not_answer(tmp_path):
    server = server_of(tmp_path, machine_text() + LOCAL_ROLE)
    engine_choose(server, True, "ok")
    path = tmp_path / "engine.toml"
    path.write_text(path.read_text().replace(":9000/", ":9100/"))
    assert near(server) == ("paid0:m", "closed", "not read yet")


@pytest.mark.parametrize("text", ["{", "[]", '{"local0": 1}', '{"local0": {}}'])
def test_an_unreadable_file_of_local_checks_is_not_read_yet(tmp_path, text):
    server = server_of(tmp_path, machine_text() + LOCAL_ROLE)
    (server.daemon.state / "local_checks.json").write_text(text)
    assert near(server) == ("paid0:m", "closed", "not read yet")
    engine_choose(server, True, "ok")
    assert near(server) == ("local0:m", "open", "ok")


def test_a_stored_window_that_has_reset_counts_as_empty(tmp_path):
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    server = server_of(tmp_path, readings=[reading("claude", 99, 10, at=past - timedelta(hours=1), resets=past)])
    found = {p["name"]: p for p in get(server, {"section": "providers"})[1]["providers"]}
    assert found["claude"]["state"] == "open"


def test_a_stored_codex_reading_is_judged_with_its_credits(tmp_path):
    credits = {"ordinary_allowed": False, "reached_type": None, "has_credits": True, "spend_control_reached": False}
    server = server_of(tmp_path, readings=[reading("codex", 10, 10, credits=credits)])
    found = {p["name"]: p for p in get(server, {"section": "providers"})[1]["providers"]}
    assert found["codex"]["state"] == "closed" and "credits" in found["codex"]["reason"]


def test_settings_first_screen_under_budget(tmp_path):
    server = server_of(tmp_path)
    assert (tmp_path / "engine.toml").stat().st_size >= 3300
    budget = server.loaded.value("web.first_screen_ms")
    assert budget == 500
    started = time.perf_counter()
    assert get(server, {"section": "look"})[0] == 200 and get(server, path="/api/look")[0] == 200
    assert (time.perf_counter() - started) * 1000 < budget
