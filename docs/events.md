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

## Tracker poll (`core/card_poll.py`)
`singlepane poll` (the tick and the watch loop on their own clock every `poll_every` seconds of the project, default
300; the watch with `--force` after a change) reads the cards of the queued epics and of the runs that hold a card through the tracker's `read_card(n)`:
`Found(record) | NotFound | Unknown(reason)`. A card the snapshot knew that the epic no longer lists is read by its
number: `NotFound` is a deletion, `Found` a card taken out of the epic (no event). A whole poll of a project runs under
one lock. A tracker client without `read_card` is reported once, not skipped silently. `NotFound` only after the container (the repository) read right after the
missing card; every other failure is `Unknown`, which gives no event and keeps the card's old snapshot entry. The
snapshot `<state dir>/card-snapshot.json` holds `{number, state, state_reason, status, title_sha, body_sha, labels,
depends_on, order, updated}` per card; the first poll only learns it. A new card of a queued epic is `card.changed` with
`fields: ["new"]`; `card.changed.fields` names what differs (`updated` included); a close is `card.closed`; a confirmed absence is
`card.deleted`. The events are appended before the snapshot is replaced.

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
A handler that raises leaves its event unprocessed; every error of a handler (a failed delivery, a missing release, a
forge that does not answer) is the event's, nothing is swallowed into a message. Next tries after 1, 5, 15 and 60
minutes; later events of the key wait. After the 5th failure the owner is told which event failed and the run of the
event gets an open item `event:<id>` (`source: event`, subject `run:<id>`; an event of no run only the message); the
event is not tried again by the tick and the next event of its key runs. The owner fixes the cause and runs
`singlepane events run`: that run tries every given-up event again from its first attempt (its retry row keeps
`recovering` through all later attempts, failed or backed off) and closes the item when the event is finally
handled; while it fails the item stays open. The item of an event does not stop that event's own redelivery in the
item gate (it is ignored there, so no board task is opened for it); every other open item still does. A dispatcher that ends with retries pending asks for one `singlepane events run` at the earliest time
(`systemd-run --user --on-active`, with the `--config` of the command that asked); the next tick's dispatch also finds
due retries. A manual `kanban deliver` that cannot run because an earlier event of its run waits for its retry fails
with that event named, leaves its own event in the inbox and asks for the retry time.

A line of the inbox that no text decoding survives (a writer died inside a multibyte character) is one rejected line like
any other torn line: the inbox is read as bytes.

## Handlers (Annex T)
- `board.task_done`: the run's delivery in the phases `RUNNING`, `VERIFY_FIX`, `ITEMS_OPEN`, `STATUS_PENDING`; in any
  other phase the event is recorded on the run (`ignored_events`) and changes nothing.
- `run.resume`: what a waiting run does by itself (items resume, orchestrator wake, publishing decided fixes, the group checkpoint, the watch of an open PR) and the delivery of a run whose board task is done.
- `reconcile.subject`: reads the run's board task and emits `board.task_done` (done) or `run.resume`; it acts on
  nothing itself. An unreachable board emits nothing.
- The effects a delivery repeats are checked first: `gh_open_pr` reuses the open PR of the branch, so a crash after the
  PR was opened and before the run stored it opens no second one.
- Every handler evaluates the project's `[[reactions]]` (see below) after finding the run; the bodies named by the actions
  are the ones above: `deliver` (`board.task_done`), `resume` (`run.resume`), `sync` (`reconcile.subject`), `follow_pr`
  (a merged PR of the run ends it `MERGED` and moves its card; an open PR has no outcome, so nothing else of the watch
  runs: the move to a newer release is `retarget`, the roles of `merge.after_merge` are `start_role`, the run's next
  resume does what is owed), `retarget` (the move of the PR to the newest release, nothing else), `start_role` (the
  next role of `merge.after_merge`), `decline` (a run whose PR is open ends `DECLINED`), `cleanup` (the worktree of an
  ended run is removed), `enqueue(kind)` (the project's queue gets an entry of the kind for the event's PR, or the
  run's card. A card goes into the owner's queue once, marked as the reaction's (the project's `queue.sources` keep it), and is planned and started like any queued card; another kind is
  an entry of the queue store marked as the reaction's, so the sync of the queue's sources keeps it until it starts),
  `dequeue` (the queue entry of the event leaves the queue store and the owner's queue), `orphans` (the runs of a deleted card:
  see "Run end and deleted cards" below) and `record` (the event is noted in `ignored_events`).
  `board.task_done` first follows the route of a verdict (a role the head's reset started, a role after the merge); the
  rows decide what that does not. `pr.opened`, `pr.head_moved`, `pr.merged`, `pr.closed`, `pr.review_activity` and
  `card.closed` have a handler that only reads the rows.
- A PR event of the forge's poll names a PR and no run: its run is the one that holds the PR (one that is not over
  before one that is). A PR no run holds changes nothing. A forge that does not answer about the run's PR raises in
  the predicates `merged`, `merge_final` and `base_equals_head` (the event is retried), so nothing is decided from a
  guess.
- A queued entry whose card is closed in the tracker is read as `card.closed`: only the kinds that name one card
  (`card`, by `number` or the store's `ref`) are asked; its row `dequeue` takes the entry out of the queue. A
  `card.closed` event of the tracker poll names the card: `dequeue` finds its entries in the owner's queue and in the queue store and drops them from
  both (a reservation stays), and drops nothing when the card is not queued. Every dispatch (the tick, `kanban sweep`, `kanban deliver`, `events run`) is given the
  queue; an action with no queue to act on raises, and the event is retried. An action that raises leaves the event for
  the inbox's retry.
- Failures of the other paths of `run.resume` (items resume, orchestrator wake, checkpoint) are reported as before and
  not retried by the inbox: the next `reconcile.subject` of the run emits `run.resume` again.

## Run end and deleted cards
**Run end** (`core/run_end.py`). A run that ends `MERGED` or `DECLINED` (or is removed, below) gets its end stage from
every handler that follows an event of the run and from every reconcile pass until it is done: the project's
`on_run_end` commands (a list of shell commands, default none) run in the run's worktree, each for at most
`limits.run_end.timeout` seconds (default 120), then every process that lives in the worktree (an Nx daemon, a compose
stand) is stopped. The stage is recorded on the run as `run_end {state: started | commands_done | processes_stopped |
done, failures, error}` and goes on from the recorded state after a restart, so the **commands run at least once:
each must be safe to run twice.** The first failing command ends the pass (the later ones do not run); a failed or
timed-out command is recorded, the processes are stopped anyway, and the next reconcile pass tries the stage again.
After `limits.run_end.retries` failed passes (default 3) the stage is `done` with `failed`, it is not tried again, and
the run is routed to `orphans.on_unsafe`. A run waiting for the roles of `merge.after_merge` ends after them; a run that
goes back to work loses its record. A run with no worktree on disk runs no commands.

**Deleted card** (`card.deleted`, the row `orphans`). For each run of the card, `reconcile.orphans` decides: `ask`
(the default) routes the run to `orphans.on_unsafe`; `remove` first checks the whole set below and deletes nothing when
one fails (the run is routed instead, with the failed checks as reasons):

- the worktree is clean (no uncommitted or untracked file);
- the branch is not ahead of its upstream;
- the branch head is reachable from the project's target or from a remote-tracking ref (refs the cleanup keeps);
- every board task of the run is done, archived, blocked or in triage (none runs or waits to run);
- no run that is not over was started from this one.

A check that cannot be made counts as failed. The checks are invariants, not settings. When all hold, the cleanup runs
the stages `cleanup {archive_board, run_end, remove_worktree, delete_branch}`, each recorded in the run (`cleanup.done`);
a repeat of the event, or a reconcile pass, goes on from the first stage that is missing and checks the set again. A
stage that cannot finish (the run end is retried by the next pass) holds the later ones; a run end that fails for good
is routed and nothing after it is deleted. The run ends in the phase `REMOVED`.

`orphans.on_unsafe` is a workflow target: `owner` opens an owner item `orphan:<run>` on the run; `orchestrator` creates
a board task for the orchestrator's profile (the worktree and branch stay for it). A run is routed once.

## Reactions (`[[reactions]]`)
What an event does to a run is a list of rows in the workflow (`core/reactions.py`; the shipped preset `default` in
`defaults/workflow.toml`, the project's `[[workflow.reactions]]` on top). A row is `{event, phases, when, do}`:
`event` is a kind of `core/events.py`; `phases` the run phases it applies in (`*` = any); `when` a list of predicates, all
true (empty = always); `do` a list of actions, run in order. Rows are evaluated in file order; the first matching row
wins; no row: the event is recorded on the run and nothing changes. A project's (or the machine's) rows for an event
replace the rows of that event below them, the other events' rows stay. A predicate or action is written `name` or
`name(arg)` (`not name` negates a predicate). An unknown predicate, action, event or phase, or an argument of the wrong
type, refuses the workflow at load and names the layer and the row.

| event | phases | when | do |
| --- | --- | --- | --- |
| `board.task_done` | `RUNNING`, `VERIFY_FIX`, `ITEMS_OPEN`, `STATUS_PENDING` | | `deliver` |
| `board.task_done` | `*` | | `record` |
| `run.resume` | `*` | | `resume` |
| `reconcile.subject` | `DECLINED`, `NO_CHANGES`, `PREPARE_FAILED` | `not merged` | `status(restore_intent)` |
| `reconcile.subject` | `*` | | `sync` |
| `card.changed` | `*` | `human_change`, `status_is(intent)` | `owner_item(stop_run)`, `status(hold)` |
| `card.changed` | `*` | `human_change`, `status_is(closed)` | `owner_item(stop_run)`, `status(hold)` |
| `card.changed` | `*` | `human_change` | `status(recompute)` |
| `card.closed` | `*` | | `dequeue` |
| `card.deleted` | `*` | | `orphans` |
| `pr.merged` | `*` | `merged` | `follow_pr` |
| `pr.closed` | `*` | `not merged` | `decline` |

`pr.opened`, `pr.head_moved` and `pr.review_activity` have no row (recorded as handled).

The rows of `card.changed` are not run by a poll event: the status journal (`core/status_journal.py`) evaluates them when
a write or a restore finds the card's status changed by a human (the change is recorded in the run's history first, so
a project that drops these rows still has it recorded). The other actions of a `reconcile.subject` row run with the
event, once; its `status(...)` actions run after the handlers of a run that owes its card a status, and only they are
repeated while it is owed, so a write that fails stays owed. A run owes the restore only while the project has a row
for the phase it ended in with `status(restore_intent)`; when that row's predicates no longer hold, the debt is
settled. `status(restore_intent)` does nothing until the run has ended (a row that also ends the run does it with the
phase change first: its restore waits for the row of `reconcile.subject`). In a row's `do`, `status(...)` runs before
the first action that changes the run's phase (`deliver`, `follow_pr`, `decline`).

Predicates: `unanswered_threads(min:int)` open review threads whose last comment is not the owner's, count >= min;
`live_run(kind:str)` a run of that kind is not over for the subject; `status_is(name:str)` the card's status equals the
project's named status (`intent`: any status of a card nobody works on yet; `closed`: the card is closed); `merged` the run's PR is merged; `merge_final` the merge was made by this run and no stacked merge
is owed; `card_has_new_pr` the event's PR is not yet held by any run of the card; `base_equals_head` the PR's base and
head commits are equal (nothing to merge; `origin/<base>` is read in the project clone); `human_change` the journal judged the card's last status change as made by a
human.

Actions (each does its named operation and chooses nothing): `deliver`, `record`, `follow_pr`, `decline`,
`enqueue(kind:str)` (a queue kind), `dequeue`, `owner_item(reason:str)` (`stop_run`: the question about a human change of the status; `no_intent`: a run that ended
and has no status to give back), `cleanup`, `resume`, `retarget`, `sync`,
`start_role(role:str)`, `status(op:str)` with `op` one of `write` (the event's status goes over the human change), `recompute` (the run takes the
card as it shows; the next event's status goes over it), `restore_intent` (the run that ended gives the card the
status of the claim back) and `hold` (the run's status writes wait until the item is closed or the card moves again;
the merge is never held, it recomputes). `write`, `recompute` and `hold` act on a human change, so only a row the
journal evaluates (`card.changed`) has them. The names and
their callables are registered in `core/reactions.py`; the handlers bind the bodies, and an entry with no body bound
fails when a row using it is evaluated.

## Reconcile timer
`singlepane reconcile` is the pass the timer runs, under the tick's lock and with the tick's stop on a merge into its own checkout: it re-checks every live subject through events and then starts the ready cards and runs the jobs as the tick does, so the timer loses nothing by the change. It re-checks every live subject through events, so an event that was
lost (a hook that did not fire, a machine that was off) is found from the state of the board and the forge. A new
generation makes each `reconcile.subject` a new event, so every reconcile checks the same run again; the same generation
is one event. The timer is the Hermes cron job `harness-tick`: the machine setting `reconcile_every` (minutes, 1–1440,
default 15, machine file only) is its schedule (`every <n>m`) and its script `harness-reconcile.sh` runs
`singlepane reconcile`; `singlepane timer` sets both (the job itself must exist; `timer --show` prints the schedule
read back from `hermes cron list`). The time of each reconcile is kept in `reconcile.json` beside the machine file;
`singlepane watch` runs one reconcile at once when that time is more than twice `reconcile_every` ago (the machine
slept through the timer).

## GitHub as a source (`singlepane watch`)
After a feed's ETag changes (and once at start) the watch reads, per GitHub repository, `gh pr list --state all
--author @me --search "updated:>=<cursor>"` plus every PR a live run holds (a merged PR is not in an open list), and
appends `pr.opened`, `pr.head_moved`, `pr.merged`, `pr.closed` and `pr.review_activity` events with ids taken from
the facts (PR number, head or merge commit, newest unanswered comment). No cursor: every open PR of the owner. The
cursor and the last head of each open PR are kept in `events/github-state.json` and move only after the events were
appended, so a crash re-reads the same window and repeats the same ids. `pr.review_activity` counts unresolved review
threads (GraphQL, paginated) whose last comment is not the owner's. The list is read in order of update; a page that
fills the limit moves the cursor to its newest update and the next page starts there, so a long list is read to the end.
A GitHub that does not answer, an answer that is not JSON, a GraphQL answer with `errors` or missing parts, or a page
that cannot be completed leaves the cursor where the last complete page put it and appends `reconcile.subject` for the
live runs of the project (the same generation for the whole outage). A read that failed is made again on the next
pass though GitHub then answers 304, and the ETags are learned before the initial read, so a change in between is not
lost. A repository that cannot be named at start is asked again and reconciled meanwhile. The events of these kinds have no handler yet: they are recorded as handled.

## Commands
`singlepane events run` handles the inbox (and tries the given-up events again); `events list [--json]` shows each event with its state (`pending`, `done`,
`retry`, `given_up`, `unknown`); `events show <id>` shows one event with its retry row. `singlepane reconcile`, the tick and
`kanban sweep` append a `reconcile.subject` of a new generation for each run that is not over and, for the first two,
each intent of the owner's queue in the queue store (subject `queue:card:<n>` or `queue:epic:<name>`, no run: the handler reads a card entry's card in the tracker and drops the entry from the queue when the card is closed;
an unreachable tracker changes nothing; the planning decides what starts), and dispatch; `reconcile` and `tick` are the same pass (`tick` also takes `--dry-run`); `kanban deliver` appends its
own `board.task_done` and dispatches the run's key only; the board hook appends the finished task's event and
starts `events run` detached.

## Tracker status journal and human changes
A run keeps the writes of its card's status in its own file (`core/status_journal.py`), so singlepane's writes are told
apart from changes made by people during the run:

- `intent_at_claim`: the card's status at the claim (for a local delivery, read before the executor's claim moves the
  card). A run that ends without a merge (`DECLINED`, `NO_CHANGES`, `SYNCED`, `PREPARE_FAILED`) puts the card back to
  it, once (`status_restored`); a local delivery gives it back by releasing the executor into it. A run without it
  (started before the journal) leaves the status untouched and opens the owner item `status:no-intent`. Only a card's
  own run ends its card: a sync or a fix run of an open pull request (`kind` `sync`, `fix`) gets neither the restore nor
  that item. A status write or restore to a card the tracker confirmed deleted (`read_card` says `NotFound`) is
  skipped (`skipped`); a card that cannot be read and is not confirmed deleted is `deferred` as before.
- `status_write`: `{pending_status, previous_status, event}`, stored before each write and cleared after it;
  `last_written_status` is set after. A marker still there belongs to an interrupted write, and the next write reads the
  tracker: it shows `pending_status` (the write landed: confirmed), `previous_status` (it did not: cleared, the status is
  recomputed) or another status (a human change). A card that cannot be read at that moment is not written and its
  marker is not replaced (`deferred`): the write waits until the tracker can be read.
  A local delivery's claim has no run file yet, so its marker is `runs/<id>.claim.json`, stored before the executor's
  claim and judged the same way by the next start (confirmed, lost, or a human change); the run takes the decision into
  its history. The merge write is owed (`status_owed`) in the same write as `phase=MERGED`, and a human change that
  came before the merge is recorded and asked about too, without holding the merge.
- A human move to the intent (`ready`, `idea`, To Do, or the project's `takeable`/`idea` events) or a close (rows of
  `card.changed`, above) opens an owner item `status:<status>:<n>` ("stop run X?"; `n` counts the run's human changes, so each one is a question of its
  own) and holds the run's status writes; the run never stops itself. The hold ends when the item is closed, or the
  card is moved again. A run that ended while held keeps its restore for the answer. A human move to another execution
  status is recorded and the next event's status is written over it. The `merged` event (`statuses.events.merged`) is
  always written.
- A write that must land (the merge's, and the restore of a run that ended) is owed until the tracker has it: the run
  keeps `status_owed` or stays unrestored, and the reconcile sweep includes it even when its phase is over, so a
  restart or a tracker that was down does not drop it.
- `history: [{at, event, before, after, by}]`, `by` being `singlepane`, `human` or `unknown`; an event name with a suffix
  (`:confirmed`, `:lost`, `:human`, `:race`) is a decision about the write of that event. Human changes and races are
  listed by `singlepane status`.

The journal covers every path that writes the card's status: the project's generic status move (`kanban_run.move`), the
GitHub projection (`projection.process`, with its gate and stored state kept), and the local delivery (its claim stores the
intent; its finish and the restore go through the handoff port, with the journal around them).

Known limit K1: the tracker has no conditional write ("set the status only if it is still X"). A card changed by a human
between our read and our write is overwritten, and nothing shows it afterwards: the read-back sees only our own status.
What the journal can see is a change that lands after our write and before our read-back (`:race`, by `unknown`), and the
next event, which finds the card differing from `last_written_status` and treats it as a human change. The change itself
is not prevented.
