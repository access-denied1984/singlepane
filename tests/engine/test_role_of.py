"""`entries.role_of` / `token_of`, and the readers that moved to them (inbox, run, report)."""
from datetime import timedelta, timezone

from singlepane.engine import entries, inbox, report, run
from tests.engine.test_scheme_roles import renamed, until
from tests.engine.test_scheme_run import PROBE, REF, journal, probe

ROLES = ["worker", "reviewer"]
TZ = timezone(timedelta(hours=1))
AT = "2026-12-02T10:00:00+00:00"


def test_role_of_reads_the_key_then_the_legacy_step():
    assert entries.role_of({"step": "review a", "role": "reviewer"}, ROLES) == "reviewer"
    assert entries.role_of({"step": "worker"}, ROLES) == "worker"
    assert entries.role_of({"started": "reviewer", "handle": "h"}, ROLES) == "reviewer"
    assert entries.role_of({"step": "checks"}, ROLES) is None
    assert entries.role_of({"asked": "x"}, ROLES) is None
    assert entries.token_of({}) == "" and entries.token_of({"token": "f/e"}) == "f/e" and entries.token_of({"token": 3}) == ""


def test_history_since_the_role_last_ran_counts_every_node_of_that_role():
    log = [{"step": "review a", "role": "reviewer", "result": "no_go", "source": "role", "data": {"n": 1}},
           {"step": "fix", "result": "done", "data": {"k": 1}},
           {"step": "review b", "role": "reviewer", "result": "go", "source": "role"},
           {"step": "checks", "result": "failed", "data": {"tail": "x"}}]
    seen = run.history(log, "reviewer")
    assert "checks: failed" in seen and "fix:" not in seen and "review a" not in seen


def test_last_output_and_chat_target_find_a_role_entry_whose_node_has_another_id(tmp_path, monkeypatch):
    world, agent, engine = probe(tmp_path, renamed("worker", "build"))
    until(engine, lambda e: e.get("started") == "reviewer" and "handle" in e)
    result = next(e for e in journal(engine) if e.get("step") == "build")
    assert result["role"] == "worker"
    assert inbox.last_output(engine, journal(engine)).startswith("build: done ")
    log = [{"started": "build", "role": "worker", "model": "claude:m", "folder": "/f", "handle": "h"},
           {**result, "session": "s1"}]
    monkeypatch.setattr(inbox, "journal_of", lambda engine, ref: type("J", (), {"read": lambda self: log})())
    assert inbox.chat_target(engine, REF) == ("claude:m", "s1", "/f")


def test_report_rounds_count_handles_per_role():
    log = [{"at": AT, "started": "review a", "role": "reviewer", "handle": "h1", "model": "m"},
           {"at": AT, "started": "review b", "role": "reviewer", "handle": "h2", "model": "m"},
           {"at": AT, "started": "worker", "handle": "h3", "model": "m"},
           {"at": AT, "started": "checks", "handle": "h4"}]
    found = report.week({"a/b#1": log}, "2026-W49", TZ, roles=ROLES)
    assert found["rounds"] == {"reviewer": 2, "worker": 1}


def test_entries_carry_the_token_of_their_context(tmp_path, monkeypatch):
    assert not any("token" in e for e in probe_main(tmp_path / "main"))     # the main token writes none
    original = run.run_step

    def with_token(ctx, step):
        ctx.token = "fork/a"
        return original(ctx, step)
    monkeypatch.setattr(run, "run_step", with_token)
    world, agent, engine = probe(tmp_path, PROBE)
    until(engine, lambda e: e.get("step") == "worker")
    mine = [e for e in journal(engine) if e.get("source") == "engine" and ("started" in e or "step" in e)]
    assert mine and all(e.get("token") == "fork/a" for e in mine)

    assert any(e.get("step") == "worker" and e.get("token") == "fork/a" for e in journal(engine))


def probe_main(tmp_path):
    """The journal of a run whose decisions all belong to the main token: no entry names a token."""
    tmp_path.mkdir()
    world, agent, engine = probe(tmp_path, PROBE)
    until(engine, lambda e: e.get("step") == "worker")
    return journal(engine)


def test_a_command_start_carries_the_token_of_its_context(tmp_path, monkeypatch):
    from singlepane.engine import command_node
    from tests.engine import test_command_node as cn
    real = command_node.run

    def tokened(ctx, node):
        ctx.token = "fork/a"
        return real(ctx, node)
    monkeypatch.setattr(command_node, "run", tokened)
    world, engine = cn.command(tmp_path, cn.python("print(1)"))
    run.step(engine, cn.REF)
    starts = [e for e in cn.journal(engine) if e.get("started") == cn.NODE and e.get("runs") == "command"]
    assert starts and all(e.get("token") == "fork/a" for e in starts)
