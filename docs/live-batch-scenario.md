# The live check of a batch: how a card describes it

The live check is the harness step `check` (`agent_harness/check_step.py`, README → «Local delivery of a batch»). It is
the same for every project: the harness knows no game, stand or server by name. This file says what the card (the batch's
epic, its check task or a single task) must hold so that a tester can run it.

## What the card holds

Under `## Сценарий` the steps, each one an action and the result to look at; under `## Критерий` what makes the check a
`pass` (and, when it matters, what is a `fail`). The tester gets exactly this text, the head `<SHA>` of the batch and the
Allocation, and nothing else: a step that needs knowledge the card does not give is a step the tester cannot judge.

```
Живая проверка: <одна строка: что проверяется и на чём>

## Сценарий
1. <действие> — <что должно получиться>
2. …

## Критерий
Пройдено, если <проверяемое условие>; провал, если <условие>.
```

## What the harness does

1. When the runbook's table needs the check (a live step in a card), after the final tests on the batch head: before the
   merge when a delivery path of the project's `deliveries` changed, after the owner's Yes (`approvals.gate`) and the
   merge otherwise.
2. Asks the project's server for an Allocation for the time of the step (`POST /allocations`), heartbeats it on every
   pass, closes it (`DELETE`) when the step ends. Which resources it holds and cleaning them up are the server's.
3. Creates a board task for the role `tester` (`roles/tester.md`), run by an open pool's profile that is not the author or the reviewer of any card of the batch when another is open.
   The tester walks the scenario and ends with `kanban_complete(metadata={"verdict": "pass"|"fail", "sha": "<SHA>",
   "evidence": [...]})`. A `pass` carries evidence for every step.
4. Takes the result for exactly that head and stage. A result for another head, a head that moved meanwhile, a lease
   the server lost or a task with no verdict is not a `pass`. The orchestrator decides what a `fail` means.

## What the tester must not do

Change code, merge, write to the tracker, or use server resources other than the Allocation named in its brief.
