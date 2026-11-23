# The live check of a batch: how a card describes it

The live check is the harness step `qa` (`agent_harness/qa_step.py`, README → «Local delivery of a batch»). It is
the same for every project: the harness knows no game, stand or server by name. This file says what the card (the batch's
epic, a member or a single task) must hold so that a QA can run it.

## What the card holds

The block is headed `## QA` (`qa_heading` in the project file); the QA gets the epic's block and then the members' in the batch's order. Inside it, under `### Сценарий` the steps, each one an action and the result to look at; under `### Критерий` what makes the check a
`pass` (and, when it matters, what is a `fail`). The QA gets exactly this text, the head `<SHA>` of the batch and the
Allocation, and nothing else: a step that needs knowledge the card does not give is a step the QA cannot judge.

```
## QA
<одна строка: что проверяется и на чём>

### Сценарий
1. <действие> — <что должно получиться>
2. …

### Критерий
Пройдено, если <проверяемое условие>; провал, если <условие>.
```

## What the harness does

1. When the runbook's table needs the check (a live step in a card), after the final tests on the batch head: before the
   merge when a delivery path of the project's `deliveries` changed, after the owner's Yes (`approvals.gate`) and the
   merge otherwise.
2. Asks the project's server for an Allocation for the time of the step (`POST /allocations`), heartbeats it on every
   pass, closes it (`DELETE`) when the step ends. Which resources it holds and cleaning them up are the server's.
3. Creates a board task for the role `qa` (`roles/qa.md`), run by an open pool's profile that is not the author or the reviewer of any card of the batch when another is open.
   The QA walks the scenario and ends with `kanban_complete(metadata={"verdict": "pass"|"fail", "sha": "<SHA>",
   "evidence": [...]})`. A `pass` carries evidence for every step.
4. Takes the result for exactly that head and stage. A result for another head, a head that moved meanwhile, a lease
   the server lost or a task with no verdict is not a `pass`. The orchestrator decides what a `fail` means.

## Checkpoint before retirement

A batch member whose `## QA checkpoint` section contains `pre-retirement` runs its own `## QA` on a detached
checkout of the integrated batch head. A card that `blocks` depends on it cannot start, even manually, until
there is a passing result for the current batch head and scenario backed by the checkpoint's QA task and
Allocation. The QA report names both the stage and Allocation. Moving the batch or changing the scenario
invalidates the result before retirement starts. The dependent's review must attest the exact proved base and
reviewed head and confirm that the replacement did not change. Ordinary dependencies and cards without a
checkpoint keep their existing behaviour.

The checkpoint scenario is not repeated in final QA. Test resources for a batch with a checkpoint are retained
at a verdict, including failure. After final QA and the merge, finalization requests cleanup and reads back the
Allocation's `closed` state with no pending operations or blockers before settling the batch. Retrying cleanup
does not repeat the merge. A refused or unknown cleanup result does not settle it.

## What the QA must not do

Change code, merge, write to the tracker, or use server resources other than the Allocation named in its brief.
