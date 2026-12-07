"""The next step of a workflow, derived from the facts and the journal alone; nothing else holds state.

`decide(workflow, facts, journal)` replays the journal (a list of entries, oldest first) and returns what the engine does
next: `Step` (run a step), `Wait` (nothing to do until something changes), `Ask` (the owner decides) or `End`. No phase is
stored, so a new engine version derives the step again from the same journal.

An entry with `action` `retry` or `stop` is the owner's too (the inbox's actions): retry undoes the step and every later one
and restarts its rounds, stop ends the workflow.
An entry is `{step, result, head, source}`: the result of a step for a head, recorded by a role, the engine or the owner
(`source` does not matter: a `go` on the head counts whoever recorded it). An owner's answer to a question adds `answer`.
Replay rules:
- a step listed first under a `per` fact that runs again undoes the steps listed after it under that fact (a new generation of a role's answer is reviewed, checked, approved and published again);
- a step is done when its latest entry passes (a result of the step's `passes` in settings) and, for a step listed under a
  `per` fact (`PER`: head, commit, threads), its entry recorded the fact's value now; a change therefore sends the workflow back
  to the first step listed under that fact. A round whose last step is done ends, whatever the `per` facts say;
- a round is the entries since the last `ended` (a workflow with `again_when`): it ends with `{ended, again}`, and a new one starts
  when the fact `again_when` names is not the value `again` the round worked on and `starts_when` (a Facts attribute) is truthy;
  `waits` (step -> Facts attribute) holds a step back while the attribute is truthy;
- a result that `on` routes (`"reviewer: no_go" = "worker"`) sends the workflow back to that step: it and every later step
  are undone; a route forward marks the step done; `end` ends the workflow;
- a result that passes nothing and routes nowhere (`escalate`, `ask_owner`, an owner's `no`) is a question for the owner,
  and so is an `asked` entry of the daemon or the guard (a forbidden word, "gave up"): while a question is open nothing
  else runs, whatever the facts do (base ahead, conflict, new head), until the owner answers or acts (a failed run is no question yet: a base conflict may start it again);
- the base moving on (`facts.base_ahead`) undoes `merge base` until a delivering step (`delivers`) is done: it is merged in again by
  the engine itself (an agent only on a conflict), the new head then sends a `per_head` step back;
- a task whose blocker has no open PR to stack on, or cannot be read (`facts.blocked`), waits (`blocked by #N`) before its first step; one whose PR is not on the
  base it should be on (`facts.wanted`: the blocker's branch while that PR is open, else the repository's) is retargeted by
  the engine (`retarget`) until it is merged, and the base then moving on is merged in as above;
- a result that routes to `split task` (an owner's yes to a split) is done by the engine, and the task ends with it;
- rounds are the entries of a step since the owner last answered its round limit; when a result routed back reaches a
  role's `rounds`, or a base conflict meets a step that has run its `limits` (`merge base`), the owner is asked with the
  options of `"<step>: round limit"` (none in settings: no options);
- a role run started for a base conflict (it follows an aborted `merge base`) is no round of the role: such runs are counted
  apart, and `conflict_rounds` of them in a row ask the owner with the options of `"base conflict: round limit"`; a
  `merge base: ok` that needed no agent restarts the count.
"""
import hashlib
from dataclasses import dataclass, field

from singlepane.engine.ports import Facts
from tests.engine.golden.oracle.settings_frozen import END
from tests.engine.golden.oracle.settings_frozen import FAILED
from tests.engine.golden.oracle.vocabulary_frozen import CLEANUP, CONFLICT, ENGINE_OWN, HELD, LIMIT, MERGE_BASE, OWNER_ACTIONS, RETARGET, RETRY, SPLIT, STOP, THREADS_FACT, StepSpec, fact_list, own

NOTHING = "nothing to do"       # the end of a workflow whose `starts_when` does not hold at its first round


def work_digest(triples):
    """A short digest of the (thread id, comment id, updated) triples, order-free; "" when there are none."""
    if not triples:
        return ""
    return hashlib.sha256("\n".join("\0".join(map(str, t)) for t in sorted(triples)).encode()).hexdigest()[:16]


def new_work(needs_work, journal):
    """The triples of `needs_work` the snapshot of the round's last entry that has one does not hold (all when none has)."""
    snapshot = next((e["snapshot"] for e in reversed(journal) if "snapshot" in e), {})
    return tuple(t for t in needs_work if (snapshot.get(t[0]) or {}).get(t[1]) != t[2])


PER = {      # fact -> its value now, from the facts and the round's entries
    "head": lambda facts, journal: facts.head,
    "commit": lambda facts, journal: facts.commit,
    "threads": lambda facts, journal: work_digest(new_work(facts.needs_work, journal)),
}
RECORDED = {"threads": lambda facts, journal: ""}      # what an entry records instead: its generation's work is its snapshot


def entry_value(entry, fact):
    """The value of `fact` an entry recorded (`head` has its own key)."""
    return entry.get("head") if fact == "head" else (entry.get("per") or {}).get(fact)


def recorded_value(fact, facts, journal):
    return RECORDED.get(fact, PER[fact])(facts, journal)


def waits_of(found, repository, name):
    """The `waits` of a workflow: the settings' table, without the entries that wait for comment threads when the repository's
    `merge_waits_for_threads` is off; each step's value is the list of the facts it waits for (every one must be false for the step to go on)."""
    waits = {step: fact_list(named) for step, named in found.workflow_value(repository, name, "waits", {}).items()}
    if repository is None or found.repository_value(repository, "merge_waits_for_threads"):
        return waits
    kept = {step: [fact for fact in named if fact != THREADS_FACT] for step, named in waits.items()}
    return {step: named for step, named in kept.items() if named}


ROLE = StepSpec("role")         # a step the registry does not know is a role
SPLIT_TASK, RETARGET_STEP = own(SPLIT), own(RETARGET)       # the engine's own steps, no steps of a workflow's list


@dataclass(frozen=True)
class Workflow:
    name: str
    steps: tuple
    on: dict = field(default_factory=dict)
    per: dict = field(default_factory=dict)         # fact (a key of PER) -> the steps whose result counts only for the value it had then
    again_when: str = ""                            # a key of PER: a round ended on another value of it starts again
    starts_when: str = ""                           # a Facts attribute that must be truthy to start a round
    waits: dict = field(default_factory=dict)       # step -> the Facts attributes it waits for: the step waits while one of them is truthy
    rounds: dict = field(default_factory=dict)      # step -> how many runs before the owner is asked (roles' rounds, workflow limits)
    passes: dict = field(default_factory=dict)      # step -> the results that pass
    conflict_rounds: int = 5                        # base conflicts resolved in a row before the owner is asked (`base conflict: round limit`)
    specs: dict = field(default_factory=lambda: dict(ENGINE_OWN))   # step -> its StepSpec (what it can do); decide reads nothing else

    def spec(self, step):
        return self.specs.get(step, ROLE)

    @classmethod
    def from_settings(cls, found, name, specs, repository=None):
        value = lambda key, default: found.workflow_value(repository, name, key, default)
        on = dict(value("on", {}))
        roles = found.names("roles")
        rounds = {role: found.value(f"roles.{role}.rounds") for role in roles
                  if found.value(f"roles.{role}.rounds") is not None}
        rounds.update(value("limits", {}))
        steps = tuple(value("steps", []))
        listed = value("passes", {})
        passes = {step: frozenset(found.value(f"roles.{step}.passes", []) if step in roles else listed.get(step, [])) for step in steps}
        per = {fact: tuple(step for step in steps_listed if step in steps) for fact, steps_listed in value("per", {}).items()}
        kept = {**ENGINE_OWN, **{step: specs[step] for step in steps if step in specs}}
        return cls(name, steps, on, per, value("again_when", ""), value("starts_when", ""), waits_of(found, repository, name), rounds, passes,
                   value("conflict_rounds", 5), kept)


@dataclass(frozen=True)
class Step:
    name: str


@dataclass(frozen=True)
class Wait:
    step: str


@dataclass(frozen=True)
class Ask:
    step: str                 # the question: a step, or "<role>: round limit"
    options: dict             # option -> step to go to (empty: the owner answers in the step's own entry)


@dataclass(frozen=True)
class End:
    reason: str


class _Replay:
    """What the journal says: `done` {step: (entry, passed)}, the owner's open `question`, the `end` reason, `counts` of
    runs per step (a run started for a base conflict is no round of its step), the `conflicts` resolved in a row and the
    `conflict_answer` (the target the step the owner chose for a base conflict, until that step has run)."""

    def __init__(self):
        self.done, self.counts = {}, {}
        self.conflicts = 0
        self.question = self.end = self.conflict_answer = self.effect = None


def _asked(key, route):
    return Ask(key, dict(route["ask"])) if isinstance(route, dict) else Ask(key, {})


def _replay(workflow, journal):
    steps = list(workflow.steps)
    state = _Replay()
    done, counts = state.done, state.counts

    def go(route, entry, step, reason=None):
        """Follow a route target (a step, or `end`) taken after `step`'s entry."""
        if route == SPLIT_TASK:
            state.effect = SPLIT_TASK
        elif route == END:
            state.end = entry.get("answer") or reason or f"{entry.get('step')}: {entry.get('result')}"
        elif steps.index(route) <= steps.index(step):
            for later in steps[steps.index(route):]:
                done.pop(later, None)
        else:                                   # a route forward: the steps up to it are skipped
            for skipped in steps[:steps.index(route)]:
                if skipped not in done:
                    done[skipped] = (entry, True)

    conflicted = resolving = False      # the base conflicts until a merge goes through or another step runs / its resolution has not been merged yet
    for entry in journal:
        if entry.get("aborted") == MERGE_BASE:
            conflicted = resolving = True
            continue
        step, result = entry.get("step"), entry.get("result")
        if entry.get("action") in OWNER_ACTIONS:      # the owner's retry or stop of any asked step
            if entry["action"] == STOP:
                state.end = "stopped by the owner"
                break
            if step in steps:
                for later in steps[steps.index(step):]:
                    done.pop(later, None)
                counts[step] = 0
            state.question = None
            continue
        if step == CONFLICT and result == LIMIT:        # the owner's answer to `base conflict: round limit`
            route = workflow.on.get(f"{CONFLICT}: {LIMIT}")
            options = route["ask"] if isinstance(route, dict) else {}
            if entry.get("answer") in options:
                state.conflicts = 0
                state.conflict_answer = options[entry["answer"]]
                if state.conflict_answer == END:
                    state.end = entry["answer"]
                    break
            continue
        if step == CONFLICT:
            route = workflow.on.get(CONFLICT)
            options = route["ask"] if isinstance(route, dict) else {}
            if entry.get("answer") in options:
                state.conflict_answer = options[entry["answer"]]
                if state.conflict_answer == END:
                    state.end = entry["answer"]
                    break
            continue
        if step == SPLIT_TASK:                  # the engine's own: the split is made, so the task ends
            if result == "ok":
                state.end, state.effect = "split into sub-tasks", None
                break
            continue
        if step not in steps:
            continue
        state.effect = None
        if step == state.conflict_answer:
            state.conflict_answer = None
        key = f"{step}: {result}"
        route = workflow.on.get(key)
        if step == MERGE_BASE and result == "ok":       # the resolution is merged in; a merge that needed no agent restarts the count
            if not resolving:
                state.conflicts = 0
            resolving = False
        conflict_run = conflicted and step == workflow.on.get(CONFLICT) and entry.get("source") != "owner"      # the owner's answer is no run
        if step == MERGE_BASE and result == "ok" or not conflict_run and step != MERGE_BASE:
            conflicted = False                          # the merge went through, or another step ran: the conflict is behind
        if conflict_run:
            state.conflicts += 1
        else:
            counts[step] = 0 if result == LIMIT else counts.get(step, 0) + 1
        if state.question and state.question.step == key:
            state.question = None
        if isinstance(route, dict):
            if entry.get("answer") not in route["ask"]:
                state.question = Ask(key, dict(route["ask"]))
                continue
            route = route["ask"][entry["answer"]]
        if route is None:
            done[step] = (entry, result in workflow.passes.get(step, ()))
            for listed in workflow.per.values():            # the first step listed under a `per` fact ran again: what follows it there is done again
                if listed and step == listed[0]:
                    for later in listed[1:]:
                        done.pop(later, None)
            continue
        go(route, entry, step)
        if state.end:
            break
        limit = workflow.rounds.get(step)
        if route in steps and steps.index(route) <= steps.index(step) and limit is not None and counts[step] >= limit:
            at = workflow.on.get(f"{step}: {LIMIT}")
            if isinstance(at, str):
                go(at, entry, step, f"{step}: {LIMIT}")
                if state.end:
                    break
            else:
                state.question = _asked(f"{step}: {LIMIT}", at)
    return state


def blocked_reason(blocked):
    """The wait of a task held back: `blocked by #1, #2` for blockers, the text itself for a read that failed."""
    numbers = ", ".join(f"#{b}" for b in blocked if isinstance(b, int))
    return "; ".join(([f"blocked by {numbers}"] if numbers else []) + [b for b in blocked if isinstance(b, str)])


def last_ended(journal):
    """The index of the last `ended` entry, -1 when there is none."""
    return max((i for i, e in enumerate(journal) if "ended" in e), default=-1)


def begun(entries):
    """Whether a round has begun in `entries`: one of its own steps ran or asked (the engine's own `cleanup` after an `ended` is no round)."""
    cleanup = own(CLEANUP)
    return any((e.get("step") or e.get("started") or e.get("asked") or e.get("aborted")) not in (None, cleanup)
               for e in entries if "ended" not in e)


def current_round(workflow, facts, journal):
    """`(the entries of the round now, the End when no round is to start)`: after an `ended` a workflow with `again_when` starts
    a new round only when that fact is not the value the last round worked on; `starts_when` gates the start of a round only."""
    last = last_ended(journal)
    ended = journal[last] if last >= 0 and workflow.again_when else None
    entries = journal[last + 1:] if ended else journal
    if begun(entries):
        return entries, None
    if ended and ended.get("again") == PER[workflow.again_when](facts, entries):
        return entries, End(ended["ended"])
    if workflow.starts_when and not getattr(facts, workflow.starts_when):
        return entries, End(ended["ended"] if ended else NOTHING)
    return entries, None


def _fresh(workflow, step, entry, facts, journal):
    """Whether the entry of `step` recorded the value every `per` fact it is listed under has now."""
    return all(entry_value(entry, fact) == PER[fact](facts, journal)
               for fact, listed in workflow.per.items() if step in listed)


def waiting(workflow, decision):
    return isinstance(decision, Wait) and decision.step in {f"{step}: {fact}" for step, named in workflow.waits.items() for fact in fact_list(named)}


def decide(workflow, facts, journal):
    entries, stopped = current_round(workflow, facts, journal)
    state = _replay(workflow, entries)
    finals = [step for step in workflow.steps if workflow.spec(step).final]
    merged = any(step in state.done and (state.done[step][1] or _unanswered(workflow, facts, state, entries, step)) for step in finals)      # a delivery nobody could vouch for (`unchecked`) is a question, not a closed task
    if facts.closed and not merged:        # closed by hand; closed by its own PR's merge, the end steps still run
        return End("task closed")
    if stopped:
        return stopped
    if state.end:
        return End(state.end)
    if state.question:
        return state.question
    if asked := _held(journal):
        return asked
    if open_step := next((s for s in workflow.steps if _unanswered(workflow, facts, state, entries, s)), None):
        return Ask(open_step, {})
    if state.effect:
        return Step(state.effect)
    if facts.blocked and not any("step" in e or "started" in e for e in entries):
        return Wait(blocked_reason(facts.blocked))
    if facts.pr is not None and facts.wanted and facts.base != facts.wanted and not any(step in state.done for step in finals):
        return Step(RETARGET_STEP)
    last = workflow.steps[-1] if workflow.steps else None
    if last in state.done and state.done[last][1]:
        return End("done")                  # the round's last step is done: `per` facts apply only to a round not finished
    following = _next(workflow, state, facts, entries)
    if facts.conflict and not waiting(workflow, following):
        outcome = _conflict(workflow, state)
        if outcome:
            return outcome
    return following


def _next(workflow, state, facts, entries):
    for step in workflow.steps:
        spec, found = workflow.spec(step), state.done.get(step)
        if found and spec.redo_while and getattr(facts, spec.redo_while) > 0 and not (spec.until_delivered and _delivered(workflow, state)):
            return Step(step)               # the base moved on: merged in again, until the work is delivered
        if found and _fresh(workflow, step, found[0], facts, entries):
            if not found[1]:
                return Ask(step, {})            # a failed run: the base conflict above may have started it again
            continue
        if spec.skip_if and getattr(facts, spec.skip_if):
            continue
        if held := next((fact for fact in fact_list(workflow.waits.get(step, ())) if getattr(facts, fact)), None):
            return Wait(f"{step}: {held}")
        if spec.kind == "ask":
            return Wait(step)
        if spec.wait_while and getattr(facts, spec.wait_while):
            return Wait(f"{step}: {spec.wait_while}")
        return Step(step)
    return End("done")


def _delivered(workflow, state):
    """Whether a delivering step of the workflow is done."""
    return any(workflow.spec(step).delivers and state.done[step][1] for step in workflow.steps if step in state.done)


def _unanswered(workflow, facts, state, entries, step):
    """A step whose latest result passes nothing and routes nowhere and is not a failed run: a question for the owner while
    that result stands, whatever the facts became since (a new head does not take the question back)."""
    found = state.done.get(step)
    return bool(found) and not found[1] and found[0].get("result") != FAILED


def _held(journal):
    """The question of the daemon or the guard (an `asked` entry) that no step or start has followed since, else None."""
    for entry in reversed(journal):
        if "step" in entry or "started" in entry:
            return None
        if "asked" in entry:
            return Ask(entry["asked"], dict(entry.get("options") or {})) if entry.get("source") in HELD else None
    return None


def _conflict(workflow, state):
    """What a base conflict leads to, by the `base conflict` route of settings; none in settings: the owner is asked."""
    route = state.conflict_answer or workflow.on.get(CONFLICT)
    if route == END:
        return End(CONFLICT)
    if not isinstance(route, str):
        return _asked(CONFLICT, route)
    if state.conflicts >= workflow.conflict_rounds:
        at = workflow.on.get(f"{CONFLICT}: {LIMIT}")
        if at == END:
            return End(f"{CONFLICT}: {LIMIT}")
        if isinstance(at, str):
            return Step(at)
        return _asked(f"{CONFLICT}: {LIMIT}", at)
    limit = workflow.rounds.get(route)
    if limit is not None and state.counts.get(route, 0) >= limit:
        at = workflow.on.get(f"{route}: {LIMIT}")
        if at == END:
            return End(f"{route}: {LIMIT}")
        if isinstance(at, str):                 # a step: followed, as the replay follows it
            return Step(at)
        return _asked(f"{route}: {LIMIT}", at)
    return Step(route)
