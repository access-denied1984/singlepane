"""The interpreter's limits, return edges and interrupts (singlepane/engine/interpret.py, replay.py, journal_facts.py)."""
from singlepane.engine import journal_facts  # noqa: F401  (registers the facts)
from singlepane.engine.decisions import Ask, End, Step, Wait
from singlepane.engine.interpret import decide
from singlepane.engine.ports import Facts, Task
from singlepane.engine.replay import replay, retry_target
from singlepane.engine.scheme import parse


class FakeLive:
    ROUNDS = {"reviewer": 3, "worker": 2}

    def passes(self, role):
        return frozenset({"worker": ["ok"], "reviewer": ["go"]}.get(role, ()))

    def rounds(self, role):
        return self.ROUNDS.get(role)

    def setting(self, key):
        return None

    def setting_known(self, key):
        return False


LIVE = FakeLive()


def facts(**kw):
    base = dict(task=Task(1, "a task", "open", None), head="h1", base="master", pr=None, checks="none", closed=False)
    return Facts(**{**base, **kw})


def scheme(interruptible=False, no_go=None, **over):
    t = {
        "start": "take",
        "nodes": {
            "take": {"kind": "action", "do": "take", "passes": ["ok"], "next": "merge base"},
            "merge base": {"kind": "action", "do": "merge base", "passes": ["ok"], "next": "worker"},
            "worker": {"kind": "role", "role": "worker", "next": "review", "on_limit": "worker limit"},
            "review": {"kind": "role", "role": "reviewer", "next": "checks", "on_limit": "review limit"},
            "checks": {"kind": "wait", "until": "checks == 'passed'", "interruptible": interruptible, "next": "done"},
            "review limit": {"kind": "ask", "options": ["one more round", "stop"]},
            "worker limit": {"kind": "ask", "options": ["one more round", "stop"]},
            "conflict limit": {"kind": "ask", "options": ["one more round", "stop"], "resets": ["conflict"]},
            "blocked": {"kind": "wait", "until": "false"},
            "closed": {"kind": "end", "reason": "task closed"},
            "done": {"kind": "end", "reason": "done"},
        },
        "edges": {
            "no_go": {"from": "review", "to": "worker", "when": "result == 'no_go'", "order": 1, "return": True, **(no_go or {})},
            "more_review": {"from": "review limit", "to": "worker", "when": "result == 'one more round'", "order": 1},
            "more_worker": {"from": "worker limit", "to": "worker", "when": "result == 'one more round'", "order": 1},
            "more_conflict": {"from": "conflict limit", "to": "merge base", "when": "result == 'one more round'", "order": 1},
            "stop_review": {"from": "review limit", "to": "done", "when": "result == 'stop'", "order": 2},
            "stop_worker": {"from": "worker limit", "to": "done", "when": "result == 'stop'", "order": 2},
            "stop_conflict": {"from": "conflict limit", "to": "done", "when": "result == 'stop'", "order": 2},
        },
        "interrupts": {
            "closed": {"phase": "first", "when": "closed", "to": "closed"},
            "conflict_limit": {"phase": "before", "when": "conflict && fired('conflict') >= 5", "to": "conflict limit", "order": 1},
            "conflict": {"phase": "before", "when": "conflict", "to": "worker", "order": 2, "return": True,
                         "after_abort": "merge base", "reset_on": {"node": "merge base", "result": "ok", "clean": True}},
            "blocked": {"phase": "before", "when": "blocked_reason != '' && !begun", "to": "blocked", "order": 0},
            "late_conflict": {"phase": "after", "when": "base_ahead > 0", "to": "worker", "order": 3, "return": True},
        },
    }
    t.update(over)
    return parse("task", t)


def e(step, result, **more):
    return {"step": step, "result": result, **more}


ABORT = {"aborted": "merge base"}
EXCURSION = e("worker", "ok", via="conflict")
CONFLICT = [ABORT, EXCURSION]
EARLY = [e("take", "ok"), e("merge base", "ok"), e("worker", "ok")]
NO_GO = [e("review", "no_go"), e("worker", "ok")]


def go(entries, f=None, s=None):
    return decide(s or scheme(), f or facts(), entries, LIVE)


def r(entries, s=None):
    return replay(s or scheme(), entries, LIVE)


def test_the_third_no_go_asks_the_limit_question():
    assert go(EARLY + NO_GO + [e("review", "no_go")]) == [Step("worker")]       # two no-go: the third round is the reviewer's
    assert go(EARLY + NO_GO + NO_GO + [e("review", "no_go")]) == [Ask("review limit", {"one more round": "", "stop": ""})]


def test_the_answer_one_more_round_zeroes_the_count():
    journal = EARLY + NO_GO + NO_GO + [e("review", "no_go"), e("review limit", "one more round", source="owner")]
    assert r(journal).visits("review") == 0
    assert go(journal) == [Step("worker")]
    assert go(journal + [e("worker", "ok"), e("review", "no_go")]) == [Step("worker")]       # one visit again, no limit


def test_a_return_edge_with_limit_of_counts_the_other_node():
    journal = EARLY + [e("review", "no_go"), e("worker", "ok"), e("review", "no_go")]
    assert go(journal) == [Step("worker")]       # review visited twice, its limit is three
    s = scheme(no_go={"limit_of": "worker"})
    assert go(journal, None, s) == [Ask("worker limit", {"one more round": "", "stop": ""})]       # worker visited twice, its limit is two


def test_an_excursion_is_no_round():
    journal = EARLY + [e("worker", "ok", via="conflict"), e("worker", "ok", via="conflict")]
    assert r(journal).visits("worker") == 1
    assert r(journal).fired("conflict") == 2
    assert [v.node for v in r(journal).path] == ["take", "merge base", "worker"]


def test_conflict_fires_a_worker_excursion_and_returns():
    journal = [e("take", "ok"), ABORT]
    assert go(journal, facts(conflict=True)) == [Step("worker", via="conflict")]
    assert go(journal + [EXCURSION], facts(conflict=False)) == [Step("merge base")]


def test_the_fifth_conflict_asks_the_conflict_limit():
    journal = [e("take", "ok")] + CONFLICT * 4
    assert r(journal).fired("conflict") == 4
    assert go(journal, facts(conflict=True)) == [Step("worker", via="conflict")]
    journal += CONFLICT
    assert r(journal).fired("conflict") == 5
    assert go(journal, facts(conflict=True)) == [Ask("conflict limit", {"one more round": "", "stop": ""})]
    answered = journal + [e("conflict limit", "one more round", source="owner")]
    assert r(answered).fired("conflict") == 0
    assert go(answered, facts(conflict=True)) == [Step("worker", via="conflict")]


def test_a_clean_merge_base_resets_the_conflict_count():
    journal = [e("take", "ok")] + CONFLICT * 2
    assert r(journal + [e("merge base", "ok")]).fired("conflict") == 2       # the merge that resolved a conflict is no clean one
    assert r(journal + [e("merge base", "ok"), e("merge base", "ok")]).fired("conflict") == 0
    assert r(journal + [e("merge base", "ok"), e("merge base", "failed")]).fired("conflict") == 2


def test_a_legacy_role_entry_after_an_aborted_merge_base_is_an_excursion():
    journal = [e("take", "ok"), ABORT, e("worker", "ok")]
    assert r(journal).fired("conflict") == 1
    assert r(journal).visits("worker") == 0
    assert r(journal).path_nodes() == ["take"]
    assert r([e("take", "ok"), ABORT, e("take", "ok"), e("worker", "ok")]).fired("conflict") == 0       # a result between
    assert r([e("take", "ok"), {"aborted": "other"}, e("worker", "ok")]).fired("conflict") == 0


def test_closed_wins_before_a_question():
    journal = EARLY + [e("review", "weird")]
    assert go(journal) == [Ask("review", {})]
    assert go(journal, facts(closed=True)) == [End("task closed")]


def test_a_holding_wait_blocks_the_after_interrupts_unless_interruptible():
    journal = EARLY + [e("review", "go")]
    waiting = facts(checks="pending", base_ahead=2)
    assert go(journal, waiting) == [Wait("checks")]
    assert go(journal, waiting, scheme(interruptible=True)) == [Step("worker", via="late_conflict")]
    assert go(journal, facts(checks="passed", base_ahead=2)) == [End("done")]       # the end is no frontier to interrupt


def test_retry_target_of_a_limit_ask_is_its_node():
    s = scheme()
    assert retry_target(s, "review limit") == "review"
    assert retry_target(s, "worker limit") == "worker"
    assert retry_target(s, "worker") == "worker"


def test_before_interrupts_do_not_preempt_a_question():
    journal = EARLY + [e("review", "weird")]
    assert go(journal, facts(conflict=True)) == [Ask("review", {})]
    assert go(EARLY + [e("review", "no_go")], facts(conflict=True)) == [Step("worker", via="conflict")]


def test_blocked_before_any_round_waits():
    blocked = facts(blocked=(7,))
    assert go([], blocked) == [Wait("blocked")]
    assert go([e("take", "ok")], blocked) == [Step("merge base")]
    assert go([], facts()) == [Step("take")]
