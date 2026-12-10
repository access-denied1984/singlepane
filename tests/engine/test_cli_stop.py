"""`engine stop <reference>` and `engine stop --all`: through the daemon's local listener, else `inbox.stop_task` on the state."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from vataga import cli, shipped
from vataga.engine import api, daemon, refs, settings
from vataga.engine.journal import Journal

LOADED = settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR)
RUNNING = [{"started": "worker", "handle": "h1", "runs": "agent", "source": "engine"}]
ROOT = Path(__file__).resolve().parents[2]


def world(tmp_path, journals):
    """An engine of repository `a/b` whose tasks hold the given entries: `{number: entries}`."""
    engine = SimpleNamespace(repository="a/b", state=tmp_path, loaded=LOADED, workflow=None)
    for number, entries in journals.items():
        for entry in entries:
            Journal("a/b", str(number), tmp_path).append(entry)
    return engine


def use(monkeypatch, engine, running):
    monkeypatch.setattr(cli, "engine_of", lambda args: (engine, refs.parse(LOADED, args.reference)))
    monkeypatch.setattr(cli, "engines_of", lambda args: (LOADED, engine.state, {"a/b": engine}))
    monkeypatch.setattr(daemon, "running", lambda state: running)
    asked = []
    monkeypatch.setattr(api, "ask_local", lambda loaded, path, body: asked.append((path, body)) or {"ok": True})
    return asked


def last(tmp_path, number):
    return Journal("a/b", str(number), tmp_path).read()[-1]


def test_stop_one_through_daemon(tmp_path, monkeypatch, capsys):
    engine = world(tmp_path, {3: RUNNING})
    asked = use(monkeypatch, engine, True)
    assert cli.run(["engine", "stop", "a/b#3"]) == 0
    assert asked == [("/api/task/stop", {"ref": "a/b#3"})]
    assert capsys.readouterr().out.splitlines() == ["stopped a/b#3"]
    assert "stopping" not in last(tmp_path, 3)       # the daemon records it, not the command


def test_stop_without_daemon_uses_state(tmp_path, monkeypatch, capsys):
    engine = world(tmp_path, {3: RUNNING})
    asked = use(monkeypatch, engine, False)
    assert cli.run(["engine", "stop", "a/b#3"]) == 0
    assert asked == [] and last(tmp_path, 3)["stopping"] == [{"step": "worker", "handle": "h1"}]
    assert capsys.readouterr().out.splitlines() == ["stopped a/b#3"]


def test_stop_all_stops_every_running(tmp_path, monkeypatch, capsys):
    engine = world(tmp_path, {1: RUNNING, 2: [{"step": "worker", "result": "done"}], 3: RUNNING,
                              4: [*RUNNING, {"stopping": [{"step": "worker", "handle": "h1"}], "source": "owner"}]})
    use(monkeypatch, engine, False)
    assert cli.run(["engine", "stop", "--all"]) == 0
    assert capsys.readouterr().out.splitlines() == ["stopped a/b#1", "stopped a/b#3"]
    assert "stopping" in last(tmp_path, 1) and "stopping" in last(tmp_path, 3) and last(tmp_path, 2)["result"] == "done"


def test_stop_all_through_daemon_posts_each(tmp_path, monkeypatch, capsys):
    engine = world(tmp_path, {1: RUNNING, 3: RUNNING})
    asked = use(monkeypatch, engine, True)
    assert cli.run(["engine", "stop", "--all"]) == 0
    assert [body["ref"] for _, body in asked] == ["a/b#1", "a/b#3"]


def test_refusal_exit_1_names_ref(tmp_path, monkeypatch, capsys):
    engine = world(tmp_path, {3: [*RUNNING, {"step": "worker", "result": "done"}, {"ended": "done", "again": ""}]})
    use(monkeypatch, engine, False)
    assert cli.run(["engine", "stop", "a/b#3"]) == 1
    out = capsys.readouterr()
    assert out.out == "" and "a/b#3" in out.err and "no running round" in out.err


def test_refusal_through_daemon_exit_1_names_ref(tmp_path, monkeypatch, capsys):
    engine = world(tmp_path, {3: RUNNING})
    use(monkeypatch, engine, True)

    def refuse(loaded, path, body):
        raise api.LocalRefused("already stopping")
    monkeypatch.setattr(api, "ask_local", refuse)
    assert cli.run(["engine", "stop", "a/b#3"]) == 1
    assert "a/b#3" in capsys.readouterr().err


def test_a_reference_and_all_together_are_refused(tmp_path, monkeypatch, capsys):
    engine = world(tmp_path, {3: RUNNING})
    use(monkeypatch, engine, False)
    assert cli.run(["engine", "stop"]) == 2
    assert cli.run(["engine", "stop", "a/b#3", "--all"]) == 2


def test_help_lists_stop():
    entry = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from vataga.cli import main; sys.exit(main())"
    done = subprocess.run([sys.executable, "-I", "-c", entry, "engine", "--help"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "stop" in done.stdout
    sub = subprocess.run([sys.executable, "-I", "-c", entry, "engine", "stop", "--help"], capture_output=True, text=True, timeout=60)
    assert sub.returncode == 0 and "--all" in sub.stdout


def test_unanswering_daemon_falls_back_to_state_for_each(tmp_path, monkeypatch, capsys):
    engine = world(tmp_path, {1: RUNNING, 3: RUNNING})
    use(monkeypatch, engine, True)

    def silent(loaded, path, body=None):
        raise OSError("connection refused")
    monkeypatch.setattr(api, "ask_local", silent)
    assert cli.run(["engine", "stop", "--all"]) == 0
    assert capsys.readouterr().out.splitlines() == ["stopped a/b#1", "stopped a/b#3"]
    assert "stopping" in last(tmp_path, 1) and "stopping" in last(tmp_path, 3)
