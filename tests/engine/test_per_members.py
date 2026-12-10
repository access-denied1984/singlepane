"""The fact and `per` kind `members`: a result counts only for the set of the epic's members it was given for (works_on.py, per.py, run.py)."""
from vataga import shipped
from dataclasses import replace

from vataga.engine import interpret, settings, works_on
from vataga.engine.decisions import Step, Wait
from vataga.engine.scheme import parse
from vataga.engine.scheme_flow import SchemeFlow
from tests.engine import test_run as base
from tests.engine.test_epic_workflow import EpicHarness, WideTracker, remote  # noqa: F401  (fixture)
from tests.engine.test_git_adapter import commit, run as sh, world  # noqa: F401  (fixture)
from tests.engine.test_scheme_check_semantic import NODE, at, run as check, table


def scheme(per=("members",)):
    return parse("epic", {"start": "reviewer", "nodes": {
        "reviewer": {"kind": "role", "role": "reviewer", "passes": ["go"], "per": list(per), "next": "close"},
        "close": {"kind": "ask", "options": ["yes"], "passes": ["yes"], "per": list(per), "next": "done"},
        "done": {"kind": "end"}}})


def read(h):
    return works_on.epic_facts(h.engine, h.epic_ref, [])


def after_pass(h):
    """The decision once the role has passed on the members as they are now, as a function of the facts read later."""
    entry = {"step": "reviewer", "result": "go", "head": None, "per": {"members": read(h).members_set}, "source": "role"}
    return lambda: interpret.decide(scheme(), read(h), [entry], None)[0]


def test_same_set_fresh(remote):
    decide = after_pass(remote)
    assert read(remote).members_set == "11:open,12:open,13:open"
    assert decide() == Wait("close")


def test_added_member_stale(remote):
    decide = after_pass(remote)
    remote.add_member(14)
    assert decide() == Step("reviewer")


def test_added_and_closed_member_changes_set(remote):
    decide, before = after_pass(remote), read(remote)
    remote.add_member(14)
    remote.w.states[14] = "closed"
    now = read(remote)
    assert now.members_open == before.members_open
    assert now.members_set == "11:open,12:open,13:open,14:closed"
    assert decide() == Step("reviewer")
    assert works_on.epic_fingerprint(now) != works_on.epic_fingerprint(before)       # the daemon sees it


def test_reopened_member_stale(remote):
    remote.w.states[12] = "closed"
    decide = after_pass(remote)
    remote.w.states[12] = "open"
    assert decide() == Step("reviewer")


def test_order_of_read_irrelevant(remote):
    remote.add_member(9)
    remote.w.states[20] = "open"
    before = read(remote).members_set
    remote.w.epic_of = dict(reversed(list(remote.w.epic_of.items())))
    assert read(remote).members_set == before == "9:open,11:open,12:open,13:open"       # by number, not by text


def test_scheme_with_per_members_passes_check():
    t = table()
    t["nodes"]["review"]["per"] = ["members"]
    assert not at(check(t), NODE + "review", "per")


def start_role(h, per, role_result="go"):
    """The epic with its members in its branch and the role of `scheme(per)` started and still running."""
    h.all_members()
    h.euntil(("open PR", "ok"))
    agent = base.Agent(base.World(h.tmp), {"reviewer": [(role_result, {})] * 2}, running=1)
    h.engine = replace(h.engine, agent=agent, workflow=SchemeFlow(scheme(per), None, False))
    assert h.estep()[1].result == "started"
    return agent


def restart(h):
    """A new daemon: nothing is kept but the state folder and the agent's own processes."""
    h.engine = replace(h.engine, loaded=settings.load("demo", h.tmp / "machine.toml", shipped=shipped.DIR), tracker=WideTracker(h.w),
                       workflow=SchemeFlow(h.engine.workflow.scheme, None, False))


def settled(h):
    for _ in range(3):
        outcome = h.estep()[1]
        if outcome.result == "go":
            return next(e for e in reversed(h.entries()) if e.get("step") == "reviewer")
    raise AssertionError("the role never settled")


def test_member_added_and_closed_during_role_is_stale(remote):
    agent = start_role(remote, ("members",))
    at_start = read(remote).members_set
    remote.add_member(14)
    remote.w.states[14] = "closed"
    restart(remote)
    assert settled(remote)["per"] == {"members": at_start}
    outcome = remote.estep()[1]
    assert outcome.decision == Step("reviewer") and outcome.result == "started"       # the role again: the close gate is not reached
    assert [s["role"] for s in agent.started] == ["reviewer", "reviewer"]
    assert not any(e.get("asked") == "close" for e in remote.entries())


def test_a_set_unchanged_during_the_role_reaches_the_close_gate(remote):
    start_role(remote, ("members",))
    restart(remote)
    settled(remote)
    assert remote.e() == ("close", None)


def test_a_commit_the_role_moved_is_recorded_as_it_left_it(remote):
    """The local commit is what a role makes: bound at its start, a role under `per` commit would run for ever."""
    agent = start_role(remote, ("commit", "members"))
    folder = agent.started[0]["folder"]
    before = sh(folder, "rev-parse", "HEAD")
    commit(folder, "qa.txt", "qa\n")
    remote.estep()
    remote.estep()
    entry = next(e for e in reversed(remote.entries()) if e.get("step") == "reviewer")
    assert entry["per"]["commit"] == sh(folder, "rev-parse", "HEAD") != before


def test_head_per_unchanged_for_tasks(tmp_path):
    flow = SchemeFlow(parse("task", {"start": "reviewer", "nodes": {
        "reviewer": {"kind": "role", "role": "reviewer", "passes": ["go"], "per": ["head"], "next": "done"}, "done": {"kind": "end"}}}), None, False)
    world_, agent, engine = base.build(tmp_path, {"reviewer": [("go", {})]}, workflow=flow)
    world_.remote[world_.branch] = "h1"
    base.engine_step(engine)
    started = next(e for e in base.journal(tmp_path).read() if e.get("handle"))
    assert started["head"] == "h1" and "per" not in started
    world_.remote[world_.branch] = "h2"
    base.engine_step(engine)
    entry = next(e for e in base.journal(tmp_path).read() if e.get("step") == "reviewer")
    assert entry["head"] == "h1" and "per" not in entry
