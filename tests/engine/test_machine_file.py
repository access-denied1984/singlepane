"""Edits of the machine's engine.toml: `machine_file.set_values` and `PUT /api/queue`.

The daemon is the Machine of test_daemon.py; the API handler is called as in test_answers.py.
"""
from vataga import shipped
import importlib.util
import json
import multiprocessing
import sys
from pathlib import Path

import pytest

from vataga.engine import api, events, machine_file, settings


def load(name, file):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules[name]


dfakes = load("engine_test_daemon_fakes", "test_daemon.py")

ENGINE = """# the owner's file
[queue]
parallel = 1                 # keep it low
mode = "always"
order = [
    "acme/demo#1",   # first
    "acme/demo#2",
]
schedule = []

# a comment between tables
"""


def machine_with(tmp_path, monkeypatch, queue=ENGINE):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    machine = dfakes.Machine(tmp_path, "")
    machine.engine_file.write_text(machine.engine_file.read_text() + "\n" + queue)
    return machine


def put(found, change):
    server = api.Server(found, found.loaded, log=events.Log(found.state, 100))
    status, body = api.ROUTES[("PUT", "/api/queue")](server, {}, {}, json.dumps(change).encode())
    return status, body, server


def test_put_queue_changes_only_that_key(tmp_path, monkeypatch):
    machine = machine_with(tmp_path, monkeypatch)
    found = machine.daemon()
    machine.tracker.add(1)
    before = machine.engine_file.read_text()
    status, body, server = put(found, {"mode": "pause"})
    after = machine.engine_file.read_text()
    assert status == 200 and body["mode"] == "pause"
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines()) if a != b]
    assert changed == [('mode = "always"', 'mode = "pause"')] and len(before.splitlines()) == len(after.splitlines())
    assert machine.machine.read_text() == ""
    status, body, server = put(found, {"parallel": 3, "order": ["acme/demo#2", "acme/demo#1"]})
    assert status == 200
    shown = api.ROUTES[("GET", "/api/queue")](server, {}, {}, b"")[1]
    assert (shown["mode"], shown["parallel"]) == ("pause", 3)
    assert settings.load(None, machine.machine, shipped=shipped.DIR).value("queue.order") == ["acme/demo#2", "acme/demo#1"]
    assert "# keep it low" in machine.engine_file.read_text() and "# a comment between tables" in machine.engine_file.read_text()


def test_missing_key_and_missing_table_are_added(tmp_path):
    assert machine_file.edit("[queue]\nparallel = 2\n\n[daemon]\nfailures = 3\n", {"mode": "pause"}) == \
        '[queue]\nparallel = 2\nmode = "pause"\n\n[daemon]\nfailures = 3\n'
    assert machine_file.edit("[daemon]\nfailures = 3", {"mode": "pause"}) == '[daemon]\nfailures = 3\n\n[queue]\nmode = "pause"\n'
    assert machine_file.edit("", {"parallel": 2}) == "[queue]\nparallel = 2\n"
    assert machine_file.edit("[queue]\n", {"order": ["a#1"]}) == '[queue]\norder = ["a#1"]\n'
    other = "[repositories.x]\nmode = \"keep\"\n"
    assert machine_file.edit(other, {"mode": "pause"}).startswith(other)
    file = tmp_path / "engine.toml"
    machine_file.set_values(file, {"mode": "pause"}, 3)
    assert file.read_text() == '[queue]\nmode = "pause"\n'


def test_edit_during_window_retries(tmp_path, monkeypatch):
    file = tmp_path / "engine.toml"
    file.write_text('[queue]\nmode = "always"\n')
    real, calls = machine_file.read, []

    def read(path):
        calls.append(1)
        if len(calls) == 2:         # the compare right before the replace: an editor wrote in the window
            Path(path).write_text('[queue]\nmode = "always"\n[daemon]\nfailures = 4\n')
        return real(path)

    monkeypatch.setattr(machine_file, "read", read)
    machine_file.set_values(file, {"mode": "pause"}, 3)
    assert file.read_text() == '[queue]\nmode = "pause"\n[daemon]\nfailures = 4\n'
    assert len(calls) == 4 and not list(tmp_path.glob("*.tmp"))


def test_busy_after_retries(tmp_path, monkeypatch):
    machine = machine_with(tmp_path, monkeypatch)
    found = machine.daemon()
    real, count = machine_file.read, []

    def read(path):
        count.append(1)
        if len(count) % 2 == 0:
            Path(path).write_text(Path(path).read_text() + "# again\n")
        return real(path)

    monkeypatch.setattr(machine_file, "read", read)
    before = machine.engine_file.read_text()
    with pytest.raises(machine_file.Busy):
        machine_file.set_values(machine.engine_file, {"mode": "pause"}, 2)
    status, body, server = put(found, {"mode": "pause"})
    assert (status, body) == (409, {"error": "settings file busy"}) and server.events.last() == 0
    assert 'mode = "pause"' not in machine.engine_file.read_text() and machine.engine_file.read_text().startswith(before)
    assert not list(tmp_path.glob("*.tmp"))


def writer(file, key, value):
    for _ in range(25):
        machine_file.set_values(Path(file), {key: value}, 50)


def test_two_api_updates_both_kept(tmp_path):
    file = tmp_path / "engine.toml"
    file.write_text("# mine\n[queue]\nparallel = 1\n")
    context = multiprocessing.get_context("fork")
    first = context.Process(target=writer, args=(file, "mode", "pause"))
    second = context.Process(target=writer, args=(file, "parallel", 4))
    first.start(), second.start()
    first.join(30), second.join(30)
    assert first.exitcode == 0 and second.exitcode == 0
    assert file.read_text() == '# mine\n[queue]\nparallel = 4\nmode = "pause"\n'


def test_queue_event_after_commit(tmp_path, monkeypatch):
    machine = machine_with(tmp_path, monkeypatch)
    found = machine.daemon()
    server = api.Server(found, found.loaded, log=events.Log(found.state, 100))
    seen = []
    real = server.events.append
    server.events.append = lambda kind, data, key=None: (seen.append((kind, 'mode = "pause"' in machine.engine_file.read_text())), real(kind, data, key))[1]
    status, body = api.ROUTES[("PUT", "/api/queue")](server, {}, {}, b'{"mode": "pause"}')
    assert status == 200 and seen == [("queue", True)]
    last = json.loads(server.events.path.read_text().splitlines()[-1])
    assert last["kind"] == "queue" and last["queue"]["mode"] == "pause"
    machine.engine_file.write_text(machine.engine_file.read_text())
    monkeypatch.setattr(machine_file, "set_values", lambda *a: (_ for _ in ()).throw(machine_file.Busy()))
    api.ROUTES[("PUT", "/api/queue")](server, {}, {}, b'{"mode": "always"}')
    assert len(server.events.path.read_text().splitlines()) == 1        # a refused edit leaves no event


@pytest.mark.parametrize("change", [{}, {"mode": "bogus"}, {"parallel": 0}, {"parallel": True}, {"order": "a#1"}, {"order": ["nonsense"]}, {"x": 1}])
def test_bad_body_is_400(tmp_path, monkeypatch, change):
    found = machine_with(tmp_path, monkeypatch).daemon()
    status, _, _ = put(found, change)
    assert status == 400


# C1: apply / transaction

import hashlib
import tomllib

from vataga.engine.machine_file import Change, Stale, Unsupported, apply, transaction

FIXTURE = '''# owner's file
[providers.claude.limits]
five_hour = 80   # keep low
weekly = 90

[providers.local1]
# the local one
kind = "local"
url = "http://x"

[roles."pr reviewer"]
effort = "high"

[workflows.task.interrupts.redo]
when = "result == 'redo'"
reset_on = { node = "merge", result = "behind" }

[workflows.task.nodes.build]
do = "build"
run = [
    "a",   # first
    "b",
]

[repositories."o/r"]
statuses.queue = "Queue"
public = false

[[x]]
a = 1
'''


def changed(old, new):
    return [(a, b) for a, b in zip(old.splitlines(), new.splitlines()) if a != b]


def test_apply_replaces_a_value_keeping_its_comment():
    new = apply(FIXTURE, [Change(("providers", "claude", "limits", "five_hour"), 70)])
    assert changed(FIXTURE, new) == [("five_hour = 80   # keep low", "five_hour = 70   # keep low")]
    assert len(new) - len(FIXTURE) == 0


def test_apply_adds_a_key_after_the_last_key_of_its_table():
    new = apply(FIXTURE, [Change(("providers", "claude", "limits", "daily"), 5)])
    assert "weekly = 90\ndaily = 5\n\n[providers.local1]" in new


def test_apply_adds_a_table_header_for_a_key_without_one():
    new = apply(FIXTURE, [Change(("roles", "pr reviewer", "rounds"), 3), Change(("roles", "new one", "effort"), "low")])
    assert 'effort = "high"\nrounds = 3\n' in new and new.endswith('[roles."new one"]\neffort = "low"\n')
    assert tomllib.loads(new)["roles"]["new one"] == {"effort": "low"}


def test_apply_rewrites_an_inline_table_only():
    new = apply(FIXTURE, [Change(("workflows", "task", "interrupts", "redo", "reset_on", "result"), "rebase")])
    assert changed(FIXTURE, new) == [(
        'reset_on = { node = "merge", result = "behind" }', 'reset_on = { node = "merge", result = "rebase" }')]
    assert tomllib.loads(new)["workflows"]["task"]["interrupts"]["redo"]["reset_on"] == {"node": "merge", "result": "rebase"}


def test_apply_edits_a_dotted_key_in_place():
    new = apply(FIXTURE, [Change(("repositories", "o/r", "statuses", "queue"), "Next")])
    assert changed(FIXTURE, new) == [('statuses.queue = "Queue"', 'statuses.queue = "Next"')]
    added = apply(FIXTURE, [Change(("repositories", "o/r", "statuses", "review"), "R")])
    assert 'statuses.queue = "Queue"\nstatuses.review = "R"\npublic' in added


def test_apply_removes_a_multiline_array_key():
    new = apply(FIXTURE, [Change(("workflows", "task", "nodes", "build", "run"), remove=True)])
    assert "run" not in new and '"b"' not in new and '[workflows.task.nodes.build]\ndo = "build"\n' in new
    assert tomllib.loads(new)["workflows"]["task"]["nodes"]["build"] == {"do": "build"}


def test_apply_removes_a_table_keeping_header_and_comment():
    new = apply(FIXTURE, [Change(("providers", "local1"), remove=True)])
    assert "[providers.local1]\n# the local one\n" in new and "kind" not in new and "url" not in new


def test_a_section_the_editor_added_leaves_no_trace():
    added = apply(FIXTURE, [Change(("providers", "new", "kind"), "local"), Change(("providers", "new", "url"), "u")])
    assert "[providers.new]" in added
    assert apply(added, [Change(("providers", "new"), remove=True)]) == FIXTURE


@pytest.mark.parametrize("text", ['say "hi"', "back\\slash", "line\nbreak", "tab\there", "café", "\x01 ctl"])
def test_strings_round_trip(text):
    new = apply(FIXTURE, [Change(("providers", "claude", "limits", "label"), text)])
    assert tomllib.loads(new)["providers"]["claude"]["limits"]["label"] == text
    assert tomllib.loads(apply("", [Change(("a", "b"), text)]))["a"]["b"] == text


def test_array_of_tables_is_left_alone_or_refused():
    new = apply(FIXTURE, [Change(("providers", "claude", "limits", "weekly"), 1)])
    assert new.endswith("[[x]]\na = 1\n")
    with pytest.raises(Unsupported) as refused:
        apply(FIXTURE, [Change(("x", "a"), 2)])
    assert refused.value.key == "x.a"


def test_a_broken_writer_fails_the_proof(monkeypatch):
    monkeypatch.setattr(machine_file, "toml_value", lambda value: "1")
    with pytest.raises(Unsupported):
        apply(FIXTURE, [Change(("providers", "claude", "limits", "weekly"), 5)])


def test_none_value_without_remove_is_refused():
    with pytest.raises(ValueError):
        apply(FIXTURE, [Change(("a", "b"))])


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_transaction_replaces_and_runs_after_once(tmp_path):
    file = tmp_path / "engine.toml"
    file.write_text("[a]\nb = 1\n")
    seen = []
    version = transaction(file, sha(file), lambda text: apply(text, [Change(("a", "b"), 2)]),
                          after=lambda new: seen.append((new, file.read_text())))
    assert file.read_text() == "[a]\nb = 2\n" and version == sha(file)
    assert seen == [("[a]\nb = 2\n", "[a]\nb = 2\n")]


def test_transaction_wrong_expected_is_stale_and_runs_nothing(tmp_path):
    file = tmp_path / "engine.toml"
    file.write_text("[a]\nb = 1\n")
    calls = []
    with pytest.raises(Stale) as stale:
        transaction(file, "0" * 64, lambda text: calls.append("build") or text, after=lambda new: calls.append("after"))
    assert stale.value.current == sha(file) and calls == [] and file.read_text() == "[a]\nb = 1\n"


def test_transaction_write_between_build_and_replace_is_stale(tmp_path):
    file = tmp_path / "engine.toml"
    file.write_text("[a]\nb = 1\n")
    calls = []

    def build(text):
        file.write_text("[a]\nb = 1\n# hand edit\n")
        return "[a]\nb = 2\n"

    with pytest.raises(Stale):
        transaction(file, sha(file), build, after=lambda new: calls.append(1))
    assert file.read_text() == "[a]\nb = 1\n# hand edit\n" and calls == [] and not list(tmp_path.glob("*.tmp"))


def test_transaction_build_error_writes_nothing(tmp_path):
    file = tmp_path / "engine.toml"
    file.write_text("[a]\nb = 1\n")
    calls = []

    def build(text):
        raise KeyError("no")

    with pytest.raises(KeyError):
        transaction(file, sha(file), build, after=lambda new: calls.append(1))
    assert file.read_text() == "[a]\nb = 1\n" and calls == [] and not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("text", ["[telegram]\nvia = \"x\"\n[queue]\nparallel = 3\n", "queue.parallel = 3\n[daemon]\nfailures = 3\n",
                                  "queue = { parallel = 3 }\n"])
def test_set_values_edits_dotted_and_inline_definitions_in_place(tmp_path, text):
    file = tmp_path / "engine.toml"
    file.write_text(text)
    machine_file.set_values(file, {"parallel": 5, "mode": "pause"}, 3)
    after = file.read_text()
    assert after.count("[queue]") == (1 if "[queue]" in text else 0)
    assert tomllib.loads(after)["queue"] == {"parallel": 5, "mode": "pause"}


@pytest.mark.parametrize("text", ["queue.parallel = 3\n", "queue = { parallel = 3 }\n"])
def test_put_queue_and_setup_edit_dotted_and_inline_definitions(tmp_path, monkeypatch, text):
    from vataga import cli
    machine = machine_with(tmp_path, monkeypatch, queue="")
    machine.engine_file.write_text(text)
    found = machine.daemon()
    status, body, _ = put(found, {"parallel": 4})
    assert status == 200 and tomllib.loads(machine.engine_file.read_text())["queue"]["parallel"] == 4
    machine.engine_file.write_text("telegram = { max_age = 3 }\n" if "{" in text else "telegram.max_age = 3\n")
    assert cli.run(["--config", str(machine.machine), "engine", "setup", "--host", "hermes"]) == 0
    assert tomllib.loads(machine.engine_file.read_text())["telegram"] == {"max_age": 3, "via": "hermes"}


def test_put_queue_inside_array_of_tables_is_409(tmp_path, monkeypatch, capsys):
    from vataga import cli
    machine = machine_with(tmp_path, monkeypatch, queue="")
    found = machine.daemon()
    machine.engine_file.write_text("[[queue]]\nparallel = 1\n")
    status, body, _ = put(found, {"parallel": 4})
    assert status == 409 and body == {"error": "edit queue.parallel in engine.toml by hand"}
    assert machine.engine_file.read_text() == "[[queue]]\nparallel = 1\n"
    machine.engine_file.write_text("[telegram]\nmax_age = 1\n")
    monkeypatch.setattr(machine_file, "set_values", lambda *a, **k: (_ for _ in ()).throw(Unsupported("telegram.via")))
    assert cli.run(["--config", str(machine.machine), "engine", "setup", "--host", "hermes"]) == 1
    assert "edit telegram.via in engine.toml by hand" in capsys.readouterr().err
