"""Findings (C13): the record, its text and marker, the journal `finding-<id>`, `WORKS_ON["finding"]` and the source `command`.

The fakes are those of test_run.py; a finding touches no tracker: the journal is the only record.
"""
import pytest

from singlepane import cli
from singlepane.engine import findings, inbox, refs, run, settings
from singlepane.engine.decisions import Wait
from singlepane.engine.journal import Journal
from singlepane.engine.works_on import SOURCES, WORKS_ON
from tests.engine import test_run as base
from tests.engine.test_run import REPOSITORY

SCHEME = """
[workflows.finding]
prefix = "finding-"
id_pattern = "[0-9a-f]{12}"
works_on = "finding"
starts_from = "command"
takes_slot = false
start = "triage"
on_end = "cleanup"

[workflows.finding.nodes.triage]
kind = "ask"
options = ["seen"]
passes = ["seen"]
next = "done"

[workflows.finding.nodes.done]
kind = "end"
reason = "done"
"""
RECORD = dict(location="singlepane/engine/run.py:120", seen="the retry loop never stops", why="the counter is reset on every pass")


def world_of(tmp_path, extra=SCHEME, workflows='"task", "finding"'):
    folder = tmp_path / "machine"
    folder.mkdir()
    (folder / "engine.toml").write_text(f'[repository_defaults]\nworkflows = [{workflows}]\n[skills]\nadapter = "none"\n{extra}')
    loaded = settings.load(None, machine_file=folder / "machine.toml")
    world = base.World(tmp_path)
    engine = run.Engine(loaded, REPOSITORY, base.Tracker(world), base.Host(world), base.Git(world), base.Agent(world, {}),
                        state=tmp_path / "state", choose=base.PICK)
    return engine


def record(**changes):
    return findings.make(**{**RECORD, **changes})


# ---- the record, its text and its marker

def test_a_finding_is_unverified_and_its_text_reads_back():
    one = record()
    assert one.status == "unverified"
    assert findings.parse(findings.text(one)) == one
    assert findings.marker(one) in findings.text(one)


def test_the_marker_ignores_spacing_and_follows_the_content():
    assert findings.marker(record()) == findings.marker(record(seen="the  retry loop\nnever stops "))
    assert findings.marker(record()) != findings.marker(record(location="singlepane/engine/run.py:121"))
    assert findings.marker(record()) != findings.marker(record(why="another reason"))
    assert len(findings.marker(record())) == 12


@pytest.mark.parametrize("location", ["", "run.py", "run.py:", "run.py:0", "run.py:x", ":12", "run.py:1:2"])
def test_a_location_must_be_file_and_line(location):
    with pytest.raises(ValueError, match="file:line"):
        record(location=location)


@pytest.mark.parametrize("field", ["seen", "why"])
def test_what_was_seen_and_why_must_be_said(field):
    with pytest.raises(ValueError, match=field):
        record(**{field: "  "})


def test_a_text_that_is_no_finding_is_refused():
    with pytest.raises(ValueError):
        findings.parse("some other comment")


# ---- the journal

def test_the_command_enters_a_finding_once_and_a_retry_does_not_enter_it_again(tmp_path):
    engine = world_of(tmp_path)
    ref, entered = findings.enter(engine, record())
    assert entered and ref.text() == f"{REPOSITORY}#finding-{findings.marker(record())}"
    before = Journal(REPOSITORY, ref.name(), engine.state).read()
    assert [e.get("workflow") for e in before[:1]] == ["finding"]
    assert before[1]["finding"] == {**RECORD, "status": "unverified"} and before[1]["marker"] == findings.marker(record())
    again, entered = findings.enter(engine, record())
    assert (again, entered) == (ref, False)
    assert Journal(REPOSITORY, ref.name(), engine.state).read() == before
    assert len(Journal.all(engine.state)) == 1


def test_a_different_finding_has_a_journal_of_its_own(tmp_path):
    engine = world_of(tmp_path)
    one, _ = findings.enter(engine, record())
    two, entered = findings.enter(engine, record(location="a.py:1"))
    assert entered and one != two and len(Journal.all(engine.state)) == 2


def test_the_entry_starts_the_scheme(tmp_path):
    engine = world_of(tmp_path)
    ref, _ = findings.enter(engine, record())
    [(found, _)] = SOURCES["command"].find(engine, "finding", None)
    assert found == ref
    assert run.step(engine, found).decision == Wait("triage")
    [item] = inbox.listing(engine.state, lambda repository: engine)
    assert (item.reference, item.step, item.workflow) == (ref.text(), "triage", "finding")


def test_the_source_finds_only_the_journals_of_its_workflow(tmp_path):
    engine = world_of(tmp_path)
    Journal(REPOSITORY, "7", engine.state, first={"workflow": "task"}).append({"note": "a task"})
    assert SOURCES["command"].find(engine, "finding", None) == []
    ref, _ = findings.enter(engine, record())
    assert [r for r, _ in SOURCES["command"].find(engine, "finding", None)] == [ref]
    assert SOURCES["command"].yields == "finding"


def test_no_workflow_for_findings_is_said(tmp_path):
    engine = world_of(tmp_path, extra="", workflows='"task"')
    with pytest.raises(ValueError, match="works_on"):
        findings.enter(engine, record())
    assert Journal.all(engine.state) == []


def test_the_settings_allow_one_workflow_to_take_findings_from_the_command(tmp_path):
    other = SCHEME.replace("finding", "finding2").replace('works_on = "finding2"', 'works_on = "finding"').replace("finding2-", "other-")
    with pytest.raises(settings.SettingsError, match="same references"):
        world_of(tmp_path, extra=SCHEME + other, workflows='"task", "finding", "finding2"')


# ---- what the workflow works on

def test_the_facts_describe_and_fingerprint_follow_the_record(tmp_path):
    engine = world_of(tmp_path)
    ref, _ = findings.enter(engine, record())
    entries = Journal(REPOSITORY, ref.name(), engine.state).read()
    kind = WORKS_ON["finding"]
    facts = kind.facts(engine, ref, entries)
    assert facts.task is None and not facts.closed and facts.title == RECORD["location"]
    assert findings.parse(facts.finding) == record()
    assert RECORD["seen"] in kind.describe(engine, facts) and RECORD["why"] in kind.describe(engine, facts)
    assert kind.branch(engine, facts) is None
    assert kind.fingerprint(facts) == kind.fingerprint(kind.facts(engine, ref, entries))


def test_facts_of_a_journal_without_a_record_are_refused(tmp_path):
    engine = world_of(tmp_path)
    ref = refs.parse(engine.loaded, f"{REPOSITORY}#finding-{'a' * 12}")
    with pytest.raises(ValueError, match="no finding"):
        WORKS_ON["finding"].facts(engine, ref, [{"workflow": "finding"}])


def test_a_source_that_yields_another_kind_is_refused_by_the_settings(tmp_path):
    with pytest.raises(settings.SettingsError, match="yields"):
        world_of(tmp_path, extra=SCHEME.replace('works_on = "finding"', 'works_on = "task"'))


# ---- the command

def test_the_cli_enters_once_and_says_so(tmp_path, monkeypatch, capsys):
    engine = world_of(tmp_path)
    monkeypatch.setattr(run, "connect", lambda loaded, repository: engine)
    monkeypatch.setattr(settings, "load", lambda repository, config: engine.loaded)
    argv = ["engine", "finding", "add", REPOSITORY, RECORD["location"], "--seen", RECORD["seen"], "--why", RECORD["why"]]
    assert cli.run(["--config", str(tmp_path / "machine.toml"), *argv]) == 0
    first = capsys.readouterr().out
    assert cli.run(["--config", str(tmp_path / "machine.toml"), *argv]) == 0
    second = capsys.readouterr().out
    name = f"{REPOSITORY}#finding-{findings.marker(record())}"
    assert f"entered {name}" in first and f"already entered {name}" in second
    assert len(Journal.all(engine.state)) == 1


def test_the_cli_refuses_a_location_without_a_line(tmp_path, monkeypatch, capsys):
    engine = world_of(tmp_path)
    monkeypatch.setattr(run, "connect", lambda loaded, repository: engine)
    monkeypatch.setattr(settings, "load", lambda repository, config: engine.loaded)
    assert cli.run(["--config", str(tmp_path / "machine.toml"), "engine", "finding", "add", REPOSITORY, "run.py", "--seen", "x", "--why", "y"]) == 2
    assert "file:line" in capsys.readouterr().err
    assert Journal.all(engine.state) == []


# ---- the source `file` (a Markdown list)

FILE_SCHEME = SCHEME.replace("[workflows.finding", "[workflows.filed").replace('prefix = "finding-"', 'prefix = "filed-"').replace('starts_from = "command"', 'starts_from = "file"')
LIST = """# Findings of the sweep

Some words that are no item.

- singlepane/engine/run.py:120 | the retry loop never stops | the counter is reset on every pass
* a.py:1-3 | a branch is dead | nothing sets the flag
- not an item with a location
"""


def file_world(tmp_path, content=LIST):
    folder = tmp_path / "list.md"
    if content is not None:
        folder.write_text(content)
    engine = world_of(tmp_path, extra=FILE_SCHEME + f'\n[repository_defaults.findings]\nfile = "{folder}"\nsources = ["file"]\n', workflows='"task", "filed"')
    return engine, folder


def test_the_list_is_read_item_by_item():
    found, bad = findings.read_list(LIST)
    assert found == [record(), findings.make("a.py:1-3", "a branch is dead", "nothing sets the flag")]
    assert [line for line, _ in bad] == [7]


def test_the_source_file_enters_each_finding_once_and_a_re_read_enters_nothing_again(tmp_path):
    engine, _ = file_world(tmp_path)
    assert SOURCES["file"].yields == "finding"
    first = SOURCES["file"].find(engine, "filed", None)
    assert len(first) == 2 and len(Journal.all(engine.state)) == 2
    before = [Journal(REPOSITORY, ref.name(), engine.state).read() for ref, _ in first]
    assert {e[1]["source"] for e in before} == {"file"} and findings.marker(record()) in {e[1]["marker"] for e in before}
    again = SOURCES["file"].find(engine, "filed", None)
    assert [r for r, _ in again] == [r for r, _ in first]
    assert [Journal(REPOSITORY, ref.name(), engine.state).read() for ref, _ in again] == before


def test_a_finding_added_to_the_file_is_entered_at_the_next_read(tmp_path):
    engine, path = file_world(tmp_path)
    SOURCES["file"].find(engine, "filed", None)
    path.write_text(LIST + "- b.py:9 | seen | why\n")
    assert len(SOURCES["file"].find(engine, "filed", None)) == 3


def test_no_file_or_a_missing_file_finds_nothing(tmp_path):
    engine, path = file_world(tmp_path, content=None)
    assert SOURCES["file"].find(engine, "filed", None) == []
    assert Journal.all(engine.state) == []
