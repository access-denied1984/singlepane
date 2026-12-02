# Events — contract of the inbox and the per-run dispatch

Triggers (the tick, `kanban sweep`, `kanban deliver`, the board hook) append events to an inbox; a dispatcher handles
each run's events under one lock, so one run is handled by one dispatcher at a time and only for its own events.
Design source: Annex E and Annex T of issue #23.

## Event record
`{v: 1, id, source, kind, project, run, subject, observed_at, data}`. `id` is deterministic from the source facts
(a repeated observation is the same event); `subject` is the natural key (`card:<n>`, `pr:<n>`, `board:<task>`,
`run:<id>`); `run` is filled by routing when the source does not know it. Kinds: `board.task_done`,
`board.task_blocked`, `pr.opened`, `pr.head_moved`, `pr.merged`, `pr.closed`, `pr.review_activity`, `card.changed`,
`card.closed`, `card.deleted`, `queue.changed`, `slot.free`, `run.resume`, `reconcile.subject`.

## Files (`<state dir>/events/`)
| file | content |
|---|---|
| `inbox.jsonl` | append-only, written under `.append.lock` with fsync |
| `inbox.rejected` | lines that are no event (a torn line); moved there and reported once, later lines are kept |
| `done/<sha256(id)>` | processed marker, written after the handler returned |
| `retry.json` | `{id: {attempts, next_at, error, given_up}}` of failed handlers |
| `index.json` | routing index (`runs`, `pr`, `board`, `task_run`), rebuilt from the run files at each dispatch |
| `reported.json` | ids of unknown-kind events already reported |

Events handled more than a day ago leave the inbox; their markers stay, so the same observation is not handled again.
An unknown kind is kept in the inbox, reported once and not handled. A known kind with no handler is marked handled
and changes nothing.

## Routing and locks
An event goes to the lock key `card:<project>#<n>` (a card's run, its fix runs and its PR share it) or
`project:<name>` (no card). One exclusive `flock` per key (`<state dir>/locks/<sha256(key)>.lock`); the events of a
key run in inbox order; different keys run in parallel up to the machine setting `event_workers` (1–8, default 2,
machine file only).

## Retry
A handler that raises leaves its event unprocessed. Next tries after 1, 5, 15 and 60 minutes; later events of the
key wait. After the 5th failure the owner is told which event failed (`singlepane events show <id>`), the event is
not tried again and the next event of its key runs. A dispatcher that ends with retries pending asks for one
`singlepane events run` at the earliest time (`systemd-run --user --on-active`); the next tick's dispatch also
finds due retries.

## Handlers (Annex T)
- `board.task_done`: the run's delivery in the phases `RUNNING`, `VERIFY_FIX`, `ITEMS_OPEN`, `STATUS_PENDING`; in any
  other phase the event is recorded on the run (`ignored_events`) and changes nothing.
- `run.resume`: what a waiting run does by itself (items resume, orchestrator wake, publishing decided fixes, the batch
  checkpoint, the watch of an open PR) and the delivery of a run whose board task is done.
- `reconcile.subject`: reads the run's board task and emits `board.task_done` (done) or `run.resume`; it acts on
  nothing itself. An unreachable board emits nothing.

## Commands
`singlepane events run` handles the inbox; `events list [--json]` shows each event with its state (`pending`, `done`,
`retry`, `given_up`, `unknown`); `events show <id>` shows one event with its retry row. The tick and
`kanban sweep` append a `reconcile.subject` for each run that is not over and dispatch; `kanban deliver` appends its
own `board.task_done` and dispatches the run's key only; the board hook appends the finished task's event and
starts `events run` detached.
