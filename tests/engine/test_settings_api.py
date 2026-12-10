"""`PUT /api/settings` and the role instruction routes over real HTTP: the machine's engine.toml is the only file the UI writes."""
from vataga import shipped
import hashlib
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga.engine import agents, api, events, machine_file, settings, settings_view


class FakeDaemon:
    def __init__(self, machine):
        self.machine_file, self.state, self.reloads = machine, machine.parent / "state", []
        self.loaded = settings.load(None, machine, shipped=shipped.DIR)

    def reload(self, force=False):
        self.reloads.append(force)
        self.loaded = settings.load(None, self.machine_file, shipped=shipped.DIR)

    def engines(self):
        return {}


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(f'[api]\ntoken_file = "{tmp_path / "state" / "api.token"}"\n\n[queue]\nparallel = 2  # two\n')
    return tmp_path


@pytest.fixture
def server(folder):
    daemon = FakeDaemon(folder / "machine.toml")
    found = api.Server(daemon, daemon.loaded, ports=(0, 0))
    found.start()
    yield found
    found.stop()


def test_the_server_fixture_never_touches_the_real_state_folder(folder, monkeypatch):
    def refuse():
        raise AssertionError("events.state_root() was read: the server would use the real state folder")
    monkeypatch.setattr(events, "state_root", refuse)
    monkeypatch.setattr("vataga.engine.journal.state_root", refuse)
    daemon = FakeDaemon(folder / "machine.toml")
    found = api.Server(daemon, daemon.loaded, ports=(0, 0))
    found.start()
    found.stop()


def digest(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def engine_text(folder):
    return (folder / "engine.toml").read_text()


def engine_version(folder):
    return digest((folder / "engine.toml").read_bytes())


def ask(server, method, path, body=None, listener="local"):
    if listener == "local":
        port, auth = server.local_port, f"Bearer {server.token}"
    else:
        port, auth = server.public_port, f"Session {server.sessions.open(1, 600)[0]}"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers={"Authorization": auth})
    try:
        with urllib.request.urlopen(request) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def put(server, folder, set=None, reset=None, listener="local", version=None, **more):
    body = {"version": version or engine_version(folder), **more}
    if set is not None:
        body["set"] = set
    if reset is not None:
        body["reset"] = reset
    return ask(server, "PUT", "/api/settings", body, listener)


def section(answer, path):
    return next(s for s in answer["sections"] if s["path"] == path)


def test_local_put_changes_only_that_line_reloads_and_announces(server, folder):
    before = engine_text(folder)
    status, answer = put(server, folder, {"queue.parallel": 3})
    assert status == 200
    assert engine_text(folder) == before.replace("parallel = 2", "parallel = 3")
    assert server.daemon.reloads == [True]
    assert section(answer, "queue.parallel")["value"] == 3 and answer["version"] == engine_version(folder)


def test_settings_event_carries_the_new_version(server, folder):
    put(server, folder, {"queue.parallel": 3})
    events = [e for e in server.events.after(0) if e["kind"] == "settings"]
    assert events[-1]["version"] == engine_version(folder)


def test_hand_edit_between_get_and_put_is_409_and_kept(server, folder):
    version = engine_version(folder)
    (folder / "engine.toml").write_text(engine_text(folder) + "# by hand\n")
    status, answer = put(server, folder, {"queue.parallel": 3}, version=version)
    assert status == 409 and answer == {"error": "settings changed", "version": engine_version(folder)}
    assert engine_text(folder).endswith("# by hand\n") and "parallel = 2" in engine_text(folder)


def test_hand_edit_during_the_request_is_409(server, folder, monkeypatch):
    real = settings.validate

    def validate(machine, text):
        (folder / "engine.toml").write_text(engine_text(folder) + "# during\n")
        return real(machine, text)
    monkeypatch.setattr(settings, "validate", validate)
    status, answer = put(server, folder, {"queue.parallel": 3})
    assert status == 409 and answer["error"] == "settings changed"
    assert engine_text(folder).endswith("# during\n") and "parallel = 2" in engine_text(folder)


def test_unknown_provider_in_a_role_is_400_naming_the_path(server, folder):
    before = engine_text(folder)
    status, answer = put(server, folder, {"roles.worker.models": ["nope:x"]})
    assert status == 400 and answer["path"] == "roles.worker.models" and "nope" in answer["error"]
    assert engine_text(folder) == before


def test_an_edit_failing_only_for_one_repository_names_it(server, folder):
    repo = folder / "repo"
    (repo / "engine" / "o").mkdir(parents=True)
    (repo / "engine" / "o" / "r.toml").write_text('[workflows.task.nodes."mystop"]\nkind = "end"\n'
                                                  '[workflows.task.edges."merge: mine"]\nfrom = "merge"\nto = "mystop"\nwhen = "result == \'mine\'"\n')
    (folder / "machine.toml").write_text(f'config_repo = "{repo}"\n')
    (folder / "engine.toml").write_text(engine_text(folder) + '\n[repositories."o/r"]\nengine = "new"\n')
    before = engine_text(folder)
    status, answer = put(server, folder, {"workflows.task.nodes.mystop.disabled": True})
    assert status == 400 and answer["repository"] == "o/r" and answer["path"] == "to" and "mystop" in answer["error"]
    assert engine_text(folder) == before


def test_set_of_a_table_path_is_400(server, folder):
    status, answer = put(server, folder, {"queue": {"parallel": 3}})
    assert status == 400 and answer["path"] == "queue"


def test_malformed_key_and_unknown_path_are_400(server, folder):
    assert put(server, folder, {"a b": 1})[0] == 400
    status, answer = put(server, folder, {"queue.nope": 1})
    assert status == 400 and answer["path"] == "queue.nope"


def test_env_entries_are_only_references(server, folder):
    status, answer = put(server, folder, {"agents.claude.env.X": "abc"})
    assert status == 400 and "abc" not in json.dumps(answer)
    assert put(server, folder, {"agents.claude.env.X": "{config_dir}"})[0] == 200
    assert 'X = "{config_dir}"' in engine_text(folder)


def test_public_refuses_read_only_keys_and_allows_the_rest(server, folder):
    assert put(server, folder, {"api.port": 9000}, listener="public")[0] == 403
    assert put(server, folder, {"roles.worker.models": ["claude:sonnet"]}, listener="public")[0] == 200
    assert put(server, folder, {'workflows.task.edges."reviewer: no_go".to': "merge"}, listener="public")[0] == 200
    (folder / "engine.toml").write_text(engine_text(folder) + '\n[providers.p]\nkind = "local"\nurl = "http://x"\nmodels = []\n')
    status, answer = put(server, folder, reset=["providers.p"], listener="public")
    assert status == 403 and answer["path"].startswith("providers.p")
    assert "[providers.p]" in engine_text(folder)


def test_public_reset_of_a_table_holding_a_read_only_key_is_403(server, folder):
    (folder / "engine.toml").write_text(engine_text(folder) + '\n[providers.p]\nkind = "local"\nurl = "http://x"\nmodels = []\n')
    before = engine_text(folder)
    assert put(server, folder, reset=["providers.p"], listener="public")[0] == 403
    assert engine_text(folder) == before


def test_public_cannot_write_when_settings_edit_excludes_it(server, folder):
    (folder / "engine.toml").write_text(engine_text(folder) + '\n[web]\nsettings_edit = ["local"]\n')
    assert put(server, folder, {"queue.parallel": 3}, listener="public")[0] == 403
    assert put(server, folder, {"queue.parallel": 3})[0] == 200


def test_a_client_header_cannot_claim_the_local_listener(server, folder):
    headers = {"host": f"127.0.0.1:{server.public_port}", "authorization": f"Session {server.sessions.open(1, 600)[0]}",
               ":listener": "local"}
    body = json.dumps({"version": engine_version(folder), "set": {"api.port": 9}}).encode()
    assert api.route("public", "PUT", "/api/settings", {}, headers, body)[0] == 403


def test_reset_of_a_machine_key_shows_the_value_below(server, folder):
    status, answer = put(server, folder, reset=["queue.parallel"])
    assert status == 200 and "parallel" not in engine_text(folder)
    one = section(answer, "queue.parallel")
    assert one["layer"] == "shipped" and one["below"] is None


def test_adding_then_resetting_a_provider_restores_the_file_bytes(server, folder):
    original = (folder / "engine.toml").read_bytes()
    status, _ = put(server, folder, {"providers.local1.kind": "local", "providers.local1.url": "http://127.0.0.1:1/v1",
                                     "providers.local1.models": ["m"]})
    assert status == 200 and "[providers.local1]" in engine_text(folder)
    assert put(server, folder, reset=["providers.local1"])[0] == 200
    assert (folder / "engine.toml").read_bytes() == original


def test_a_secret_in_a_refused_put_is_not_echoed(server, folder):
    status, answer = put(server, folder, {"api.token_file": 5, "agents.claude.env.API_TOKEN": "hunter2-secret"})
    assert status == 400 and "hunter2-secret" not in json.dumps(answer)


def test_an_unexpected_exception_is_a_bare_500(server, folder, monkeypatch, caplog):
    def boom(machine, text):
        raise RuntimeError("leaks hunter2")
    monkeypatch.setattr(settings, "validate", boom)
    status, answer = put(server, folder, {"queue.parallel": 3})
    assert (status, answer) == (500, {"error": "internal error"})


def test_concurrent_puts_one_wins(server, folder):
    version = engine_version(folder)
    first = put(server, folder, {"queue.parallel": 3}, version=version)
    second = put(server, folder, {"queue.parallel": 4}, version=version)
    assert (first[0], second[0]) == (200, 409)


# ---- role instructions -------------------------------------------------------------------------------------------------

ROLE = '\n[roles."pr reviewer"]\ninstruction = "roles/pr-reviewer.md"\nmodels = ["claude:sonnet"]\nverdicts = ["draft", "skip"]\npasses = ["draft"]\n'


@pytest.fixture
def roled(server, folder):
    (folder / "engine.toml").write_text(engine_text(folder) + ROLE)
    return folder


def instruction_url(name="pr reviewer", query=""):
    return f"/api/roles/{urllib.parse.quote(name)}/instruction{query}"


def copies(folder):
    return sorted(p.name for p in (folder / "roles").glob("*.md")) if (folder / "roles").is_dir() else []


def save(server, folder, text, version=None, name="pr reviewer", listener="local"):
    if version is None:
        version = ask(server, "GET", instruction_url(name), listener=listener)[1]["version"]
    return ask(server, "PUT", instruction_url(name), {"version": version, "text": text}, listener)


def test_get_instruction_reads_the_shipped_text(server, roled):
    status, answer = ask(server, "GET", instruction_url())
    assert status == 200 and answer["role"] == "pr reviewer" and answer["instruction"] == "roles/pr-reviewer.md"
    assert answer["text"] == (shipped.DIR / "roles" / "pr-reviewer.md").read_text()
    assert answer["version"].startswith(engine_version(roled) + ".")


def test_put_instruction_writes_a_content_named_copy_and_sets_the_key(server, roled):
    status, answer = save(server, roled, "Be kind.\n")
    name = f"pr-reviewer-{digest('Be kind.' + chr(10))[:12]}.md"
    assert status == 200 and copies(roled) == [name]
    assert (roled / "roles" / name).read_text() == "Be kind.\n"
    assert f'instruction = "{roled / "roles" / name}"' in engine_text(roled)
    assert ask(server, "GET", instruction_url())[1]["text"] == "Be kind.\n"
    assert answer["version"] == ask(server, "GET", instruction_url())[1]["version"]
    assert save(server, roled, "Be kind.\n", answer["version"])[0] == 200
    assert copies(roled) == [name]


def test_stale_instruction_version_creates_nothing(server, roled):
    version = ask(server, "GET", instruction_url())[1]["version"]
    assert save(server, roled, "one\n", version)[0] == 200
    before = copies(roled)
    status, _ = save(server, roled, "two\n", version)
    assert status == 409 and copies(roled) == before


def test_a_put_refused_by_validation_deletes_its_new_file_only(server, roled, monkeypatch):
    status, answer = save(server, roled, "one\n")
    previous, text = copies(roled), engine_text(roled)
    real = settings.validate

    def refuse(machine, new):
        raise settings.SettingsError("refused", "roles.x", "roles.x")
    monkeypatch.setattr(settings, "validate", refuse)
    status, _ = save(server, roled, "two\n", answer["version"])
    assert status == 400 and copies(roled) == previous and engine_text(roled) == text


def test_delete_resets_the_key_and_removes_unreferenced_copies(server, roled):
    _, answer = save(server, roled, "one\n", name="worker")
    assert copies(roled) == [f"worker-{digest('one' + chr(10))[:12]}.md"]
    status, after = ask(server, "DELETE", instruction_url("worker", f"?version={answer['version']}"))
    assert status == 200 and copies(roled) == [] and str(roled / "roles") not in engine_text(roled)
    assert after["instruction"] == "roles/worker.md" and after["layer"] == "shipped"


def test_replacing_a_copy_removes_the_previous_one_but_not_user_files(server, roled):
    (roled / "roles").mkdir()
    (roled / "roles" / "notes.md").write_text("mine")
    (roled / "roles" / "pr-reviewer-0123456789ab.md").write_text("mine too")
    _, one = save(server, roled, "one\n")
    _, two = save(server, roled, "two\n", one["version"])
    assert len(copies(roled)) == 3 and "notes.md" in copies(roled) and "pr-reviewer-0123456789ab.md" in copies(roled)


def test_a_hand_edited_copy_is_never_overwritten_or_removed(server, roled):
    _, one = save(server, roled, "orig\n")
    first = roled / "roles" / copies(roled)[0]
    first.write_text("edited by hand\n")
    version = ask(server, "GET", instruction_url())[1]["version"]
    status, two = save(server, roled, "orig\n", version)
    assert status == 200 and first.read_text() == "edited by hand\n"
    assert sorted(copies(roled)) == sorted([first.name, first.name[:-3] + "-2.md"])
    assert (roled / "roles" / (first.name[:-3] + "-2.md")).read_text() == "orig\n"
    assert f'{first.name[:-3]}-2.md' in engine_text(roled)
    ask(server, "DELETE", instruction_url(query=f"?version={two['version']}"))
    assert first.read_text() == "edited by hand\n"


def test_hand_edits_of_the_copy_or_the_engine_file_make_the_write_409(server, roled):
    _, one = save(server, roled, "one\n")
    version = ask(server, "GET", instruction_url())[1]["version"]
    copy = roled / "roles" / copies(roled)[0]
    copy.write_text("hand\n")
    assert save(server, roled, "two\n", version)[0] == 409
    version = ask(server, "GET", instruction_url())[1]["version"]
    (roled / "engine.toml").write_text(engine_text(roled) + "# x\n")
    assert save(server, roled, "two\n", version)[0] == 409


def test_a_failed_replace_removes_nothing(server, roled, monkeypatch):
    _, one = save(server, roled, "one\n")
    before = copies(roled)
    def fail(*args):
        raise OSError("disk")
    monkeypatch.setattr(machine_file.os, "replace", fail)
    status, _ = save(server, roled, "two\n", one["version"])
    assert status == 500 and set(before) <= set(copies(roled))


def test_a_copy_named_by_a_settings_repository_file_survives(server, roled, monkeypatch, folder):
    repo = folder / "repo"
    (repo / "engine" / "o").mkdir(parents=True)
    _, one = save(server, roled, "one\n")
    copy = roled / "roles" / copies(roled)[0]
    (repo / "engine" / "o" / "r.toml").write_text(f'[roles.other]\ninstruction = "{copy}"\n')
    (folder / "machine.toml").write_text(f'config_repo = "{repo}"\n')
    (folder / "engine.toml").write_text(engine_text(folder) + '\n[repositories."o/r"]\nengine = "new"\n')
    version = ask(server, "GET", instruction_url())[1]["version"]
    assert save(server, roled, "two\n", version)[0] == 200
    assert copy.exists()


def test_instruction_outside_the_three_folders_has_no_text(server, roled, tmp_path_factory):
    outside = tmp_path_factory.mktemp("out") / "x.md"
    outside.write_text("secret")
    (roled / "engine.toml").write_text(engine_text(roled).replace('"roles/pr-reviewer.md"', f'"{outside}"'))
    assert ask(server, "GET", instruction_url())[1]["text"] is None


def test_public_cannot_edit_an_instruction(server, roled):
    version = ask(server, "GET", instruction_url(), listener="public")[1]["version"]
    assert save(server, roled, "x\n", version, listener="public")[0] == 403
    assert ask(server, "DELETE", instruction_url(query=f"?version={version}"), listener="public")[0] == 403


def test_the_role_name_is_percent_decoded(server, roled):
    assert ask(server, "GET", "/api/roles/pr%20reviewer/instruction")[1]["role"] == "pr reviewer"


# ---- references in agents.*.env ----------------------------------------------------------------------------------------

def env_loaded(folder, entries):
    (folder / "engine.toml").write_text("[agents.claude.env]\n" + entries)
    return settings.load(None, folder / "machine.toml", shipped=shipped.DIR)


def test_the_ui_shows_and_sets_reference_env_values(server, folder):
    status, answer = put(server, folder, {"agents.claude.env.API_TOKEN": "{file:~/t}", "agents.claude.env.PLAIN": "{env:HOME}"})
    assert status == 200
    assert section(answer, "agents.claude.env.API_TOKEN")["value"] == "{file:~/t}"
    assert section(answer, "agents.claude.env.PLAIN")["readonly"] is False


def test_masked_env_value_is_refused(server, folder):
    assert put(server, folder, {"agents.claude.env.API_TOKEN": "abc"})[0] == 400


def test_agent_env_expands_references(folder, monkeypatch, tmp_path):
    monkeypatch.setenv("SP_TEST_VAR", "from-env")
    secret = tmp_path / "s"
    secret.write_text("a{b}c\n")
    loaded = env_loaded(folder, f'E = "{{env:SP_TEST_VAR}}"\nF = "{{file:{secret}}}"\nG = "{{config_dir}}"\n')
    found = agents.agent_env(loaded, "claude:sonnet")
    assert found["E"] == "from-env" and found["F"] == "a{b}c"


def test_agent_env_missing_variable_names_the_key(folder, monkeypatch):
    monkeypatch.delenv("SP_NOPE", raising=False)
    loaded = env_loaded(folder, 'E = "{env:SP_NOPE}"\n')
    with pytest.raises(settings.SettingsError, match="E"):
        agents.agent_env(loaded, "claude:sonnet")


# ---- check_edit --------------------------------------------------------------------------------------------------------

def test_check_edit_raises_the_refusals(folder):
    loaded = settings.load(None, folder / "machine.toml", shipped=shipped.DIR)
    context = settings_view.Context("public", loaded)
    with pytest.raises(settings_view.Refused) as error:
        settings_view.check_edit(context, {"api.port": 1}, [])
    assert error.value.status == 403 and error.value.path == "api.port"
    assert settings_view.check_edit(settings_view.Context("local", loaded), {"queue.parallel": 3}, []) is None


def test_every_look_key_is_written_through_the_public_listener(server, folder):
    for key, value in (("theme", "linear"), ("appearance", "dark"), ("font", "Roboto"), ("language", ""), ("mode", "md")):
        status, answer = put(server, folder, {f"look.{key}": value}, listener="public")
        assert status == 200, (key, answer)
        assert section(answer, f"look.{key}")["readonly"] is False and section(answer, f"look.{key}")["value"] == value
    status, answer = put(server, folder, reset=["look.theme", "look.appearance"], listener="public")
    assert status == 200 and section(answer, "look.theme")["layer"] == "shipped"


def test_public_cannot_set_setup(server, folder):
    for key in ("repositories.demo.setup", "repository_defaults.setup"):
        assert put(server, folder, {key: "make deps"}, listener="public")[0] == 403
    assert "make deps" not in engine_text(folder)
    assert put(server, folder, {"repository_defaults.setup": "make deps"})[0] == 200
    assert 'setup = "make deps"' in engine_text(folder)


def test_a_put_of_a_scheme_edge_through_the_public_listener_is_applied(server, folder):
    status, _ = put(server, folder, {'workflows.task.edges."reviewer: no_go".to': "merge"}, listener="public")
    assert status == 200
    status, _ = put(server, folder, {'workflows.task.nodes."merge gate".until': "!earlier_members_pending"}, listener="public")
    assert status == 200
    status, _ = put(server, folder, {"workflows.task.interrupts.redo.disabled": True}, listener="public")
    assert status == 200
    text = engine_text(folder)
    assert '"reviewer: no_go"' in text and "merge gate" in text and "disabled = true" in text


def test_a_put_of_a_command_text_through_the_phone_is_applied(server, folder):
    (folder / "engine.toml").write_text(engine_text(folder) + (
        '\n[workflows.cmd]\nworks_on = "task"\nprefix = "c-"\nid_pattern = "[0-9]+"\nstart = "run it"\n'
        '[workflows.cmd.nodes."run it"]\nkind = "command"\nrun = ["true"]\nrepeat = "safe"\n'
        '[workflows.cmd.nodes.done]\nkind = "end"\nreason = "done"\n'
        '[workflows.cmd.edges."run it: next"]\nfrom = "run it"\nto = "done"\n'))
    status, _ = put(server, folder, {'workflows.cmd.nodes."run it".run': ["false"]}, listener="public")
    assert status == 200 and '["false"]' in engine_text(folder)


def test_an_invalid_scheme_put_is_refused_with_path_key_and_repository_and_the_file_is_unchanged(server, folder):
    repo = folder / "repo"
    (repo / "engine" / "o").mkdir(parents=True)
    (repo / "engine" / "o" / "r.toml").write_text('[workflows.task.nodes."mystop"]\nkind = "end"\n'
                                                  '[workflows.task.edges."merge: mine"]\nfrom = "merge"\nto = "mystop"\nwhen = "result == \'mine\'"\n')
    (folder / "machine.toml").write_text(f'config_repo = "{repo}"\n')
    (folder / "engine.toml").write_text(engine_text(folder) + '\n[repositories."o/r"]\nengine = "new"\n')
    before = engine_text(folder)
    status, answer = put(server, folder, {"workflows.task.nodes.mystop.disabled": True}, listener="public")
    assert status == 400 and answer["repository"] == "o/r" and answer["path"] == "to" and "mystop" in answer["error"]
    assert engine_text(folder) == before


def test_the_other_readonly_patterns_still_hold(server, folder):
    readonly = settings.load(None, folder / "machine.toml", shipped=shipped.DIR).value("web.public_readonly")
    assert not [p for p in readonly if p.startswith(("workflows", "repositories.*.workflows"))]
    (folder / "engine.toml").write_text(engine_text(folder) + '\n[repositories."o/r"]\npath = "/x"\n')
    assert put(server, folder, {'repositories."o/r".check': "make"}, listener="public")[0] == 403
    assert put(server, folder, {"roles.worker.instruction": "x"}, listener="public")[0] == 403
