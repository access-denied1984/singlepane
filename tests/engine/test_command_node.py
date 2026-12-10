"""The `command` node (vataga/engine/command_node.py): real `python -c` processes on the fakes of test_run.py."""
from vataga import shipped
import ast
import json
import os
import sys
import time

import pytest

from vataga.engine import interpret, processes, run, scheme, settings
from vataga.engine.adapters.command_check import CommandCheck
from vataga.engine.refs import Ref
from tests.engine.test_run import REPOSITORY, Crash, build

REF = Ref(REPOSITORY, "cmd", "7", "c-")
NODE = "run it"


def python(code, *args):
    return [sys.executable, "-c", code, *args]


def table(argv, repeat=True, extra=""):
    return ('[workflows.cmd]\nworks_on = "task"\nprefix = "c-"\nid_pattern = "[0-9]+"\nstart = "run it"\n'
            f'[workflows.cmd.nodes."run it"]\nkind = "command"\nrun = {json.dumps(argv)}\n'
            + ('repeat = "safe"\n' if repeat else "") + extra +
            '[workflows.cmd.nodes.done]\nkind = "end"\nreason = "done"\n'
            '[workflows.cmd.edges."run it: next"]\nfrom = "run it"\nto = "done"\n')


def load(tmp_path, argv, repeat=True, extra="", other=""):
    (tmp_path / "engine.toml").write_text(
        f'[skills]\nadapter = "none"\n[repository_defaults]\nworkflows = ["cmd"]\n[repositories.{REPOSITORY}]\npath = "/x"\n'
        + table(argv, repeat, extra) + other)
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def command(tmp_path, argv, **kwargs):
    world, agent, engine = build(tmp_path)
    engine.loaded = load(tmp_path, argv, **kwargs)
    engine.command = CommandCheck(state=tmp_path / "checks")
    return world, engine


def journal(engine):
    return run.Journal(REPOSITORY, REF.name(), engine.state).read()


def finish(engine):
    """Step until the node has a result; its journal entry."""
    for _ in range(300):
        run.step(engine, REF)
        found = [e for e in journal(engine) if e.get("step") == NODE and "result" in e]
        if found:
            return found[-1]
        time.sleep(0.05)
    raise AssertionError(f"no result: {journal(engine)}")


def handles(engine):
    return [e["handle"] for e in journal(engine) if e.get("started") == NODE and "handle" in e]


def wait_for(condition):
    for _ in range(300):
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


def running(pid):
    return processes.process_start(pid) is not None


def test_a_command_runs_without_a_shell_and_returns_exit_and_tail(tmp_path):
    code = "import sys; print(sys.argv[1:]); sys.exit(int(sys.argv[1]))"
    world, engine = command(tmp_path, python(code, "0", "$(echo no); `x` *", "{branch}", "at={head}", "{ref}", "{folder}"))
    entry = finish(engine)
    folder = str(tmp_path / "sp-7")
    assert entry["result"] == "ok" and entry["data"]["exit"] == 0
    assert entry["data"]["tail"].strip() == str(["0", "$(echo no); `x` *", world.branch, "at=", f"{REPOSITORY}#c-7", folder])


@pytest.mark.parametrize("argv, code", [(python("import sys; print('bad'); sys.exit(3)"), 3), (["/no/such/program"], 127),
                                        (["eval", "exit 0"], 127), (["a=b"], 127)])
def test_a_command_that_fails_or_is_no_program_is_failed(tmp_path, argv, code):
    world, engine = command(tmp_path, argv)
    entry = finish(engine)
    assert entry["result"] == "failed" and entry["data"]["exit"] == code


def test_the_tail_is_redacted_and_the_environment_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "ambient-token-value")
    monkeypatch.setenv("PLAIN", "plain")
    code = "print(sorted(x.split('=')[0] for x in open('/proc/self/environ').read().split(chr(0)) if x))"
    world, engine = command(tmp_path, python(code), extra='env = ["PLAIN"]\n')
    entry = finish(engine)
    names = set(ast.literal_eval(entry["data"]["tail"].strip()))
    if "TEST_AFFECTED_COVERAGE" in os.environ:       # the collector of tools/test-affected adds its variables to every child
        names -= {"PYTHONPATH", *(name for name in names if name.startswith("TEST_AFFECTED_"))}
    assert names == {"PLAIN", "RUN_DIR"}
    assert "ambient-token-value" not in json.dumps(journal(engine))


@pytest.mark.parametrize("word, extra", [
    ("{env:API_TOKEN}", 'env = ["API_TOKEN"]\n'),
    ("{file:SECRET}", ""),
    ("env", 'env = ["API_TOKEN"]\n'),            # no reference: the child reads the variable it was given
    ("setting", ""),                              # a secret of the settings
])
def test_a_secret_in_the_output_is_in_no_journal(tmp_path, monkeypatch, word, extra):
    value = "s3cret-value-91"
    monkeypatch.setenv("API_TOKEN", value)
    (tmp_path / "secret").write_text(value + "\n")
    word = word.replace("SECRET", str(tmp_path / "secret"))
    other = ""
    if word == "env":
        code = "import os; print(os.environ['API_TOKEN'] + 'x' * 5000)"       # the cut of the tail goes through no secret
    elif word == "setting":
        code, other = f"print('{value[::-1]}'[::-1])", f'[agents.codex.env]\nOTHER = "{value}"\n'
    else:
        code = "import sys; print(sys.argv[1] + 'x' * 2990)"
    world, engine = command(tmp_path, python(code, word), extra=extra, other=other)
    entry = finish(engine)
    assert entry["result"] == "ok" and entry["data"]["tail"] == "***"
    assert value[6:] not in json.dumps(journal(engine))
    assert all(value[6:] not in p.read_text() for p in (tmp_path / "checks").glob("*/*") if p.is_file())


def test_a_referenced_value_that_changed_withholds_the_output(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("first-value")
    world, engine = command(tmp_path, python("import sys; print(sys.argv[1])", "{file:%s}" % secret))
    run.step(engine, REF)
    wait_for(lambda: engine.command.poll(handles(engine)[0]) == "finished")
    secret.write_text("second-value")
    entry = finish(engine)
    assert entry["data"] == {"exit": 0, "tail": "***"} and "first-value" not in json.dumps(journal(engine))


@pytest.mark.parametrize("word, extra", [("{file:/no/such/file}", ""), ("{env:UNSET_NAME}", 'env = ["UNSET_NAME"]\n')])
def test_an_unreadable_reference_starts_nothing(tmp_path, monkeypatch, word, extra):
    monkeypatch.delenv("UNSET_NAME", raising=False)
    world, engine = command(tmp_path, python("pass", word), extra=extra)
    entry = finish(engine)
    assert entry["result"] == "failed" and entry["data"]["exit"] is None and entry["data"]["reason"]
    assert not handles(engine)


SLEEPERS = ("import subprocess, sys, os, time\n"
            "a = subprocess.Popen(['sleep', '60'])\n"
            "b = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
            "open('pids.tmp', 'w').write('%d %d %d' % (os.getpid(), a.pid, b.pid)); os.rename('pids.tmp', 'pids')\n"
            "time.sleep(60)\n")


def test_timeout_kills_the_group_and_records_timeout(tmp_path):
    world, engine = command(tmp_path, python(SLEEPERS), extra="timeout = 1\n")
    run.step(engine, REF)
    pids_file = tmp_path / "sp-7" / "pids"
    wait_for(pids_file.exists)
    pids = [int(p) for p in pids_file.read_text().split()]
    entry = finish(engine)
    assert entry["result"] == "timeout" and entry["data"]["exit"] is None
    wait_for(lambda: not any(running(p) for p in pids))


def test_the_owners_stop_reaches_a_command_without_a_token_in_its_environment(tmp_path):
    world, engine = command(tmp_path, python(SLEEPERS))
    run.step(engine, REF)
    pids_file = tmp_path / "sp-7" / "pids"
    wait_for(pids_file.exists)
    handle = handles(engine)[0]
    assert engine.command.stop(handle, force=True) == "signalled"
    wait_for(lambda: engine.command.stop(handle, force=True) == "gone")
    assert not any(running(int(p)) for p in pids_file.read_text().split())


COUNT = "open('count', 'a').write('x')"


def count(tmp_path):
    return len((tmp_path / "sp-7" / "count").read_text())


def test_a_started_command_with_repeat_safe_runs_again_and_one_without_is_a_load_error(tmp_path, monkeypatch):
    world, engine = command(tmp_path, python(COUNT))

    def die(*args):
        raise Crash()

    monkeypatch.setattr(engine.command, "start_argv", die)
    with pytest.raises(Crash):
        run.step(engine, REF)
    monkeypatch.undo()
    assert finish(engine)["result"] == "ok" and count(tmp_path) == 1
    with pytest.raises(settings.SettingsError, match="run it.*repeat"):
        load(tmp_path, python(COUNT), repeat=False)


def test_a_lost_process_is_run_again(tmp_path):
    code = COUNT + "\nimport os, signal, time\nif len(open('count').read()) == 1: os.kill(os.getppid(), signal.SIGKILL)"
    world, engine = command(tmp_path, python(code))
    assert finish(engine)["result"] == "ok"
    assert count(tmp_path) == 2 and len(handles(engine)) == 2


def test_a_crash_after_started_is_settled_by_the_handle(tmp_path, monkeypatch):
    world, engine = command(tmp_path, python(COUNT))
    real = engine.command.start_argv

    def start_then_die(*args):
        real(*args)
        raise Crash()

    monkeypatch.setattr(engine.command, "start_argv", start_then_die)
    with pytest.raises(Crash):
        run.step(engine, REF)
    monkeypatch.undo()
    engine.command = CommandCheck(state=tmp_path / "checks")        # a new engine
    assert finish(engine)["result"] == "ok"
    assert count(tmp_path) == 1 and len(handles(engine)) == 1


def test_done_when_true_runs_nothing(tmp_path):
    world, engine = command(tmp_path, python(COUNT), repeat=False, extra='done_when = "!closed"\n')
    outcome = run.step(engine, REF)
    assert (outcome.result, outcome.note) == ("ok", "already done")
    assert not handles(engine) and not (tmp_path / "checks").exists()


def test_done_when_false_runs_the_command(tmp_path):
    world, engine = command(tmp_path, python(COUNT), repeat=False, extra='done_when = "closed"\n')
    assert finish(engine)["result"] == "ok" and count(tmp_path) == 1


def test_condition_reads_the_facts_and_the_journal_of_the_round():
    found = scheme.parse("w", {"start": "a", "nodes": {"a": {"kind": "command", "run": ["true"]}}})
    entries = [{"step": "a", "result": "ok"}]
    assert interpret.condition(found, "visits('a') == 1", None, entries, None)
    assert not interpret.condition(found, "visits('a') == 1", None, [], None)


@pytest.mark.parametrize("word, extra", [("{nope}", ""), ("x={Branch}", ""), ("{env:HOME}", ""), ("{env:HOME}", 'env = ["PATH"]\n')])
def test_an_unknown_word_is_a_load_error_naming_the_node(tmp_path, word, extra):
    with pytest.raises(settings.SettingsError, match="nodes.run it run:"):
        load(tmp_path, ["echo", word], extra=extra)


def test_a_command_with_nothing_to_run_is_a_load_error(tmp_path):
    with pytest.raises(settings.SettingsError, match="nodes.run it run:"):
        load(tmp_path, [])


GIVEN = "s3cret-value-91"
PRINTS = "import os, sys\nprint(os.environ['API_TOKEN'], flush=True)\n"


def kept(tmp_path):
    """What the files of the runs hold."""
    return "".join(p.read_text() for p in (tmp_path / "checks").glob("*/*") if p.is_file())


@pytest.mark.parametrize("crash", [False, True])
def test_a_secret_variable_gone_at_recover_withholds_the_output(tmp_path, monkeypatch, crash):
    monkeypatch.setenv("API_TOKEN", GIVEN)
    world, engine = command(tmp_path, python(PRINTS), extra='env = ["API_TOKEN"]\n')
    real = engine.command.start_argv

    def start_then_die(*args):
        real(*args)
        raise Crash()

    if crash:
        monkeypatch.setattr(engine.command, "start_argv", start_then_die)
        with pytest.raises(Crash):
            run.step(engine, REF)
    else:
        run.step(engine, REF)
    engine.command = CommandCheck(state=tmp_path / "checks")        # a restarted daemon, without the variable
    wait_for(lambda: engine.command.poll(handles(engine)[0]) == "finished")
    monkeypatch.delenv("API_TOKEN")
    entry = finish(engine)
    assert entry["data"] == {"exit": 0, "tail": "***"}
    assert GIVEN not in json.dumps(journal(engine)) and GIVEN not in kept(tmp_path)


def test_a_lost_run_that_is_started_again_leaves_no_secret_on_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("API_TOKEN", GIVEN)
    code = PRINTS + COUNT + "\nimport signal\nif len(open('count').read()) == 1: os.kill(os.getppid(), signal.SIGKILL)"
    world, engine = command(tmp_path, python(code), extra='env = ["API_TOKEN"]\n')
    assert finish(engine)["result"] == "ok" and len(handles(engine)) == 2
    assert GIVEN not in kept(tmp_path)


@pytest.mark.parametrize("extra, other", [('env = ["API_TOKEN"]\n', ""),
                                          ('env = ["PLAIN"]\n', f'[agents.codex.env]\nOTHER = "{GIVEN}"\n')])
def test_a_stopped_run_leaves_no_secret_on_disk(tmp_path, monkeypatch, extra, other):
    monkeypatch.setenv("API_TOKEN", GIVEN)
    monkeypatch.setenv("PLAIN", GIVEN)
    name = extra.split('"')[1]
    code = f"import os, time\nprint(os.environ['{name}'], flush=True)\ntime.sleep(60)"
    world, engine = command(tmp_path, python(code), extra=extra, other=other)
    run.step(engine, REF)
    wait_for(lambda: GIVEN in kept(tmp_path))
    stopping = {"stopping": [{"step": NODE, "handle": handles(engine)[0]}]}
    wait_for(lambda: run.stop_handles(engine, journal(engine), stopping, True) == ["gone"])
    assert run.scrub_stopped(engine, journal(engine), stopping)
    assert GIVEN not in kept(tmp_path)
