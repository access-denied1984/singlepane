"""The engine's own words: what no workflow lists but a workflow's settings may name.

- `StepSpec`: what a step can do; `run.STEPS` holds one per step name, this module the engine-own ones (`ENGINE_OWN`);
- `EVENTS`: the keys a workflow's `on` may use besides `"<step>: <result>"`, each with the Facts attribute that raises it
  (`None`: the engine raises it itself);
- `OWNER_ACTIONS`: what the owner may do to any asked step (the settings' `inbox.actions` choose among them).
decide, run, settings and inbox import them from here; none of them spells these names itself.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class StepSpec:
    kind: str                         # role | git | codehost | tracker | ask | command
    skip_if: str = ""                 # a Facts attribute: the step counts done while it is truthy
    wait_while: str = ""              # a Facts attribute: the step waits while it is truthy
    redo_while: str = ""              # a Facts attribute: a done step runs again while it is truthy
    until_delivered: bool = False     # redo_while stops once a delivering step of the workflow is done
    takes: bool = False               # the step that takes a task on (`take task`)
    closes_task: bool = False         # the step that closes a task in the tracker (`close task`, `close tasks`)
    delivers: bool = False            # the step that puts the work into its target (`merge`, `merge locally`)
    final: bool = False               # once done, a closed task or PR no longer ends the round; set only on delivering steps
    approves: str = "head"            # an ask step: what its yes approves, `head` (the head asked about) or `target` (the local target head)
    auto_yes: str = ""                # an ask passed by this repository setting when true
    approved_by: str = ""             # write steps: the ask step that approves this write when the workflow lists it
    consumes: str = ""                # the result field this step uses from the round's last role entry that has it
    effect: str = ""                  # engine_own steps only: retarget | split | cleanup
    engine_own: bool = False          # a step the engine runs on its own, not listed in workflows
    before_conflict: bool = False     # when `decide` picks this step it is returned before a base conflict may route to a role (shipped on `setup` only)
    retries_failed: bool = False      # a `failed` result is tried again by the step itself (the daemon counts it, `daemon.failures`), not asked of the owner
    needs_host: tuple = ()            # the `CodeHost` methods the step calls: a workflow listing it cannot be enabled for a host that lacks one


RETARGET, SPLIT, CLEANUP = "retarget", "split", "cleanup"      # the effects of the engine-own steps

ENGINE_OWN = {
    "retarget": StepSpec("codehost", effect=RETARGET, engine_own=True),
    "split task": StepSpec("tracker", effect=SPLIT, engine_own=True),
    "cleanup": StepSpec("git", effect=CLEANUP, engine_own=True),
}

EVENTS = {"base conflict": "conflict", "round limit": None}      # event -> the Facts attribute that raises it
CONFLICT, LIMIT = tuple(EVENTS)
MERGE_BASE = "merge base"      # the engine step whose aborted run is a base conflict

CHECKOUT_BUSY = "checkout_busy"      # the Facts attribute a local merge waits on while the checkout it updates is not on the target or has changes
TOUCHED = "touched"      # the live fact (a call with a glob) that reads the paths the head changes: `Facts.changed_paths` is filled only for a flow that reads it
THREADS_FACT = "needs_work"      # the Facts attribute `merge_waits_for_threads` switches: a `waits` entry naming it holds a step back for comment threads
FACT_NEEDS = {THREADS_FACT: ("threads",)}      # a Facts attribute a workflow's `waits` names -> the `CodeHost` methods reading it needs

OWNER_ACTIONS = ("retry", "stop")
RETRY, STOP = OWNER_ACTIONS
REPIN = "repin"      # the owner moves a task to the settings' scheme: an action of its own, no answer and no retry (it is not in OWNER_ACTIONS)
HELD = ("daemon", "guard")      # the sources of a question that stops a task's steps until the owner answers


def own(effect):
    """The name of the engine-own step with this effect."""
    return next(name for name, spec in ENGINE_OWN.items() if spec.effect == effect)


def routable():
    """The engine-own steps a workflow's `on` may route to (done by the engine, no step of the list)."""
    return tuple(name for name, spec in ENGINE_OWN.items() if spec.effect == SPLIT)

MERGE_METHODS = ("merge", "squash", "rebase")      # how the code host may merge a PR (the setting `merge_method`)
MERGE_VIA = ("host", "push")      # how a code host merge is made (the setting `merge_via`)


def fact_list(named):
    """The Facts attributes a `waits` entry names: one name, or a list of them."""
    return [named] if isinstance(named, str) else list(named)
