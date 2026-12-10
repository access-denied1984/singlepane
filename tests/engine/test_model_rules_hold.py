"""Holding a matched rule: a rule with `hold` stays matched after its condition falls, from the start that committed it."""
from datetime import datetime, timedelta, timezone

import pytest

from vataga.engine import model_rules, providers, run, settings, settings_view
from vataga.engine.journal import Journal

from tests.engine.test_model_rules_apply import load, rule
from tests.engine.test_run import LOADED, NUMBER, REPOSITORY, SCRIPT, build, drive, journal
from tests.engine.test_settings_view import store

T0 = datetime(2026, 12, 4, 11, 59, tzinfo=timezone.utc)       # `hour == 11` is true now, false a minute later
RULE = rule('when = "hour == 11"\naction = "prepend"\nmodels = ["codex:terra"]\nhold = 300')


def at(seconds):
    return T0 + timedelta(seconds=seconds)


def held(tmp_path, extra=RULE):
    return load(tmp_path, extra), tmp_path / "state"


def commit(loaded, state, now_, role="worker"):
    edited = providers.plan(role, loaded, now_, state)
    model_rules.commit_holds(state, role, edited.commits, now_)
    return edited


def file(state):
    path = state / "model_rules.json"
    return path.read_bytes() if path.exists() else None


def test_hold_keeps_a_rule_matched_after_its_condition_falls(tmp_path):
    loaded, state = held(tmp_path)
    first = commit(loaded, state, at(0))
    assert first.matched == ("r",) and [name for name, _ in first.commits] == ["r"]
    assert providers.plan("worker", loaded, at(60), state).matched == ("r",)
    assert providers.plan("worker", loaded, at(299), state).matched == ("r",)
    assert providers.plan("worker", loaded, at(301), state).matched == ()


def test_hold_is_not_extended_by_a_later_true(tmp_path):
    loaded, state = held(tmp_path, rule('when = "hour >= 11"\naction = "prepend"\nmodels = ["codex:terra"]\nhold = 300'))
    commit(loaded, state, at(0))
    later = providers.plan("worker", loaded, at(200), state)
    assert later.matched == ("r",) and later.commits == ()
    after = providers.plan("worker", loaded, at(301), state)          # true by its own condition; the old hold is over
    assert after.matched == ("r",) and [name for name, _ in after.commits] == ["r"]


def test_hold_survives_a_restart(tmp_path):
    loaded, state = held(tmp_path)
    commit(loaded, state, at(0))
    again = load(tmp_path, RULE)          # a new process reads the same file
    assert providers.plan("worker", again, at(100), state).matched == ("r",)


def test_changing_the_rule_text_clears_the_hold(tmp_path):
    loaded, state = held(tmp_path)
    commit(loaded, state, at(0))
    changed = load(tmp_path, rule('when = "hour == 11"\naction = "append"\nmodels = ["codex:terra"]\nhold = 300'))
    assert providers.plan("worker", changed, at(60), state).matched == ()


def test_a_preview_never_writes_the_hold(tmp_path, monkeypatch):
    loaded, state = held(tmp_path)
    commit(loaded, state, at(0))
    before = file(state)
    providers.plan("worker", loaded, at(400), state)          # true now? no: expired and false
    providers.plan("worker", loaded, at(0), state)
    printed = []
    monkeypatch.setattr(providers, "now", lambda: at(0))
    providers.report(["worker"], loaded, printed.append, state=state)
    (tmp_path / "engine.toml").write_text(RULE)
    store(state)
    settings_view.view(tmp_path / "machine.toml", None, "local", at(0), state=state)
    assert file(state) == before


def test_previews_show_an_active_hold(tmp_path, monkeypatch):
    loaded, state = held(tmp_path)
    commit(loaded, state, at(0))
    before = file(state)
    monkeypatch.setattr(providers, "now", lambda: at(60))
    printed = []
    providers.report(["worker"], loaded, printed.append, state=state)
    assert "rules: r" in printed
    store(state)
    found = settings_view.view(tmp_path / "machine.toml", None, "local", at(60), state=state)
    worker = next(entry for entry in found["roles"] if entry["name"] == "worker")
    assert worker["rules"] == ["r"] and worker["picks"] == "codex:terra"
    assert file(state) == before


def test_hold_zero_writes_nothing(tmp_path):
    loaded, state = held(tmp_path, rule('when = "hour == 11"\naction = "prepend"\nmodels = ["codex:terra"]'))
    edited = commit(loaded, state, at(0))
    assert edited.matched == ("r",) and edited.commits == () and file(state) is None


def test_hold_is_per_rule_and_role(tmp_path):
    loaded, state = held(tmp_path)
    commit(loaded, state, at(0), "worker")
    assert providers.plan("worker", loaded, at(60), state).matched == ("r",)
    assert providers.plan("reviewer", loaded, at(60), state).matched == ()
    other = load(tmp_path, RULE + rule('when = "hour == 11"\naction = "append"\nmodels = ["codex:terra"]\nhold = 300', "s"))
    assert providers.plan("worker", other, at(60), state).matched == ("r",)


def test_a_malformed_file_is_no_hold(tmp_path):
    loaded, state = held(tmp_path)
    state.mkdir()
    (state / "model_rules.json").write_text("{nope")
    assert providers.plan("worker", loaded, at(60), state).matched == ()
    (state / "model_rules.json").write_text("[1]")
    assert providers.plan("worker", loaded, at(0), state).matched == ("r",)
    commit(loaded, state, at(0))
    assert providers.plan("worker", loaded, at(60), state).matched == ("r",)


def test_commit_is_atomic_in_the_folder(tmp_path, monkeypatch):
    loaded, state = held(tmp_path)
    replaced = []
    real = model_rules.os.replace
    monkeypatch.setattr(model_rules.os, "replace", lambda a, b: (replaced.append((a, b)), real(a, b)))
    commit(loaded, state, at(0))
    (source, target), = replaced
    assert source != target and source.rsplit("/", 1)[0] == str(state) and not [p for p in state.iterdir() if p.name != "model_rules.json"]


# --- the start in run.py -------------------------------------------------------------------------------------------------------

def hold_pick(role, loaded, now):
    return providers.Pick("claude:sonnet", ("r",), (("r", "text"),))


def test_a_started_entry_commits_the_hold(tmp_path):
    world, agent, engine = build(tmp_path, SCRIPT, choose=hold_pick)
    drive(engine, 5)
    assert any(e.get("runs") == "agent" for e in journal(tmp_path).read())
    assert b'"r|worker"' in file(tmp_path / "state")


def test_no_start_paths_leave_the_hold_unwritten(tmp_path, monkeypatch):
    def refuse(error):
        def raiser(*args, **kwargs):
            raise error
        return raiser

    class Refusing:
        NONE = "none"

        def refusal(self, ctx, selection):
            return ["no"]

    cases = {"inputs": ("role_prompt", refuse(run.inputs.InputUnavailable("cannot be read"))),
             "live": ("live_check_env", refuse(run.LiveCheckError("live_check.env.x: cannot read"))),
             "refused": None}
    for name, patch in cases.items():
        with monkeypatch.context() as m:
            if patch:
                m.setattr(run, patch[0], patch[1])
            else:
                m.setattr(run, "check_selection", lambda ctx, role, folder: object())
                m.setattr(run, "role_check", lambda ctx, role: Refusing())
            folder = tmp_path / name
            world, agent, engine = build(folder, SCRIPT, choose=hold_pick)
            drive(engine, 5)
            assert not any(e.get("runs") == "agent" for e in journal(folder).read()), name
            assert file(folder / "state") is None, name


def test_settings_refuse_a_negative_hold(tmp_path):
    with pytest.raises(settings.SettingsError, match="hold"):
        load(tmp_path, rule('action = "remove"\nmodels = ["codex:terra"]\nhold = -1'))
