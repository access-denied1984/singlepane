"""The next step of a workflow, derived from the facts and the journal alone; nothing else holds state.

`decide(workflow, facts, journal)` replays the journal (a list of entries, oldest first) and returns what the engine does
next: `Step` (run a step), `Wait` (nothing to do until something changes), `Ask` (the owner decides) or `End`. No phase is
stored, so a new engine version derives the step again from the same journal.

An entry is `{step, result, head, source}`: the result of a step for a head, recorded by a role, the engine or the owner
(`source` does not matter: a `go` on the head counts whoever recorded it). An owner's answer to a question adds `answer`.
Replay rules:
- a step is done when its latest entry passes (`go`, `done`, `passed`, `yes`, `ok`) and, for a `per_head` step, was made
  on the current head; a new head therefore sends the workflow back to the first `per_head` step;
- a result that `on` routes (`"reviewer: no_go" = "worker"`) sends the workflow back to that step: it and every later step
  are undone; a route forward marks the step done; `end` ends the workflow;
- a result that passes nothing and routes nowhere (`escalate`, an owner's `no`) is a question for the owner;
- rounds are the entries of a role since the owner last answered its round limit; when a result routed back reaches the
  role's `rounds`, the owner is asked with the options of `"<role>: round limit"`.
"""
from dataclasses import dataclass, field

from .settings import END

PASSES = frozenset({"go", "done", "passed", "yes", "ok"})
OWNER_YES = "owner yes on merge"
DEFAULT_PER_HEAD = ("reviewer", "checks", OWNER_YES)
LIMIT = "round limit"
CONFLICT = "base conflict"


@dataclass(frozen=True)
class Facts:
    """What is true now, read by adapters: the task, the PR's head, and what git, the checks and the tracker say."""
    task: str
    head: str | None = None
    base_ahead: int = 0
    conflict: bool = False
    checks: str | None = None          # "running" while the checks of the head run
    pr: object = None                  # the PR's number once one is open
    task_closed: bool = False


@dataclass(frozen=True)
class Workflow:
    name: str
    steps: tuple
    on: dict = field(default_factory=dict)
    per_head: tuple = DEFAULT_PER_HEAD
    rounds: dict = field(default_factory=dict)      # role -> rounds

    @classmethod
    def from_settings(cls, found, name):
        base = f"workflows.{name}"
        prefix = f"{base}.on."
        on = {path[len(prefix):]: found.value(path) for path in found.values if path.startswith(prefix)}
        rounds = {role: found.value(f"roles.{role}.rounds") for role in found.names("roles")
                  if found.value(f"roles.{role}.rounds") is not None}
        steps = tuple(found.value(f"{base}.steps", []))
        return cls(name, steps, on,
                   tuple(step for step in found.value(f"{base}.per_head", DEFAULT_PER_HEAD) if step in steps), rounds)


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


def _replay(workflow, journal):
    """(done, pending, ended): `done` is {step: (entry, passed)}, `pending` an Ask the owner has not answered."""
    steps = list(workflow.steps)
    done, counts, pending = {}, {}, None
    for entry in journal:
        step, result = entry.get("step"), entry.get("result")
        if step not in steps:
            continue
        key = f"{step}: {result}"
        route = workflow.on.get(key)
        if result == LIMIT:
            counts[step] = 0
        else:
            counts[step] = counts.get(step, 0) + 1
        if pending and pending.step == key:
            pending = None
        if isinstance(route, dict):
            options = route["ask"]
            if entry.get("answer") not in options:
                pending = Ask(key, dict(options))
                continue
            route = options[entry["answer"]]
        if route == END:
            return done, None, entry.get("answer") or key
        if route is None:
            done[step] = (entry, result in PASSES)
        elif steps.index(route) <= steps.index(step):
            for later in steps[steps.index(route):]:
                done.pop(later, None)
            limit = workflow.rounds.get(step)
            if limit is not None and counts[step] >= limit:
                options = workflow.on.get(f"{step}: {LIMIT}")
                pending = Ask(f"{step}: {LIMIT}", dict(options["ask"]) if isinstance(options, dict) else {"stop": END})
        else:                                   # a route forward: the steps up to it are skipped
            for skipped in steps[:steps.index(route)]:
                if skipped not in done:
                    done[skipped] = (entry, True)
    return done, pending, None


def decide(workflow, facts, journal):
    if facts.task_closed:
        return End("task closed")
    done, pending, ended = _replay(workflow, journal)
    if ended:
        return End(ended)
    if pending:
        return pending
    if facts.conflict and isinstance(workflow.on.get(CONFLICT), str) and workflow.on[CONFLICT] != END:
        return Step(workflow.on[CONFLICT])
    for step in workflow.steps:
        found = done.get(step)
        if found and (step not in workflow.per_head or found[0].get("head") == facts.head):
            if not found[1]:
                return Ask(step, {})
            continue
        if step == "open PR" and facts.pr is not None:
            continue
        if step == OWNER_YES or (step == "checks" and facts.checks == "running"):
            return Wait(step)
        return Step(step)
    return End("done")
