"""The next step of a workflow, derived from the facts and the journal alone; nothing else holds state.

`decide(workflow, facts, journal)` replays the journal (a list of entries, oldest first) and returns what the engine does
next: `Step` (run a step), `Wait` (nothing to do until something changes), `Ask` (the owner decides) or `End`. No phase is
stored, so a new engine version derives the step again from the same journal.

An entry with `action` `retry` or `stop` is the owner's too (the inbox's actions): retry undoes the step and every later one
and restarts its rounds, stop ends the workflow.
An entry is `{step, result, head, source}`: the result of a step for a head, recorded by a role, the engine or the owner
(`source` does not matter: a `go` on the head counts whoever recorded it). An owner's answer to a question adds `answer`.
Replay rules:
- a step is done when its latest entry passes (a result of the step's `passes` in settings) and, for a `per_head` step, was made
  on the current head; a new head therefore sends the workflow back to the first `per_head` step;
- a result that `on` routes (`"reviewer: no_go" = "worker"`) sends the workflow back to that step: it and every later step
  are undone; a route forward marks the step done; `end` ends the workflow;
- a result that passes nothing and routes nowhere (`escalate`, `ask_owner`, an owner's `no`) is a question for the owner,
  and so is an `asked` entry of the daemon or the guard (a forbidden word, "gave up"): while a question is open nothing
  else runs, whatever the facts do (base ahead, conflict, new head), until the owner answers or acts (a failed run is no question yet: a base conflict may start it again);
- the base moving on (`facts.base_ahead`) undoes `merge base` until the `merge` step is done: it is merged in again by
  the engine itself (an agent only on a conflict), the new head then sends a `per_head` step back;
- a task whose blocker has no open PR to stack on, or cannot be read (`facts.blocked`), waits (`blocked by #N`) before its first step; one whose PR is not on the
  base it should be on (`facts.wanted`: the blocker's branch while that PR is open, else the repository's) is retargeted by
  the engine (`retarget`) until it is merged, and the base then moving on is merged in as above;
- a result that routes to `split task` (an owner's yes to a split) is done by the engine, and the task ends with it;
- rounds are the entries of a step since the owner last answered its round limit; when a result routed back reaches a
  role's `rounds`, or a base conflict meets a step that has run its `limits` (`merge base`), the owner is asked with the
  options of `"<step>: round limit"` (none in settings: no options).
"""
from dataclasses import dataclass, field

from .ports import Facts
from .settings import END
from .vocabulary import CONFLICT, ENGINE_OWN, FAILED, HELD, LIMIT, OWNER_ACTIONS, RETARGET, RETRY, SPLIT, STOP, StepSpec, own

ROLE = StepSpec("role")         # a step the registry does not know is a role
SPLIT_TASK, RETARGET_STEP = own(SPLIT), own(RETARGET)       # the engine's own steps, no steps of a workflow's list


@dataclass(frozen=True)
class Workflow:
    name: str
    steps: tuple
    on: dict = field(default_factory=dict)
    per_head: tuple = ()
    rounds: dict = field(default_factory=dict)      # step -> how many runs before the owner is asked (roles' rounds, workflow limits)
    passes: dict = field(default_factory=dict)      # step -> the results that pass
    specs: dict = field(default_factory=lambda: dict(ENGINE_OWN))   # step -> its StepSpec (what it can do); decide reads nothing else

    def spec(self, step):
        return self.specs.get(step, ROLE)

    @classmethod
    def from_settings(cls, found, name, specs, repository=None):
        base = f"workflows.{name}"
        prefix = f"{base}.on."
        on = {path[len(prefix):]: found.value(path) for path in found.values if path.startswith(prefix)}
        roles = found.names("roles")
        rounds = {role: found.value(f"roles.{role}.rounds") for role in roles
                  if found.value(f"roles.{role}.rounds") is not None}
        limits = f"{base}.limits."
        rounds.update({path[len(limits):]: found.value(path) for path in found.values if path.startswith(limits)})
        steps = tuple(found.value(f"{base}.steps", []))
        passes = {step: frozenset(found.value(f"roles.{step}.passes" if step in roles else f"{base}.passes.{step}", []))
                  for step in steps}
        per_head = tuple(step for step in found.value(f"{base}.per_head", []) if step in steps)
        kept = {**ENGINE_OWN, **{step: specs[step] for step in steps if step in specs}}
        return cls(name, steps, on, per_head, rounds, passes, kept)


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
    runs per step and the `conflict_answer` (the target the step the owner chose for a base conflict, until that step has run)."""

    def __init__(self):
        self.done, self.counts = {}, {}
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

    for entry in journal:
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


def decide(workflow, facts, journal):
    state = _replay(workflow, journal)
    finals = [step for step in workflow.steps if workflow.spec(step).final]
    merged = any(step in state.done and state.done[step][1] for step in finals)
    if facts.closed and not merged:        # closed by hand; closed by its own PR's merge, the end steps still run
        return End("task closed")
    if state.end:
        return End(state.end)
    if state.question:
        return state.question
    if asked := _held(journal):
        return asked
    if open_step := next((s for s in workflow.steps if _unanswered(workflow, facts, state, s)), None):
        return Ask(open_step, {})
    if state.effect:
        return Step(state.effect)
    if facts.blocked and not any("step" in e or "started" in e for e in journal):
        return Wait(blocked_reason(facts.blocked))
    if facts.pr is not None and facts.wanted and facts.base != facts.wanted and not any(step in state.done for step in finals):
        return Step(RETARGET_STEP)
    if facts.conflict:
        outcome = _conflict(workflow, state)
        if outcome:
            return outcome
    for step in workflow.steps:
        spec, found = workflow.spec(step), state.done.get(step)
        if found and spec.redo_while and getattr(facts, spec.redo_while) > 0 and spec.until not in state.done:
            return Step(step)               # the base moved on: merged in again, until the task's PR is merged
        if found and (step not in workflow.per_head or found[0].get("head") == facts.head):
            if not found[1]:
                return Ask(step, {})            # a failed run: the base conflict above may have started it again
            continue
        if spec.skip_if and getattr(facts, spec.skip_if):
            continue
        if spec.kind == "ask" or (spec.wait_while and getattr(facts, spec.wait_while)):
            return Wait(step)
        return Step(step)
    return End("done")


def _unanswered(workflow, facts, state, step):
    """A step whose latest result passes nothing and routes nowhere and is not a failed run: a question for the owner while
    that result stands."""
    found = state.done.get(step)
    return bool(found) and not found[1] and found[0].get("result") != FAILED and (step not in workflow.per_head or found[0].get("head") == facts.head)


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
    limit = workflow.rounds.get(route)
    if limit is not None and state.counts.get(route, 0) >= limit:
        at = workflow.on.get(f"{route}: {LIMIT}")
        if at == END:
            return End(f"{route}: {LIMIT}")
        if isinstance(at, str):                 # a step: followed, as the replay follows it
            return Step(at)
        return _asked(f"{route}: {LIMIT}", at)
    return Step(route)
