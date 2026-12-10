"""Settings of a scheme workflow: the `nodes`, `edges` and `interrupts` tables as keys of every layer, merged leaf by leaf, and
checked per repository (task 26)."""
from vataga import shipped
import json
from types import SimpleNamespace

import pytest

from vataga.engine import scheme_check, settings, settings_view
from vataga.engine.scheme import Scheme
from tests.engine.test_daemon import Machine, machine  # noqa: F401  (fixture)
from tests.engine.test_settings import Home, home  # noqa: F401  (fixture)

SCHEME = '''[workflows.flowx]
works_on = "task"
start = "worker"
[workflows.flowx.nodes.worker]
kind = "role"
role = "worker"
next = "reviewer"
[workflows.flowx.nodes.reviewer]
kind = "role"
role = "reviewer"
passes = ["go"]
[workflows.flowx.nodes.done]
kind = "end"
[workflows.flowx.edges."reviewer: go"]
from = "reviewer"
to = "done"
when = "result == 'go'"
[workflows.flowx.edges."reviewer: no_go"]
from = "reviewer"
to = "@owner"
when = "result == 'no_go'"
[workflows.flowx.edges."reviewer: rest"]
from = "reviewer"
to = "@owner"
'''
NO_GO = ("workflows", "flowx", "edges", "reviewer: no_go", "to")


def put(header, line, text=SCHEME):
    """`text` with `line` added to the table `[header]` it already has (a TOML table is written once per file)."""
    return text.replace(f"[{header}]\n", f"[{header}]\n{line}\n", 1)


def refused(home_, text, where="machine"):
    getattr(home_, f"{where}_layer")(text)
    with pytest.raises(settings.SettingsError) as error:
        home_.load()
    return error.value


def test_a_machine_layer_edge_leaf_changes_only_that_leaf(home):
    home.repository_layer(SCHEME)
    home.machine_layer('[workflows.flowx.edges."reviewer: no_go"]\nto = "done"\n')
    loaded = home.load()
    path = "workflows.flowx.edges.reviewer: no_go.to"
    assert loaded.values[path] == ("done", settings.MACHINE) and loaded.segments[path] == NO_GO
    mine = {p: layer for p, (_, layer) in loaded.values.items() if p.startswith("workflows.flowx.")}
    assert {layer for p, layer in mine.items() if p != path} == {settings.REPOSITORY}
    assert f'{path} = "done"  (machine)' in loaded.lines()
    assert [e.to for e in loaded.scheme("vataga", "flowx").edges if e.id == "reviewer: no_go"] == ["done"]


def test_disabled_removes_an_edge_of_a_lower_layer(home):
    home.repository_layer(SCHEME)
    home.machine_layer('[workflows.flowx.edges."reviewer: no_go"]\ndisabled = true\n')
    found = home.load().scheme("vataga", "flowx")
    assert "reviewer: no_go" not in {e.id for e in found.edges} and "reviewer: go" in {e.id for e in found.edges}


def test_a_repository_override_is_validated_per_repository(home):
    home.machine_layer(SCHEME + '[repositories."o/r".workflows.flowx.edges."reviewer: go"]\nto = "nowhere"\n'
                       '[repositories."o/other"]\npublic = false\n')
    with pytest.raises(settings.SettingsError) as error:
        settings.validate(home.machine, home.engine.read_text())
    assert error.value.repository == "o/r" and error.value.key == "to" and error.value.path == "workflows.flowx.edges.reviewer: go"
    assert "nowhere" in str(error.value) and "o/r" in str(error.value)


def test_an_unknown_node_key_stops_the_load_naming_layer_and_key(home):
    error = refused(home, put("workflows.flowx.nodes.worker", "bogus = 1"))
    assert str(home.engine) in str(error) and "bogus" in str(error) and error.path == "workflows.flowx.nodes.worker.bogus"


@pytest.mark.parametrize("where", ["machine", "repository"])
def test_an_edge_to_a_missing_node_is_an_error_in_every_layer(home, where):
    error = refused(home, SCHEME.replace('to = "done"\nwhen = "result == \'go\'"', 'to = "nowhere"\nwhen = "result == \'go\'"'), where)
    assert "nowhere" in str(error) and error.key == "to" and error.path == "workflows.flowx.edges.reviewer: go"


def test_both_formats_in_one_workflow_are_refused(home):
    error = refused(home, SCHEME.replace('start = "worker"', 'start = "worker"\nsteps = ["worker"]'))
    assert "steps" in str(error) and "nodes" in str(error)


def test_a_reload_with_a_broken_scheme_keeps_the_old_settings(machine):
    machine.set(SCHEME)
    logs = []
    found = machine.daemon()
    found.log = logs.append
    before = found.loaded
    machine.set(SCHEME + '[repositories.demo.workflows.flowx.edges."reviewer: go"]\nto = "nowhere"\n')
    found.reload()
    assert found.loaded is before
    text = "\n".join(logs)
    assert "not valid, the old ones stay" in text and "workflows.flowx.edges.reviewer: go" in text and "to" in text and "demo" in text


def test_the_schema_file_equals_schema():
    assert json.loads(settings.SCHEMA_FILE.read_text()) == settings.schema()


def test_settings_view_lists_the_scheme_leaves_with_their_layer(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    (tmp_path / "engine.toml").write_text(SCHEME)
    found = settings_view.view(tmp_path / "machine.toml", None, "local")
    by_path = {s["path"]: s for s in found["sections"]}
    leaf = by_path['workflows.flowx.edges."reviewer: no_go".to']
    assert leaf["layer"] == settings.MACHINE and leaf["value"] == "@owner" and leaf["schema"]["type"] == "string"
    assert by_path["workflows.flowx.nodes.worker.kind"]["schema"]["enum"]
    assert any(t["path"] == "workflows.flowx.nodes" for t in found["tables"])


def test_the_scheme_table_overlays_the_repository_leaf_by_leaf(home):
    home.machine_layer(SCHEME + '[repositories."o/r".workflows.flowx.edges."reviewer: no_go"]\nto = "done"\n'
                       '[repositories."o/r".workflows.flowx.nodes.reviewer.join]\nof = "x"\n')
    loaded = settings.load(None, home.machine, shipped=shipped.DIR)
    plain = loaded.scheme_table(None, "flowx")
    assert plain["start"] == "worker" and plain["edges"]["reviewer: no_go"] == {"from": "reviewer", "to": "@owner", "when": "result == 'no_go'"}
    own = loaded.scheme_table("o/r", "flowx")
    assert own["edges"]["reviewer: no_go"]["to"] == "done" and own["edges"]["reviewer: no_go"]["from"] == "reviewer"
    assert own["nodes"]["reviewer"]["join"] == {"of": "x"} and own["nodes"]["reviewer"]["role"] == "reviewer"


def test_a_workflow_without_nodes_has_no_scheme(home):
    loaded = home.load()
    assert loaded.scheme_table(None, "task") is not None and settings.is_scheme(loaded, None, "task") is True      # a scheme since task 36b
    assert loaded.scheme_table(None, "nodeless") is None and loaded.scheme(None, "nodeless") is None
    assert settings.is_scheme(loaded, None, "nodeless") is False
    home.machine_layer(SCHEME)
    loaded = home.load()
    assert settings.is_scheme(loaded, None, "flowx") is True and isinstance(loaded.scheme(None, "flowx"), Scheme)


def test_the_live_settings_answer_what_the_check_asks(home):
    home.machine_layer(SCHEME + '[repositories."o/r"]\nmerge_via = "push"\n')
    loaded = settings.load(None, home.machine, shipped=shipped.DIR)
    live = settings.SettingsLive(loaded, "o/r")
    assert live.passes("reviewer") == frozenset({"go"}) and live.rounds("reviewer") == 3
    assert "no_go" in live.verdicts("reviewer") and live.writes_code("worker") is True and live.writes_code("reviewer") is False
    assert live.setting("merge_via") == "push" and live.setting_known("merge_via") is True
    assert live.setting_known("no_such_key") is False


def test_a_warning_goes_to_the_settings(home):
    home.machine_layer(SCHEME + '[workflows.flowx.interrupts.loop]\nphase = "first"\nwhen = "true"\nto = "done"\nreturn = true\n')
    assert any(p.key == "when" and p.level == "warning" for p in home.load().warnings)


def test_the_first_error_is_raised_and_the_others_are_kept(home):
    bad = SCHEME.replace('to = "done"', 'to = "gone"').replace('to = "@owner"\nwhen', 'to = "void"\nwhen')
    error = refused(home, bad)
    assert error.key == "to" and error.path.startswith("workflows.flowx.edges.") and len(error.others) >= 1


@pytest.mark.parametrize("text, key", [
    ('options = ["a", "b", "c", "d"]', "options"),
    ('options = ["one two three four"]', "options"),
    ('timeout = 0', "timeout"),
    ('kind = "or"', "kind"),
    ('approves = "never"', "approves"),
    ('repeat = "always"', "repeat"),
    ('interruptible = "yes"', "interruptible"),
])
def test_a_node_leaf_that_does_not_fit_stops_the_load(home, text, key):
    base = SCHEME.replace('kind = "role"\nrole = "worker"', 'kind = "or"\nrole = "worker"') if key == "kind" else put("workflows.flowx.nodes.worker", text)
    error = refused(home, base)
    assert error.path == f"workflows.flowx.nodes.worker.{key}"


def test_a_scheme_workflow_needs_the_host_methods_its_nodes_name(home):
    scheme = SettingsLive_scheme(home)
    assert scheme_check.needs_host(scheme) == ()


def SettingsLive_scheme(home_):
    home_.machine_layer(SCHEME)
    return home_.load().scheme(None, "flowx")


def test_the_interrupt_table_keys_are_settings(home):
    text = SCHEME + '[workflows.flowx.interrupts."on stop"]\nphase = "first"\nwhen = "true"\nto = "done"\norder = 2\n' \
                    '[workflows.flowx.interrupts."on stop".reset_on]\nnode = "worker"\nresult = "done"\nclean = false\n'
    home.machine_layer(text)
    found = home.load().scheme(None, "flowx")
    assert [(i.id, i.phase, i.order, i.reset_on.node, i.reset_on.clean) for i in found.interrupts] == [("on stop", "first", 2, "worker", False)]
