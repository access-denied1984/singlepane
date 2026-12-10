"""Evaluating model rules: the four actions, roles, order, what a rule never opens, and that no matching rule is today."""
from datetime import datetime, timedelta, timezone

import pytest

from vataga import shipped
from vataga.accounts import endpoint
from vataga.accounts.usage import Credits, Window, Windows
from vataga.engine import choice_facts, model_rules, providers, settings
from vataga.engine.model_rules import Rule

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
ROLES = ("worker", "reviewer", "orchestrator", "triage", "fixer", "qa", "architect", "pr reviewer")


def windows(five, week, five_reset=2, week_reset=48):
    return Windows(Window(five, NOW + timedelta(hours=five_reset)), Window(week, NOW + timedelta(hours=week_reset)))


def under_deny(reading):
    return reading.under("deny")


def readers(**by_client):
    return {client: (reading if callable(reading) else (lambda *a, _r=reading, **k: _r)) for client, reading in by_client.items()}


def load(tmp_path, machine=""):
    (tmp_path / "engine.toml").write_text(machine)
    return settings.load(None, tmp_path / "machine.toml", shipped=shipped.DIR)


def rule(body, name="r"):
    return f"\n[model_rules.{name}]\n{body}\n"


def at(utc_hour):
    return NOW.replace(hour=utc_hour)


# --- the shipped roles under four reading sets, as today's code answered them -------------------------------------------------

def verdict(model, is_open, reason, reopens=None):
    return providers.Verdict(model, is_open, reason, reopens)


def utc(day, hour):
    return datetime(2026, 12, day, hour, 0, tzinfo=timezone.utc)


SPEND = Credits(ordinary_allowed=False, reached_type="primary", has_credits=True, spend_control_reached=True)

TODAY = {
    "open": (
        lambda: readers(claude=windows(10, 10), codex=windows(0, 0)),
        [verdict("claude:sonnet", True, "ok"), verdict("codex:terra", True, "ok")],
        providers.Pick("claude:sonnet"),
        ["  claude:sonnet  open  ok", "  codex:terra  open  ok", "worker: claude:sonnet"]),
    "first_closed": (
        lambda: readers(claude=windows(10, 95, week_reset=30), codex=windows(0, 0)),
        [verdict("claude:sonnet", False, "week at 95% (max 95%)", utc(5, 18)), verdict("codex:terra", True, "ok")],
        providers.Pick("codex:terra"),
        ["  claude:sonnet  closed  week at 95% (max 95%), reopens 2026-12-05 18:00 UTC", "  codex:terra  open  ok",
         "worker: codex:terra"]),
    "all_closed": (
        lambda: readers(claude=windows(90, 10, five_reset=3), codex=windows(10, 96, week_reset=30)),
        [verdict("claude:sonnet", False, "5h window at 90% (max 85%)", utc(4, 15)),
         verdict("codex:terra", False, "week at 96% (max 95%)", utc(5, 18))],
        providers.Wait(utc(4, 15), ("claude:sonnet: 5h window at 90% (max 85%)", "codex:terra: week at 96% (max 95%)")),
        ["  claude:sonnet  closed  5h window at 90% (max 85%), reopens 2026-12-04 15:00 UTC",
         "  codex:terra  closed  week at 96% (max 95%), reopens 2026-12-05 18:00 UTC", "worker: wait until 2026-12-04 15:00 UTC"]),
    "spend_control": (
        lambda: readers(claude=windows(10, 10), codex=Windows(Window(40, NOW + timedelta(hours=3)), Window(40, NOW + timedelta(hours=48)),
                                                              credits=SPEND)),
        [verdict("claude:sonnet", True, "ok"),
         verdict("codex:terra", False, "spend control reached, no paid credits may be drawn", utc(6, 12))],
        providers.Pick("claude:sonnet"),
        ["  claude:sonnet  open  ok",
         "  codex:terra  closed  spend control reached, no paid credits may be drawn, reopens 2026-12-06 12:00 UTC",
         "worker: claude:sonnet"]),
}

NON_MATCHING = rule('action = "replace"\nmodels = ["codex:terra"]\nwhen = "false"', "never") + \
    rule('action = "remove"\nmodels = ["claude:sonnet"]\nwhen = "hour > 30"', "off") + \
    rule('action = "prepend"\nmodels = ["codex:terra"]\nwhen = "has_reading(\'claude\') && used(\'claude\', \'week\') > 200"', "wrong")


@pytest.mark.parametrize("extra", ["", NON_MATCHING], ids=["no_rules", "non_matching_rules"])
@pytest.mark.parametrize("case", TODAY)
def test_no_rules_or_no_match_is_today(tmp_path, monkeypatch, case, extra):
    make, verdicts, result, lines = TODAY[case]
    loaded = load(tmp_path, extra)
    monkeypatch.setattr(providers, "now", lambda: NOW)
    for role in ROLES:
        assert providers.status(role, loaded, NOW, make()) == verdicts
        assert providers.choose(role, loaded, NOW, make()) == result
    printed = []
    providers.report(["worker"], loaded, printed.append, make())
    assert printed == lines


# --- the four actions ------------------------------------------------------------------------------------------------------------

def apply(action, models, current=("a:m", "b:m")):
    return model_rules.APPLY[action](Rule("r", "true", ("*",), action, tuple(models)), list(current), None)


def test_replace_prepend_append_remove():
    assert apply("replace", ["c:m"]) == ["c:m"]
    assert apply("prepend", ["c:m"]) == ["c:m", "a:m", "b:m"]
    assert apply("append", ["a:m"]) == ["b:m", "a:m"]
    assert apply("remove", ["a:m"]) == ["b:m"]
    assert apply("prepend", ["b:m"]) == ["b:m", "a:m"]


TWO = '[roles.worker]\nmodels = ["claude:sonnet", "codex:terra"]\n[roles.qa]\nmodels = ["claude:sonnet", "codex:terra"]\n'


def plan(loaded, role="worker", **kwargs):
    return providers.plan(role, loaded, NOW, **kwargs)


def test_rule_applies_to_named_roles_only(tmp_path):
    loaded = load(tmp_path, TWO + rule('action = "remove"\nmodels = ["claude:sonnet"]\nroles = ["qa"]'))
    assert plan(loaded, "qa").models == ["codex:terra"] and plan(loaded, "qa").matched == ("r",)
    assert plan(loaded, "worker").models == ["claude:sonnet", "codex:terra"] and plan(loaded, "worker").matched == ()


def test_star_roles(tmp_path):
    loaded = load(tmp_path, TWO + rule('action = "remove"\nmodels = ["claude:sonnet"]\nroles = ["*"]'))
    assert plan(loaded, "qa").models == plan(loaded, "worker").models == ["codex:terra"]


def test_rules_apply_in_order_and_chain(tmp_path):
    gone = load(tmp_path, TWO + rule('action = "prepend"\nmodels = ["codex:terra"]\norder = 1', "p")
                + rule('action = "remove"\nmodels = ["codex:terra"]\norder = 2', "q"))
    assert plan(gone).models == ["claude:sonnet"] and plan(gone).matched == ("p", "q")
    kept = load(tmp_path, TWO + rule('action = "prepend"\nmodels = ["codex:terra"]\norder = 2', "p")
                + rule('action = "remove"\nmodels = ["codex:terra"]\norder = 1', "q"))
    assert plan(kept).models == ["codex:terra", "claude:sonnet"]


# --- no action opens what a verdict closes -------------------------------------------------------------------------------------

LOCAL = '[providers.loc]\nkind = "local"\nurl = "http://127.0.0.1:1/v1"\ntimeout = 2\n'
API = '[providers.api]\nkind = "api_key"\nbudget = 10\nspent = 12\n'
ALLOW = '[providers.codex]\ncredits = "allow"\n'
OUT_OF_PLAN = Credits(ordinary_allowed=False, reached_type="primary", has_credits=True)


def codex(credits=None, week=10):
    five, wk = Window(10, NOW + timedelta(hours=3)), Window(week, NOW + timedelta(hours=48))
    return Windows(five, wk, credits=credits) if credits else Windows(five, wk).under("deny")


CLOSED = {
    "window_max": ("", "codex:terra", readers(claude=windows(0, 0), codex=codex(week=99)), "week at 99%"),
    "banned": ('[models]\nbanned = ["codex:terra"]\n', "codex:terra", readers(claude=windows(0, 0), codex=codex()), "banned"),
    "local_down": (LOCAL, "loc:m", readers(claude=windows(0, 0), codex=codex(), local=endpoint.Reading(False, "refused")), "refused"),
    "api_over_budget": (API, "api:m", readers(claude=windows(0, 0), codex=codex()), "spend 12 reached the budget 10"),
    "spend_control": (ALLOW, "codex:terra", readers(claude=windows(0, 0), codex=codex(SPEND)), "spend control"),
    "credits_denied": ("", "codex:terra", readers(claude=windows(0, 0), codex=codex(OUT_OF_PLAN)), "credits not allowed"),
}


@pytest.mark.parametrize("action", ["replace", "prepend", "append", "remove"])
@pytest.mark.parametrize("case", CLOSED)
def test_actions_never_open_what_the_verdict_closes(tmp_path, action, case):
    extra, closed, reading, reason = CLOSED[case]
    start = {"replace": ["claude:sonnet"], "prepend": ["claude:sonnet"], "append": [closed], "remove": ["claude:sonnet", closed]}[action]
    models = {"replace": [closed, "claude:sonnet"], "prepend": [closed], "append": ["claude:sonnet"], "remove": ["claude:sonnet"]}[action]
    role = "[roles.worker]\nmodels = [" + ", ".join(f'"{m}"' for m in start) + "]\n"
    loaded = load(tmp_path, extra + role + rule(f'action = "{action}"\nmodels = [' + ", ".join(f'"{m}"' for m in models) + "]"))
    listed = plan(loaded).models
    assert closed in listed
    if action != "append":
        assert listed[0] == closed
    verdicts = {v.model: v for v in providers.status("worker", loaded, NOW, reading)}
    assert not verdicts[closed].open and reason in verdicts[closed].reason
    assert getattr(providers.choose("worker", loaded, NOW, reading), "model", None) != closed


# --- unread providers, an emptied list, the pick ------------------------------------------------------------------------------

def test_unrecorded_provider_rule_does_not_match(tmp_path):
    loaded = load(tmp_path, TWO + rule('action = "remove"\nmodels = ["claude:sonnet"]\nwhen = "used(\'claude\', \'week\') >= 80"'))
    edited = plan(loaded)
    assert edited.models == ["claude:sonnet", "codex:terra"] and edited.matched == ()
    assert edited.notes == ("r: not evaluated: no reading for claude",)


def test_a_recorded_provider_rule_matches(tmp_path):
    state = tmp_path / "state"
    providers.record_reading(state, "claude", windows(10, 90), NOW)
    loaded = load(tmp_path, TWO + rule('action = "remove"\nmodels = ["claude:sonnet"]\nwhen = "used(\'claude\', \'week\') >= 80"'))
    edited = plan(loaded, state=state)
    assert edited.models == ["codex:terra"] and edited.matched == ("r",) and edited.notes == ()


def test_emptied_list_waits(tmp_path):
    loaded = load(tmp_path, TWO + rule('action = "remove"\nmodels = ["claude:sonnet", "codex:terra"]', "empty"))
    result = providers.choose("worker", loaded, NOW, readers(claude=windows(0, 0), codex=windows(0, 0)))
    assert isinstance(result, providers.Wait) and result.until is None
    assert any("empty" in reason for reason in result.reasons)
    assert providers.status("worker", loaded, NOW, readers(claude=windows(0, 0), codex=windows(0, 0))) == []


def test_pick_names_matched_rules(tmp_path):
    loaded = load(tmp_path, TWO + rule('action = "prepend"\nmodels = ["codex:terra"]\nwhen = "hour >= 0"', "first"))
    pick = providers.choose("worker", loaded, NOW, readers(claude=windows(0, 0), codex=windows(0, 0)))
    assert pick == providers.Pick("codex:terra", rules=("first",))


def test_choose_without_a_state_sees_no_record(tmp_path):
    loaded = load(tmp_path, TWO + rule('action = "remove"\nmodels = ["claude:sonnet"]\nwhen = "has_reading(\'claude\')"'))
    pick = providers.choose("worker", loaded, NOW, readers(claude=windows(0, 0), codex=windows(0, 0)))
    assert pick == providers.Pick("claude:sonnet")


def test_a_reader_is_never_run_by_a_rule(tmp_path):
    def forbidden(*args):
        raise AssertionError("a rule ran a reader")
    loaded = load(tmp_path, '[roles.worker]\nmodels = ["claude:sonnet"]\n'
                  + rule('action = "remove"\nmodels = ["claude:sonnet"]\nwhen = "used(\'codex\', \'week\') > 1"'))
    assert plan(loaded).models == ["claude:sonnet"]
    assert providers.choose("worker", loaded, NOW, readers(claude=windows(0, 0), codex=forbidden)).model == "claude:sonnet"
