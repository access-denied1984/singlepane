"""Engine settings: the three layers, what each layer may hold, and `vataga engine settings show`."""
from vataga import shipped
import json
import os
import re
import tomllib
from pathlib import Path

import pytest

from vataga import cli
from vataga.engine import settings
from tests.engine import schemes

FIXTURES = Path(__file__).parent / "fixtures"


class Home:
    """A temporary machine: machine.toml naming a settings repository, and the three layer files."""

    def __init__(self, root):
        self.root = root
        self.machine = root / "machine.toml"
        self.engine = root / "engine.toml"
        self.repo = root / "cfg"
        (self.repo / "engine").mkdir(parents=True)
        self.machine.write_text(f'config_repo = "{self.repo}"\n')

    def repository_layer(self, text, name="vataga"):
        (self.repo / "engine" / f"{name}.toml").write_text(text)
        return self.repo / "engine" / f"{name}.toml"

    def machine_layer(self, text):
        self.engine.write_text(text)
        return self.engine

    def show(self, capsys, name="vataga"):
        code = cli.run(["--config", str(self.machine), "engine", "settings", "show", name])
        out = capsys.readouterr()
        return code, out.out, out.err

    def load(self, name="vataga"):
        return settings.load(name, machine_file=self.machine, shipped=shipped.DIR)


OWN = ("[repository_defaults]\nworkflows = [\"own\"]\n" + schemes.minimal("own", start="worker") + """
[workflows.own.nodes.worker]
kind = "role"
role = "worker"
passes = ["done"]
next = "done"
on_limit = "worker: round limit"
[workflows.own.nodes."worker: round limit"]
kind = "ask"
options = ["one more round", "stop"]
recommended = "one more round"
[workflows.own.edges."worker: split"]
from = "worker"
to = "worker"
when = "result == 'split'"
return = true
[workflows.own.edges."worker: round limit: one more round"]
from = "worker: round limit"
to = "worker"
when = "result == 'one more round'"
[workflows.own.edges."worker: round limit: stop"]
from = "worker: round limit"
to = "done"
when = "result == 'stop'"
[workflows.own.edges."worker: round limit: owner"]
from = "worker: round limit"
to = "@owner"
""")      # a scheme workflow of the owner's own: a role, its failure route, and the ask the round limit opens


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    monkeypatch.delenv("HARNESS_CONFIG", raising=False)
    return Home(tmp_path)


def line_of(out, key):
    return next(line for line in out.splitlines() if line.startswith(f"{key} "))


def test_repository_layer_overriding_reviewer_models_is_shown_as_repository(home, capsys):
    home.repository_layer('[roles.reviewer]\nmodels = ["codex:terra"]\n')
    code, out, _ = home.show(capsys)
    assert code == 0
    line = line_of(out, "roles.reviewer.models")
    assert '["codex:terra"]' in line and line.endswith("(repository)")


def test_shipped_values_are_shown_as_shipped(home, capsys):
    _, out, _ = home.show(capsys)
    assert line_of(out, "roles.worker.rounds").endswith("(shipped)")
    assert "= 3" in line_of(out, "roles.worker.rounds")
    assert "= 2" in line_of(out, "queue.parallel")
    assert line_of(out, "roles.reviewer.models").endswith("(shipped)")


def test_machine_layer_wins_over_repository_and_shipped(home, capsys):
    home.repository_layer("[queue]\nparallel = 3\n")
    home.machine_layer("[queue]\nparallel = 4\n")
    _, out, _ = home.show(capsys)
    line = line_of(out, "queue.parallel")
    assert "= 4" in line and line.endswith("(machine)")
    assert home.load().value("queue.parallel") == 4


def test_a_layer_replaces_a_list_and_keeps_the_other_keys(home):
    home.repository_layer('[roles.reviewer]\nmodels = ["codex:terra"]\n')
    loaded = home.load()
    assert loaded.value("roles.reviewer.models") == ["codex:terra"]
    assert loaded.layer("roles.reviewer.verdicts") == "shipped"


def test_edge_leaves_merge_one_by_one(home):
    home.repository_layer(OWN)
    home.machine_layer('[workflows.own.edges."worker: split"]\nto = "done"\n')
    loaded = home.load()
    assert loaded.value('workflows.own.edges.worker: split.to') == "done"
    assert loaded.layer('workflows.own.edges.worker: split.to') == "machine"
    assert loaded.layer("workflows.own.edges.worker: split.when") == "repository"


def test_shipped_workflow_task_follows_the_epic(home):
    loaded = home.load()
    assert loaded.is_scheme(None, "task")
    scheme = loaded.scheme(None, "task")
    assert scheme.start == "take task" and scheme.nodes["setup"].do == "setup" and "merge base" in [e.to for e in scheme.edges_from("setup")]
    assert loaded.value("workflows.task.starts_from") == "tracker queue"
    ask = scheme.nodes["reviewer: round limit"]
    assert ask.kind == "ask" and list(ask.options) == ["one more round", "accept", "stop"]
    assert {e.to for e in scheme.edges_from("reviewer: round limit")} >= {"worker", "checks gate", "stop"}


def test_no_repository_file_and_no_machine_file_is_shipped_only(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    loaded = settings.load("vataga", machine_file=tmp_path / "none.toml", shipped=shipped.DIR)
    assert loaded.layer("queue.parallel") == "shipped"


@pytest.mark.parametrize("text,key", [
    ('[repositories.vataga]\ndelivery = "push"\n', "repositories.vataga.delivery"),
    ("[repositories.vataga]\nmerge_without_owner = true\n", "repositories.vataga.merge_without_owner"),
    ('[repositories.vataga]\ntoken_file = "/x"\n', "repositories.vataga.token_file"),
    ('[repositories.vataga]\npath = "/x"\n', "repositories.vataga.path"),
    ('[providers.codex]\ntoken_file = "/x"\n', "providers.codex.token_file"),
    ('[agent]\ncommand = "rm"\n', "agent.command"),
])
def test_machine_only_keys_are_refused_from_the_repository(home, text, key):
    file = home.repository_layer(text)
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert key in str(error.value) and str(file) in str(error.value) and "machine" in str(error.value)


def test_machine_only_keys_are_allowed_in_the_machine_layer(home):
    home.machine_layer('[repositories.vataga]\npath = "/x"\ndelivery = "push"\nmerge_without_owner = true\n')
    assert home.load().layer("repositories.vataga.delivery") == "machine"


@pytest.mark.parametrize("text,key", [
    ("[roles.reviewer]\nmodle = 1\n", "roles.reviewer.modle"),
    ("[bogus]\nx = 1\n", "bogus"),
    ("[queue]\nparallel = 0\n", "queue.parallel"),
    ('[queue]\nmode = "sometimes"\n', "queue.mode"),
    ('[providers.codex]\nkind = "free"\n', "providers.codex.kind"),
    ("[roles.reviewer]\nwrites_code = 1\n", "roles.reviewer.writes_code"),
])
def test_an_unknown_key_or_a_bad_value_names_the_file_and_key(home, text, key):
    file = home.repository_layer(text)
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert key in str(error.value) and str(file) in str(error.value)


def test_the_machine_layer_is_checked_the_same_way(home):
    file = home.machine_layer("[roles.reviewer]\nmodle = 1\n")
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "roles.reviewer.modle" in str(error.value) and str(file) in str(error.value)


def test_on_naming_a_missing_step_is_refused(home):
    home.repository_layer(OWN)
    file = home.machine_layer('[workflows.own.edges."worker: split"]\nto = "nowhere"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    message = str(error.value)
    assert 'workflows.own.edges.worker: split' in message and "nowhere" in message and str(file) in message


def test_an_ask_option_naming_a_missing_step_is_refused(home):
    home.repository_layer(OWN)
    home.machine_layer('[workflows.own.edges."worker: round limit: stop"]\nto = "nowhere"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "nowhere" in str(error.value) and "round limit" in str(error.value)


def test_on_naming_a_step_that_is_not_in_the_workflow_is_refused(home):
    home.repository_layer(OWN)
    home.machine_layer('[workflows.own.edges."qa: fail"]\nfrom = "qa"\nto = "worker"\nwhen = "result == \'fail\'"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "qa" in str(error.value)


def test_a_model_of_an_unknown_provider_is_refused(home):
    file = home.repository_layer('[roles.reviewer]\nmodels = ["nowhere:big"]\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "roles.reviewer.models" in str(error.value) and "nowhere" in str(error.value) and str(file) in str(error.value)


def test_a_model_without_provider_is_refused(home):
    home.repository_layer('[roles.reviewer]\nmodels = ["sonnet"]\n')
    with pytest.raises(settings.SettingsError):
        home.load()


def test_show_reports_an_error_with_exit_2(home, capsys):
    file = home.repository_layer("[queue]\nbogus = 1\n")
    code, out, err = home.show(capsys)
    assert code == 2 and out == "" and "queue.bogus" in err and str(file) in err


def test_the_schema_file_is_the_one_the_code_describes_and_accepts_the_defaults():
    jsonschema = pytest.importorskip("jsonschema")
    import tomllib
    on_disk = json.loads(settings.SCHEMA_FILE.read_text())
    assert on_disk == settings.schema()
    with (shipped.DIR / "defaults.toml").open("rb") as handle:
        jsonschema.validate(tomllib.load(handle), on_disk)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"queue": {"bogus": 1}}, on_disk)


def test_the_engine_package_holds_no_shipped_data():
    engine = Path(settings.__file__).parent
    assert not (engine / "defaults.toml").exists() and not (engine / "roles").exists()
    assert (shipped.DIR / "defaults.toml").is_file() and (shipped.DIR / "roles").is_dir()


def test_the_shipped_role_instructions_exist(home):
    loaded = home.load()
    for role in ("worker", "reviewer"):
        assert settings.instruction_path(loaded.value(f"roles.{role}.instruction"), home.repo, shipped=shipped.DIR).is_file()


def test_a_repository_instruction_file_wins_over_the_shipped_one(home):
    (home.repo / "roles").mkdir()
    (home.repo / "roles" / "reviewer.md").write_text("mine")
    assert settings.instruction_path("roles/reviewer.md", home.repo, shipped=shipped.DIR).read_text() == "mine"


# role-probe reads the role and the provider from the settings

def probe(home, tmp_path, monkeypatch, *args):
    monkeypatch.setenv("PATH", f"{FIXTURES}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_RESULT", '{"verdict": "go", "data": {}}')
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log"))
    monkeypatch.setattr("vataga.engine.processes.STATE", tmp_path / "state")
    folder = tmp_path / "f"
    folder.mkdir(exist_ok=True)
    code = cli.run(["--config", str(home.machine), "engine", "role-probe", "--model", "claude:sonnet",
                    "--folder", str(folder), *args])
    log = tmp_path / "log"
    return code, (log.read_text().split() if log.exists() else [])


def test_probe_takes_effort_and_profile_from_the_settings(home, tmp_path, monkeypatch):
    home.machine_layer('[roles.reviewer]\neffort = "high"\n[agent]\nadapter = "hermes"\n[agents.hermes.profiles]\nclaude = "alt"\n')
    code, argv = probe(home, tmp_path, monkeypatch, "--role", "reviewer")
    assert code == 0
    assert argv[argv.index("--reasoning") + 1] == "high" and argv[argv.index("-p") + 1] == "alt"


def test_probe_of_a_role_the_settings_lack_is_refused(home, tmp_path, monkeypatch, capsys):
    code, argv = probe(home, tmp_path, monkeypatch, "--role", "nobody")
    assert code == 2 and argv == [] and "nobody" in capsys.readouterr().err


def test_probe_of_a_provider_the_settings_lack_is_refused(home, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", f"{FIXTURES}{os.pathsep}{os.environ['PATH']}")
    code = cli.run(["--config", str(home.machine), "engine", "role-probe", "--role", "reviewer",
                    "--model", "ghost:big", "--folder", str(tmp_path)])
    assert code == 2 and "ghost" in capsys.readouterr().err


def test_the_shipped_layer_names_no_private_profile():
    text = (shipped.DIR / "defaults.toml").read_text()
    assert "personal" not in text and "claude-work" not in text


def test_shipped_models_resolve_to_shipped_providers_with_their_own_name_as_profile(home):
    loaded = home.load()
    for role in ("worker", "reviewer"):
        assert loaded.value(f"roles.{role}.models") == ["claude:sonnet", "codex:terra"]
    for provider in ("claude", "codex"):
        assert loaded.table("agents.hermes.profiles")[provider] == provider


def test_per_head_must_name_steps_of_the_workflow(home):
    home.repository_layer(OWN)
    home.machine_layer('[workflows.own.nodes.worker]\nper = ["nonsense"]\n')
    with pytest.raises(settings.SettingsError, match="per: 'nonsense' is no fact"):
        home.load()


def test_epic_refresh_key_moved(home):
    home.machine_layer("[daemon]\nepic_refresh = 600\n")
    with pytest.raises(settings.SettingsError, match=r"epic_refresh moved to daemon\.queue_refresh"):
        home.load()
    assert settings.moved("daemon.epic_refresh") == "daemon.queue_refresh"
    home.machine_layer("[daemon]\nqueue_refresh = 600\n")
    assert home.load().value("daemon.queue_refresh") == 600


def test_per_names_a_fact_of_per_and_a_role_first_under_threads(home):
    home.repository_layer(OWN)
    home.machine_layer('[workflows.own.nodes.worker]\nper = ["bogus"]\n')
    with pytest.raises(settings.SettingsError, match="per: 'bogus' is no fact"):
        home.load()
    home.machine_layer('[workflows.own.nodes.worker]\nper = ["threads", "push"]\n')
    with pytest.raises(settings.SettingsError, match="per: 'push' is no fact"):
        home.load()
    home.machine_layer('[workflows.own.nodes.worker]\nper = ["head", "commit"]\n')
    assert getattr(home.load().scheme(None, "own").nodes["worker"], "per") == ("head", "commit")


def test_again_when_starts_when_and_waits_name_what_exists(home):
    home.repository_layer(OWN)
    home.machine_layer('[workflows.own]\nagain_when = "nothing"\n')
    with pytest.raises(settings.SettingsError, match="again_when: 'nothing' is no fact"):
        home.load()
    home.machine_layer('[workflows.own]\nstarts_when = "nothing"\n')
    with pytest.raises(settings.SettingsError, match="starts_when: unknown name nothing"):
        home.load()
    home.machine_layer('[workflows.own]\nagain_when = "head"\nstarts_when = "needs_work"\nchecks_from = "command"\n')
    found = home.load()
    assert found.workflow_value(None, "own", "again_when") == "head"
    assert found.workflow_value(None, "own", "starts_when") == "needs_work"
    assert found.workflow_value(None, "own", "checks_from") == "command"


def test_the_shipped_task_workflow_has_per_head_and_per_commit_and_the_push_node(home):
    scheme = home.load().scheme(None, "task")
    assert {n for n, node in scheme.nodes.items() if "head" in getattr(node, "per")} == {"reviewer", "checks", "qa", "qa again", "owner yes on merge"}
    assert {n for n, node in scheme.nodes.items() if "commit" in getattr(node, "per")} == {"push"}
    assert [e.to for e in scheme.edges_from("push") if e.when == "result == 'moved'"] == ["worker"]


def test_passes_and_limits_are_settings(home):
    found = home.load()
    assert found.table("roles.reviewer")["passes"] == ["go"]
    scheme = found.scheme(None, "task")
    assert getattr(scheme.nodes["checks"], "passes") == ("passed",)
    assert found.value("roles.worker.rounds") == 3
    assert {e.to for e in scheme.edges_from("base conflict: round limit")} >= {"worker"}       # the agent that resolves a conflict is a setting
    assert scheme.nodes["worker: round limit"].options == ("one more round", "stop")
    assert [e.to for e in scheme.edges_from("worker: round limit") if e.when == "result == 'stop'"] == ["stop"]


def test_a_role_passes_only_its_own_verdicts(home):
    home.repository_layer('[roles.reviewer]\npasses = ["approved"]\n')
    with pytest.raises(settings.SettingsError, match="roles.reviewer") as error:
        home.load()
    assert "'approved'" in str(error.value) and error.value.key.endswith("passes")


def test_stack_on_blockers_is_shipped_on_and_a_repository_may_turn_it_off(home):
    assert home.load().repository_value("vataga", "stack_on_blockers") is True
    home.repository_layer("[repositories.vataga]\nstack_on_blockers = false\n")
    assert home.load().repository_value("vataga", "stack_on_blockers") is False


def test_the_shipped_defaults_load_with_task_local_sharing_the_empty_prefix_and_disabled(home):
    loaded = home.load()
    assert loaded.repository_value("o/r", "workflows") == ["task", "pr comments", "pr review", "mention"]
    assert loaded.workflow_value("o/r", "task local", "prefix") == "" == loaded.workflow_value("o/r", "task", "prefix")
    assert loaded.workflow_value("o/r", "task local", "base_from") == "local"
    assert loaded.workflow_value("o/r", "task local", "fetch") is False
    assert loaded.is_scheme("o/r", "task local")
    scheme = loaded.scheme("o/r", "task local")
    assert scheme.nodes["merge locally"].do == "merge locally" and "push target" not in scheme.nodes and "owner yes on push target" not in scheme.nodes
    walked, node = [], scheme.start
    while scheme.nodes[node].kind != "end":      # the road of the usual run, node by node
        walked.append(node)
        node = next(e.to for e in scheme.edges_from(node) if e.id == f"{node}: next")
    assert walked == ["take task", "branch", "merge base", "worker", "reviewer", "checks", "qa gate", "owner yes on merge", "merge gate", "checkout gate",
                      "merge locally", "task status: done", "close task"] and node == "done"


def test_task_local_can_replace_task(home):
    home.machine_layer('[repository_defaults]\nworkflows = ["task local", "pr comments", "pr review", "mention"]\n')
    loaded = home.load()
    assert loaded.repository_value("vataga", "workflows")[0] == "task local"


def test_enabling_task_and_task_local_together_is_refused_naming_both(home):
    home.machine_layer('[repository_defaults]\nworkflows = ["task", "task local"]\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "task local" in str(error.value) and "task" in str(error.value)


def test_a_task_workflow_and_an_epic_workflow_need_the_same_base_from(home, monkeypatch):
    from vataga.engine import works_on       # the registries have no epic yet: stand-ins
    monkeypatch.setitem(works_on.WORKS_ON, "epic", works_on.WORKS_ON["task"])
    monkeypatch.setitem(works_on.SOURCES, "epics", works_on.Source("epic", works_on.tracker_queue))
    home.machine_layer('[repository_defaults]\nworkflows = ["task", "other"]\n'
                          '[workflows.other]\nprefix = "epic-"\nid_pattern = "[1-9][0-9]*"\nworks_on = "epic"\nstarts_from = "epics"\nbase_from = "local"\nstart = "done"\n'
                          '[workflows.other.nodes.done]\nkind = "end"\nreason = "done"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "base_from" in str(error.value)


CLOSING = schemes.minimal("closing", prefix="closing-", id_pattern="[1-9][0-9]*", works_on="epic", starts_from="epics", needs_epic_branch=False)


@pytest.mark.parametrize("other", ["epic", "epic local"])
def test_two_epic_workflows_refused_naming_repository(home, other):
    home.repository_layer(f'[repository_defaults]\nworkflows = ["{other}", "closing"]\n' + CLOSING)
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    text = str(error.value)
    assert "vataga.toml" in text and f"{other} and closing" in text and "works_on = 'epic'" in text


def test_a_repository_override_making_a_second_epic_workflow_is_refused_naming_the_repository(home):
    home.machine_layer('[repository_defaults]\nworkflows = ["epic", "mention"]\n'
                       '[repositories."o/r".workflows.mention]\nworks_on = "epic"\nstarts_from = "epics"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "for o/r" in str(error.value) and "epic and mention" in str(error.value) and error.value.repository == "o/r"


# --- findings (#657) ---

def test_the_findings_settings_are_shipped(home):
    loaded = home.load()
    assert loaded.value("repository_defaults.findings.sources") == ["command"]
    assert loaded.value("repository_defaults.findings.role")
    assert loaded.value("repository_defaults.findings.outcomes.needs_owner") == ["attach to epic"]
    assert loaded.value("repository_defaults.findings.outcomes.allowed") == ["standalone", "standalone after epic", "attach to epic", "comment on task", "ask owner"]
    assert loaded.repository_value("o/r", "findings.sources") == ["command"]


def test_the_findings_file_is_shipped_empty(home):
    assert home.load().value("repository_defaults.findings.file") == ""


def test_a_repository_overrides_the_findings_settings(home):
    home.machine_layer('[repositories."o/r"]\nfindings.role = "qa"\n'
                       'findings.outcomes.needs_owner = []\nfindings.outcomes.allowed = ["drop"]\n')
    loaded = home.load()
    assert loaded.repository_value("o/r", "findings.role") == "qa"
    assert loaded.repository_value("o/r", "findings.outcomes.allowed") == ["drop"]


@pytest.mark.parametrize("layer", ["[repository_defaults.findings]", '[repositories."o/r".findings]'])
def test_findings_queue_at_once_is_refused_naming_cards_confirm(home, layer):
    home.machine_layer(f"{layer}\nqueue_at_once = true\n")
    with pytest.raises(settings.SettingsError, match=r"queue_at_once.*cards\.confirm") as caught:
        home.load()
    assert caught.value.path.endswith("findings.queue_at_once")


def test_an_unknown_findings_source_stops_the_load_naming_path_key_and_repository(home):
    home.machine_layer('[repositories."o/r"]\nfindings.sources = ["command", "nowhere"]\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    err = error.value
    assert err.path == "repositories.o/r.findings.sources" and err.repository == "o/r"
    assert "nowhere" in str(err) and "findings.sources" in err.key and "o/r" in err.key


def test_a_findings_source_that_does_not_yield_a_finding_stops_the_load(home):
    home.repository_layer('[repository_defaults]\nfindings.sources = ["mentions"]\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert error.value.path == "repository_defaults.findings.sources" and "mention" in str(error.value) and "finding" in str(error.value)


def test_findings_outcomes_that_need_the_owner_must_be_allowed(home):
    home.repository_layer('[repository_defaults]\nfindings.outcomes.needs_owner = ["bogus"]\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "bogus" in str(error.value) and "needs_owner" in error.value.path


def test_findings_queue_at_once_is_a_boolean(home):
    home.repository_layer('[repository_defaults]\nfindings.queue_at_once = "yes"\n')
    with pytest.raises(settings.SettingsError):
        home.load()


# --- key paths, validation of an edit, the settings the UI edits (#279) ---

DOTTED = "o/app.example"
DOTTED_KEY = 'repositories."o/app.example".workflows.task.edges."merge: behind".to'
DOTTED_MACHINE = (f'[repositories."{DOTTED}"]\npublic = true\n'
                  f'[repositories."{DOTTED}".workflows.task.edges."merge: behind"]\nto = "stopped"\n')


def write_repository_layer(home, name, text):
    file = home.repo / "engine" / f"{name}.toml"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


def test_a_repository_named_with_a_dot_loads_with_whole_segments(home):
    home.machine_layer(DOTTED_MACHINE)
    loaded = settings.load(None, machine_file=home.machine, shipped=shipped.DIR)
    path = f"repositories.{DOTTED}.workflows.task.edges.merge: behind.to"
    assert loaded.segments[path] == ("repositories", DOTTED, "workflows", "task", "edges", "merge: behind", "to")
    assert loaded.value(path) == "stopped" and loaded.value(f"repositories.{DOTTED}.public") is True
    assert loaded.names("repositories") == [DOTTED]


def test_validate_loads_the_settings_repository_layer_of_a_dotted_repository(home):
    write_repository_layer(home, DOTTED, "[queue]\nbogus = 1\n")
    with pytest.raises(settings.SettingsError) as raised:
        settings.validate(home.machine, DOTTED_MACHINE)
    assert raised.value.repository == DOTTED and "queue.bogus" in str(raised.value)


def test_toml_key_and_parse_key_round_trip():
    segments = ("repositories", DOTTED, "workflows", "task", "edges", "merge: behind", "to")
    assert settings.toml_key(segments) == DOTTED_KEY
    assert settings.parse_key(DOTTED_KEY) == segments
    odd = ("a", 'q"uote\\', "é")
    assert settings.parse_key(settings.toml_key(odd)) == odd


@pytest.mark.parametrize("text", ["", "a..b", "a.", 'a."b', "a b", ".a", 'a."b".', "a.'b' c"])
def test_parse_key_refuses_malformed_text(text):
    with pytest.raises(ValueError):
        settings.parse_key(text)


def test_leaf_of_and_is_table_walk_the_spec():
    segments = settings.parse_key(DOTTED_KEY)
    assert settings.leaf_of(segments).kind == "str" and not settings.is_table(segments)
    env = ("agents", "claude", "env", "X")
    assert settings.leaf_of(env) is not None and not settings.is_table(env)
    assert settings.leaf_of(("providers",)) is None and settings.is_table(("providers",))
    assert settings.is_table(("agents", "claude", "env")) and settings.is_table(("repositories", DOTTED))
    assert settings.leaf_of(("queue", "nope")) is None and not settings.is_table(("queue", "nope"))
    assert settings.leaf_of(("queue", "parallel", "more")) is None


def test_two_segment_tuples_with_one_dotted_string_are_ambiguous():
    spec = settings.Table({"x": settings.Each(settings.Each(settings.Leaf("int")))})
    with pytest.raises(settings.SettingsError, match="ambiguous key"):
        settings.flatten({"x": {"a.b": {"c": 1}, "a": {"b.c": 2}}}, spec, settings.MACHINE, "f.toml")


def test_a_flatten_error_carries_the_path_and_the_key():
    with pytest.raises(settings.SettingsError) as raised:
        settings.flatten({"queue": {"bogus": 1}}, settings.SPEC, settings.MACHINE, "f.toml")
    assert raised.value.path == "queue.bogus" and raised.value.key == "queue.bogus"


def test_validate_names_the_path_of_a_role_with_an_unknown_provider(home):
    with pytest.raises(settings.SettingsError) as raised:
        settings.validate(home.machine, '[roles.worker]\nmodels = ["nope:x"]\n')
    error = raised.value
    assert error.path == "roles.worker.models" and error.key == "roles.worker.models" and error.repository is None


DROPS_WORKER = '[workflows.task.nodes.worker]\ndisabled = true\n'      # the edges of the shipped task that lead to `worker` stay


def test_a_repository_that_drops_a_node_a_global_edge_names_is_refused_with_its_name(home):
    text = f'[repositories."o/r"]\npath = "/x"\n[repositories."o/r".{DROPS_WORKER[1:]}'
    with pytest.raises(settings.SettingsError) as raised:
        settings.validate(home.machine, text)
    assert raised.value.repository == "o/r" and raised.value.key == "to" and raised.value.path.startswith("workflows.task.edges.")
    assert "worker" in str(raised.value)
    with pytest.raises(settings.SettingsError):      # the same error without a repository layer
        settings.load(None, machine_file=home.machine, machine_text=text, shipped=shipped.DIR)


def test_a_settings_repository_file_that_drops_a_node_is_refused_with_its_repository(home):
    write_repository_layer(home, "o/r", DROPS_WORKER)      # the edges that lead to `worker` stay
    with pytest.raises(settings.SettingsError) as raised:
        settings.validate(home.machine, '[repositories."o/r"]\npath = "/x"\n')
    assert raised.value.repository == "o/r"


def test_a_valid_edit_validates(home):
    write_repository_layer(home, "o/r", "[roles.worker]\neffort = \"high\"\n")
    assert settings.validate(home.machine, '[queue]\nparallel = 3\n[repositories."o/r"]\npath = "/x"\n') is None


def test_load_reads_the_machine_text_it_is_given(home):
    home.machine_layer("[queue]\nparallel = 2\n")
    loaded = settings.load(None, machine_file=home.machine, machine_text="[queue]\nparallel = 7\n", shipped=shipped.DIR)
    assert loaded.value("queue.parallel") == 7 and loaded.files[settings.MACHINE] == home.engine


def test_the_defaults_carry_the_models_and_the_web_settings(home):
    loaded = settings.load(None, machine_file=home.machine, shipped=shipped.DIR)
    assert loaded.value("providers.claude.models") == ["sonnet"] and loaded.value("providers.codex.models") == ["terra"]
    assert loaded.value("web.settings_edit") == ["local", "public"]
    readonly = loaded.value("web.public_readonly")
    assert {"api", "roles.*.instruction", "repositories.*.check", "providers.*.credits"} <= set(readonly)


@pytest.mark.parametrize("key", ["public_readonly", "settings_edit"])
def test_web_write_controls_are_machine_only(home, key):
    home.repository_layer(f"[web]\n{key} = []\n")
    with pytest.raises(settings.SettingsError, match="allowed only in the machine"):
        home.load()


def test_settings_edit_names_the_listeners_it_allows(home):
    with pytest.raises(settings.SettingsError, match="local, public"):
        settings.validate(home.machine, '[web]\nsettings_edit = ["phone"]\n')
    assert settings.validate(home.machine, "[web]\nsettings_edit = []\n") is None


def test_recommended_shipped_only_where_offered(home):
    loaded = home.load()
    seen = 0
    for workflow in loaded.names("workflows"):
        if not loaded.is_scheme(None, workflow):
            continue
        for name, node in loaded.scheme(None, workflow).nodes.items():
            if name.endswith(": round limit") and node.recommended:
                assert node.recommended == "one more round" and "one more round" in node.options, (workflow, name)
                seen += 1
            else:
                assert node.kind == "ask" or not node.recommended, (workflow, name)
    assert seen >= 3
    task = loaded.scheme(None, "task")
    assert all(task.nodes[n].recommended == "one more round" for n in ("worker: round limit", "reviewer: round limit", "base conflict: round limit"))


def test_question_bounds_are_checked_against_the_message_limit(home):
    home.repository_layer("[inbox]\nquestion_max = 3000\n")
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "inbox.question_max" in str(error.value) and "4096" in str(error.value)
    home.repository_layer('[inbox]\noption_id = "["\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "inbox.option_id" in str(error.value)


def test_inbox_question_defaults(home):
    loaded = home.load()
    assert [loaded.value(f"inbox.{k}") for k in ("options_max", "question_max", "label_max", "detail_max", "line_max")] == [6, 1000, 64, 300, 300]
    assert loaded.value("inbox.option_id") == "[a-z0-9][a-z0-9_-]{0,39}"


def test_setup_settings_ship_a_value_and_are_machine_only(home):
    loaded = settings.load(None, machine_file=home.machine, shipped=shipped.DIR)
    assert loaded.value("daemon.setup_timeout") == 600 and loaded.value("daemon.output_tail_lines") == 20
    assert loaded.repository_value("demo", "setup") == ""
    assert {"repositories.*.setup", "repositories.*.live_check", "repository_defaults.setup", "repository_defaults.live_check"} <= set(loaded.value("web.public_readonly"))
    home.repository_layer('[repositories.demo]\nsetup = "ln -s ../.venv .venv"\n')
    with pytest.raises(settings.SettingsError, match="allowed only in the machine"):
        home.load()


@pytest.mark.parametrize("text,key", [
    ('[report]\nreview_steps = ["checks"]\n', "report.review_steps"),
    ('[report.causes]\nodd = {step = "x"}\n', "report.causes.odd"),
    ('[report.causes]\nodd = {aborted = "x", result = "y"}\n', "report.causes.odd"),
])
def test_report_classification_is_checked(home, text, key):
    home.repository_layer(text)
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert key in str(error.value)


@pytest.mark.parametrize("value", ["always", "", "Owner"])
def test_cards_confirm_other_than_owner_or_none_stops_loading(home, value):
    home.repository_layer(f'[repository_defaults.cards]\nconfirm = "{value}"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "cards.confirm" in str(error.value)


def test_a_scheme_condition_reads_cards_confirm(home):
    loaded = home.load()
    assert loaded.repository_value("vataga", "cards.confirm") == "owner"
    home.repository_layer('[repository_defaults.cards]\nconfirm = "none"\n')
    assert home.load().repository_value("vataga", "cards.confirm") == "none"


def test_an_unknown_input_stops_loading_with_the_key(tmp_path):
    (tmp_path / "engine.toml").write_text('[roles.worker]\ninputs = ["nope"]\n')
    with pytest.raises(settings.SettingsError) as error:
        settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    assert "roles.worker.inputs" in str(error.value) and "nope" in str(error.value)


def test_the_architect_role_is_shipped_with_its_check_and_inputs():
    loaded = settings.load(None, Path("/nonexistent/machine.toml"), shipped=shipped.DIR)
    assert loaded.value("roles.architect.instruction") == "roles/architect.md"
    assert loaded.value("roles.architect.verdicts") == ["split", "remainder", "refuse", "invalid result"]
    assert loaded.value("roles.architect.passes") == ["split", "remainder", "refuse"]
    assert (loaded.value("roles.architect.check"), loaded.value("roles.architect.inputs"), loaded.value("roles.architect.rounds")) == ("cards", ["open_cards"], 3)
    assert loaded.value("roles.architect.writes_code") is False


def test_load_without_shipped_is_refused_naming_the_argument(home):
    with pytest.raises(settings.SettingsError, match="pass shipped="):
        settings.load("vataga", home.machine)


def test_the_shipped_directory_comes_from_the_caller(home, tmp_path):
    import shutil
    copy = tmp_path / "shipped"
    shutil.copytree(shipped.DIR, copy)
    file = copy / "defaults.toml"
    text = file.read_text()
    original = settings.load("vataga", home.machine, shipped=shipped.DIR).value("roles.worker.rounds")
    file.write_text(re.sub(r"(?s)(\[roles\.worker\]\n.*?\nrounds = )\d+", lambda m: m.group(1) + str(original + 7), text, count=1))
    (copy / "roles" / "worker.md").write_text("changed worker")
    loaded = settings.load("vataga", home.machine, shipped=copy)
    assert loaded.value("roles.worker.rounds") == original + 7
    path = settings.instruction_path(loaded.value("roles.worker.instruction"), home.repo, shipped=copy)
    assert path.is_relative_to(copy) and path.read_text() == "changed worker"


@pytest.mark.parametrize("method", ["squash", "rebase"])
def test_stack_in_epic_with_a_squash_merge_method_is_refused_naming_both_keys(home, method):
    file = home.machine_layer(f'[repositories.vataga]\nstack_in_epic = true\nmerge_method = "{method}"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    message = str(error.value)
    assert "repositories.vataga.stack_in_epic" in message and "merge_method" in message and str(file) in message


def test_stack_in_epic_with_merge_is_accepted(home):
    home.machine_layer('[repositories.vataga]\nstack_in_epic = true\nmerge_method = "merge"\n')
    assert home.load().repository_value("vataga", "stack_in_epic") is True


@pytest.mark.parametrize("method", ["merge", "squash", "rebase"])
def test_stack_in_epic_off_accepts_any_merge_method(home, method):
    home.machine_layer(f'[repositories.vataga]\nstack_in_epic = false\nmerge_method = "{method}"\n')
    assert home.load().repository_value("vataga", "stack_in_epic") is False
