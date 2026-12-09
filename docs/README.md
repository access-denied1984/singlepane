# Harness

The harness runs one tracker card at a time on the Hermes Kanban board and does what the board does not: it
makes the worktree, runs the project's checks, pushes the branch and opens the pull request. The writing and the
review are sessions of Hermes profiles, one profile per subscription account (`claude-personal`, `claude-work`,
`codex`); the harness is a deterministic program and does not run a model itself.

One codebase, one set of rules for every project. Differences between projects (tracker, delivery target) and
machines (accounts, paths, owner channel) are configuration, not separate rules. An instance runs on the machine
that holds the repository: work repositories on the work laptop, home repositories on the home server. Both
instances share the same subscription accounts.

## One card on the Kanban board

`singlepane kanban start <project> <N> [--on <run>] [--on-pr N[,N]]` runs one tracker card on the board. The harness
makes the worktree on the PR branch (from the target, from a parent run's PR branch, or from open PRs given with
`--on-pr`), runs `prepare`, copies `AGENTS.md` into it, chooses who writes and who reviews, and creates the board
task for the writer's profile. Any account may do either role: the writer is the open pool under the least
pressure (`governor.pressure`), the reviewer the least busy open pool of another client family (Claude writes,
Codex reviews, and the other way round), else another pool of the same family (the project's reviewer role `pool_rule`: `other_account`, the default;
`least_busy` lets each be the least busy open pool whatever the other's). `--worker` and `--reviewer` name
profiles and override the choice. The card's body has a "Who does what" list with the role file of each profile.
The writer hands off with `kanban_request_review` to the reviewer's profile, which answers with
`kanban_request_changes` or completes the task. When the task is done, the shell hook `kanban_task_completed` (`singlepane hook board-done`, in every worker
profile) starts `singlepane kanban sweep` in the background, which runs `verify` on the head; a failure goes back to the worker as a child task (at most twice, then the owner), a pass
pushes and opens the PR with the project's labels and reviewers. A blocked task (`kanban_block`) is reported to
the owner once. State: `<git dir>/harness/kanban/<run>.json`; the run id is `<key>-<number>`.

Review remarks on our own open PR: `singlepane kanban fix-pr <project> <PR>` assesses every thread and fixes on the
PR branch. Once the board task is done and the project check passes, the push, the replies and the new review
request go out by themselves and the owner gets one line; a thread the writer left undecided waits for the
orchestrator, which records its verdict and runs `singlepane kanban publish <run>`.
`singlepane kanban list [--json]` lists the runs (the singlepane desktop plugin reads it); `show <run>` prints one.
`singlepane kanban history <project> <N>` prints the card's ordered history as JSON, read-only (`singlepane/core/task_history.py`): board attempts, review requests and returns, completions, sessions, checks, PR, merge and QA verdicts, each with a stable id, evidence and safe details. Fix and sync runs join only by their saved PR URL, board tasks by task id, sessions by board, task and run; a missing or ambiguous source is listed under `incomplete`.

`singlepane history task|review <project> <number> [--after CURSOR] [--limit N] [--question ID]` prints one page of the read-only history of a card (the events above) or of a colleague PR review (`singlepane/adapters/github/review_history.py`: each registered draft and its outcome, with the session that registered it when the launcher named one). It answers `{"ok": false, "error": ...}` for a project the machine does not have (`unauthorised_subject`), a card or PR with no record (`unknown_subject`), a cursor over a history that changed before it (`stale_cursor`), a cursor or limit that is not valid, and a question no event carries (`question_not_found`). A task question is a board block (its event id); a review question is the approval key `harness:post_review:<pr>@<head>`. Text is cleaned of control characters and capped. Nothing is written, sent or run; the Desktop plugin shows it under `GET /api/plugins/singlepane/history/<kind>/<project>/<number>` in the History tab. A step whose session is `known` and names the profile that ran it shows an **Open session** button. A click calls the stock Desktop `host.openSession(id, {route, awaitHydration, forceResume, expectHistory})` with the route `(connection serving the plugin, profile)` taken from the Desktop's agent roster; the plugin API is served by the gateway that owns the board, so that connection is the owner of the stored dialogue. A profile the roster does not list as reachable on that connection (a remote profile whose name also exists locally included) answers "not available on this gateway" on the step and opens nothing. A step with a missing or ambiguous session, or a session without a recorded profile (every colleague review today), has no button and says why under Details. A failed or unsupported open shows its reason on the step; a newer click owns the report. The button never sends a message and never starts a new chat.

`singlepane discussion task|review <project> <number>` prints the draft of a separate discussion with an orchestrator about a card or a colleague PR review as JSON, read-only (`singlepane/core/discussion.py`): `{ok: true, profile, source, subject, starter}`. The profile is the project's `discussion_profile` (its file in the config repository or the machine file), else the machine file's top-level `discussion_profile` (`source` says which); a name is a plain Hermes profile name. It answers `{"ok": false, "error": ...}` with the reason for a project the machine does not have (`unauthorised_subject`), a subject the history cannot read (`unknown_subject`), no profile anywhere (`no_profile`, the detail names the setting) and a profile name that is not valid (`bad_profile`); the active conversation is never a fallback. The starter is one short sentence naming the subject; nothing of the history is copied into it. The Desktop plugin serves it under `GET /api/plugins/singlepane/discussion/<kind>/<project>/<number>` and shows **Discuss with the orchestrator** in the History tab, with or without an orchestrator in that history. A click (one at a time: a rapid double click makes one draft) resolves the profile in the Desktop's agent roster on the connection serving the plugin (a profile it does not list as reachable there opens nothing and says so), calls `host.newChat(route)` for a fresh draft, and places the starter with `host.composer.setDraft('new', starter)` only when `getDraft('new')` reads it back; otherwise the starter is shown to copy. Nothing is sent, no existing chat is touched, no run or board file is written.

Roles: `roles/worker.md`, `roles/reviewer.md` and `roles/qa.md`, section "On the Hermes Kanban board"; a profile reads the role
its card names for it. A pool is a `[pools.<name>]` table in `harness.toml` with `profile = "<Hermes profile>"`; a
pool without a profile takes no cards. The architect is the
skill `architect` of the default Hermes profile (design in a dialogue, cards written to the tracker after the
owner's yes); the critic role is `roles/critic.md`.

Rules that answer observed failures:

- A worker after `NO_GO` first states the root cause and rereads the affected module, then changes code.
- A worker does not edit its own red tests while making them pass, unless a reviewer found a flaw in them.
- A reviewer reports every finding in one pass. Round 2 sees only the fix diff and its own previous findings; a
  new `must` there is allowed only where the fix broke something that worked.
- The round limit is code: the shell hook `singlepane/core/review_cap.py` (`pre_tool_call`, matcher
  `kanban_request_changes`, in every worker profile) allows the task's rounds of changes (the project's reviewer role
  `round_limit`, written into the task body as `Review round limit: N`) and then tells the reviewer to complete the
  task: GO, or a verdict of the role's list with its open findings (`escalate` in the `default` preset). Where a
  verdict leads is the workflow's `[roles]` table (`defaults/workflow.toml`): a role's `on.<verdict>` names a role,
  `deliver`, `end` or `owner`. No step blocks a board task. A `route` role (the `orchestrator` of `default`) runs on a
  board task of its own that `kanban_run.deliver` creates from the previous result: the run, the previous result and
  its findings are in the body, and the role completes it with `metadata.verdict`. `owner` opens an owner item and
  the run waits for the owner; `deliver` goes on to the PR with the findings in its Notes; a role target starts that
  role's task (the writer gets a new task with the findings). A completion of the writer or the reviewer without a
  verdict of its role (none, or one its list lacks) is a failed attempt: the role runs again until its `round_limit`,
  then its `on_limit` target; a completion with only `approved_commit` is the reviewer's first positive verdict. The
  owner's item carries a question: the answer resumes the run (`item_gate.resume`). A verdict is stored as a decision on
  the head it was given for (`metadata.head`, else the worktree's HEAD), which is what `merge.requires` reads; a role's
  `pool_rule` picks its profile (`least_busy` leaves nobody out, `other_account` leaves out the writer's pool). A card
  run starts with the first two enabled chain roles; the roles after them, `route` roles and `event` roles start where
  a verdict or an event names them (the merge condition's `on_reset` is an event today). `core/blocked_hook.py` reacts
  only to blocks made outside the process.
- The role `qa` of `default` (worker → reviewer → qa; `stand = true`, `qa_role.py`): the reviewer's `go` and the
  orchestrator's `accept` lead to it. Its check takes a lease from port `stand` through `qa_role.RoleQa` (the lease store
  and the recovery after a restart, unchanged), makes the board task with the scenario, and releases the lease when the
  task ends with a `pass`, a `fail` or no verdict; it completes with `metadata={"verdict": "pass"|"fail", "head": <head>,
  "evidence": [...]}`. The result counts for that head: one for another head is dropped and the check starts again on the
  current one. `fail` goes to the worker. Whether `pass` gates the merge is `[merge] requires`: the shipped value is
  `[["reviewer:go", "qa:pass"], ["orchestrator:accept", "qa:pass"]]` (a pair that names a role the project's roles lack
  is dropped from the shipped value only). A PR whose group lacks only such a role's result on its head starts that check
  (an `accept` given on the open PR, a push). A project that wants the check after the merge sets role `qa`
  `trigger = "route"` (no `after`), the reviewer's `on.go` and the orchestrator's `on.accept` to `deliver`, a `requires`
  without `qa:pass` and `[merge] after_merge = ["qa"]`: once the PR is merged the run stays `MERGED` while each listed
  role checks the merged target, in the detached checkout of exactly that commit that goes with the list; a role that
  holds a stand takes its lease for the check and releases it when the check ends, and a negative verdict follows the
  role's `on`. A clean merge of the base that keeps the other roles' approval carries no result of this role to the new
  head, and a push while its check works gives that check up (the lease is released, its result is never applied).
- A result may change cards: `metadata.card_edits` is a list of `{"op": ...}` tables, written through the tracker port
  (`core/card_edits.py`; any role may return them): `narrow {card, title?, body}`, `create {title, body, labels?,
  blocked_by?, queue?}`, `link {card, blocked_by: [card]}`, `close {card, reason: completed | not_planned}`. A role's
  `requires_edits` lists, per verdict, the operations the verdict needs; in `default` `separate_card` needs a `create`
  and `split_done` a `narrow` and a `create`, and a result without them is a failed attempt (retried until
  `round_limit`). A `create` that names no `blocked_by` or `queue` takes the project's `card_edits.blocked_by`
  (`current`, the card of the run, or `none`) and `card_edits.queue` (`after_current`, `end` or `none`: the place in
  the owner's queue). `split.mode` (`ask` by default, or `auto`) says whether the edits wait for the owner's Yes
  (`approvals.gate`, action `split`) or are written at once.
- A worker that finds its card too big finishes with the verdict `split`; in `default` it leads to the `architect`
  role (a `route` role, `defaults/roles/architect.md`), whose `split_done` or `refuse_split` leads back to the worker.
  Nothing blocks a board task for a split.
- Deterministic checks (lint, types, affected tests) run before any model review.

## Cards that start by themselves

What starts first when a slot frees is the project's `[queue]` workflow table (`singlepane/core/queue_rule.py`,
`singlepane workflow show`): `rule` (`kinds_then_order`), `kinds` (the order of the kinds, default `pr_fix,
comment_reply, colleague_review, card, epic`; a kind left out never starts), `tiebreak` (`queue_order` | `oldest`),
`intake` (`off` starts nothing new for the project) and `sources` (the kinds the detections may add entries for).
The tick reads each project's sources (PRs to fix, ready cards of the queue's card and epic entries), syncs them into
the machine's queue store (`queue.json` beside `controls.json`, which also holds the owner's queue as `card_intent` / `epic_intent` entries that a sync never removes) and sends `queue.changed` / `slot.free` events; their
handler starts what `queue_rule.next` picks, reserving through the store's lock, within the machine's and each
project's `max_active`. Until a layer sets `[queue] kinds`, the owner's `policy.priority` of `controls.json` is the kind
order. A project whose events wait on a lock another process holds, or that has reached its limit, leaves the others
starting.

Colleagues' work is detected into the same store (`singlepane/core/queue_sources.py`) when `sources` names the kind,
and started when `kinds` lets it (`LAUNCHERS` of `cli.py`, one launcher per kind). `colleague_review`: one entry per head of an open PR of a colleague,
ref `<PR>@<full head SHA>`, so a head is never queued twice. The project's `[colleague_review]` workflow table sets
`select` (`requested_reviewer`, the default: the owner is a requested reviewer | `any_open_pr` | `team`: a requested team
the owner belongs to; his own PRs, a bot's and drafts are never taken) and `on_head_change` (`supersede`, the default: the
queued entry of a PR is replaced by the one of its new head | `keep`: the old one stays and the new one is added).
`comment_reply`: one entry per comment written to the owner (the rules of `comments_to_me`), ref
`<number>#<comment id>` (`#r<id>` for a review comment); the first pass of a project only sets the starting point
(`comment-replies.json` in its state directory).
A started `colleague_review` entry is a review run on the Hermes board like a fix (`kanban_run.review_pr`): it holds a slot
and the account of its profile (`[colleague_review] profile`, else the least busy eligible account as for a card; a pinned
profile still has to be open, allowed to work and below its concurrency, or the start fails), its role text is the file
`[colleague_review] role` names in the config repository (empty: the prompt of the cron job `pr-review-colleagues`), and the
agent registers its draft with `review-draft --run <run id>` and the full head SHA; the tick asks the owner and posts after the Yes as
before (approval `post_review`). The run ends only when its own draft is registered and live (waiting for the owner's
answer, or answered): a finished board task with no such draft, one whose draft the cron job registered, or one dropped
unanswered (an unreadable draft, a head that moved) waits for the owner.
The cron job `pr-review-colleagues` and the entries review the same heads, so only one of them is on. `singlepane queue
adopt colleague-reviews` moves a machine over once (`singlepane/core/queue_adopt.py`): it pauses the job and reads back
that it is `paused`, then names `colleague_review` in `[queue] sources` of the machine file (read back through a fresh
load), then removes the job. A crash before the read-back leaves the source off; a crash after it leaves the job paused
and the next run finishes. A pause that does not read back, an unreadable jobs file, or a review role text that cannot be read (a `role` file that
is missing, or an empty `role` while the job has no prompt) stop the command with exit 1 before anything is changed. An
empty `role` means the job's prompt is the role text: the command saves the prompt unchanged as
`colleague-review-role.md` beside the machine file and names it as `role`, so the removal loses nothing. A project
that sets its own `sources` (in the machine file or in the config repository) keeps its other sources and gets
`colleague_review` added in a machine override; a multi-line `sources` array is replaced whole. A second run on an adopted machine does
nothing and says so. Pending drafts in the review drafts file are kept and are posted after the owner's Yes as before.
Before the move, and for a machine that has the job: while a project
names `colleague_review` in its `[queue] sources`, its entries do the review and the cron job stays paused: the switch
`review_colleagues` resumes the job only for a project that does not name the kind, every tick pauses a job that is on
while nobody wants it (it never resumes one the owner paused), and a `colleague_review` start pauses it first and fails
when the pause did not take, before the head is claimed. The job is one for all projects: while any project keeps its reviews
with it (the job on for that project, the kind not in its `sources`), the job stays on and the entries of every other project
fail their start (the alarm names it) and are tried again; the project on the cron job keeps working. A head is taken once besides: a start claims it (`claims.json`
beside the pending drafts, under a lock) and is refused when a live draft of the head is registered, when the cron job
already writes its draft files (`<PR>-<sha>.md|.json`), or when another start holds it; the run's own draft files are
`<PR>-<sha>-board`. The one overlap left is a cron run that was already going when the owner named the kind in `sources`:
its draft replaces the run's pending one, so the owner is asked once. A draft whose project has `review_colleagues`
switched off after it was written stays pending and unasked until the switch is on again. A start that stopped before its board task exists is finished by the next one. The entries of a kind start only while the
job of that kind is on (`pr_fixes`, `review_colleagues`, `comments_to_me`); off, they stay queued.
A started `comment_reply` entry pins its comment through `comments_to_me.corkboard_pin` (no agent, no slot; a failed
`hermes corkboard add` fails the start and the entry is tried again). The job `comments_to_me` pins only the tracker's
notifications: the comments on GitHub are pinned by the entries alone, so `comment_reply` is one of the default `sources`
(a project that lists `sources` itself must name it to keep these pins). The pin key is the comment's id, so a comment is pinned once.

`singlepane tick [--dry-run] [--limit N]` is everything the harness does by itself, in one idempotent pass: first
delivery (the sweep), then the ready cards of the owner's queue: tracker epics and single cards in the order the
owner set them in the desktop tab (`controls.json` beside the machine config, `singlepane/core/controls.py`;
`singlepane controls show|set`). Every trigger calls it and nothing else: the hook `kanban_task_completed`
(`singlepane hook board-done`), the owner, a timer. Queue order first; inside an epic each card after the cards that block it (`blocks` relations, ties by number); a cycle leaves its cards out
and is told to the owner once (`tick-cycles.json`). A card is ready
when it is to-do, assigned to the owner of the API key, has no run and no open PR, and every card that blocks it is
closed or has an open PR: it then starts stacked on those PRs (`--on-pr`). Nothing waits for a review or a merge.
At most `--limit` (2) runs are active at once. When the blockers' branches do not merge, the card still starts: the merge is left in progress in the worktree and
the card's body tells the worker which merge conflicts and which merges to finish first. A card that cannot start for
another reason is reported to the owner once and skipped until `next-skipped.json` in the harness state directory
is edited.
A PR belongs to the card named in its branch or title (`sc-<n>`, `acme-<n>`). Blockers come from the
tracker's `blocks` relations.

The plan is built from a neutral port (`singlepane/core/planning.py`) that the project's tracker client hands out
(`planning_port(project)`; the adapters are `forgejo_plan.py`, `issues_plan.py` for GitHub Issues (`docs/github-issues.md`) and the `plan.py` of a tracker plugin): card numbers, epic membership,
blocker edges, tags and normalized availability, so the same graph gives the same order and the same wait reason
(`skipped`, `busy`, `failed`, `cycle`, `external-blocker`, `blocked`, `stack`, `live`, `not-ready`, `owned`, `batch-waiting`, `invalid-form`, `inaccessible`)
on any tracker; `tick --dry-run --json` lists them in `waiting`. The planner is the one place that decides which
cards are ready, and reads each card once. A card with a live step (the neutral `Card.live`: the card's live-check line says anything but none, a missing line counts
as a step) is held back as `live` by a delivery that cannot run one (`local`). A card with open blockers is decided by the project's delivery
(`delivery.py`), which keeps all pull-request data: a PR delivery admits it when every open blocker has an open PR
and those PRs form one stack, and hands the PR to stack on back inside the plan; the tracker and the planner never see
a PR. What a project may do is its own setting, `delivery`: `push` and `pr` start and deliver (a tick applies the
PR stack rules to both, as it always has), `local` (below) merges into the local target branch, `preview` (e.g. `projects/acme.toml`) only shows the plan: even a real tick
runs no sweep, no `gh`, no start, no write, no stack sync, no comment pinning for it, and no PR list or missing `gh`
answer ever grants a start. The manual `singlepane kanban start`, `fix-pr`, `publish` and `deliver` refuse such a project
before touching the tracker or the pool, the manual `sweep` leaves it out, `show`, `list` and `blocked` still read it, and
the machine file can replace a `delivery = "preview"` of the project file only with the `local` delivery (no remote, no PR), never with `push` or `pr`. Nothing but this setting decides it. The machine-wide parts of a pass are not tied to a
project and keep running: the doctor (a read-only look at each tracker; `gh auth status` only when a project
delivers by PR) and the colleague-review job (off by default, GitHub only).

## Local delivery of a single card

`delivery = "local"` (`singlepane/core/local_delivery.py`, tracker side `handoff.py`) takes one allowed card without a live
step, works it on the board and, after the project check, merges it `--no-ff` into the local target branch; the Git remote
is never touched (no fetch, no push, no PR, no `gh`: nothing stands in for the local base). It is enabled by a machine
file only, for an isolated test configuration: `projects/<name>.toml` cannot set it, a project file's `preview` can be
replaced by it, which is how a production project is enabled (a machine-file change, reversed by removing it), and its `target` is a plain branch name, not `release-*`.

- Start (a tick or `singlepane kanban start`, which refuse `--on`/`--on-pr`): the card is read and must be open, free,
  takeable and without a live step; it is claimed for the executor `harness:<run>` before any worktree, branch or board
  task exists. A claim lost to another executor (a `/task` session) leaves nothing behind; two starts of one card meet at
  a per-run lock and make one run. A start that fails before a board task exists (the worktree, `prepare`) removes what it made, gives the claim back to
  the pool and, when it cannot, says so; a failed `prepare` keeps its run file for the owner.
- Deliver (sweep): the board task is done and the worktree clean; the card is still held by the run and has no live
  step, checked before the project check and again before the merge (else `WAITING_OWNER`); every commit above the target carries `Task: <ID> #<N>` and passes the repository's
  `commit-msg` hook (else a fix task to the worker, at most twice, then the owner); the project check passes on the head;
  then under `<git common dir>/integration.lock` the main tree must be clean and on the target (else the run waits and
  the owner hears it once) and `git merge --no-ff -m "Merge <ID> #<N>: <name>"` runs. A conflict is aborted at once and
  goes back to the worker as a merge of the target into the task branch (the check runs again on the new head); a merge
  git refuses (the hook) stops with the owner, the tree clean.
- Status: after the merge the run is `STATUS_PENDING` and the card is finished by `handoff.finish` (for a project with a status table: the executor is
  released into the status the project's `merged` event names, e.g. `done`). A stop between the merge and the status is settled from Git: the next pass
  finds the head merged in the target and finishes the status without a second merge. A failed write never frees the card
  (READY) or finishes it (DONE): the run stays `STATUS_PENDING`, the owner hears it once, the same call repeats.
- A card with a live step is taken like any other. Its live check is the step `qa` (below), by the runbook's table:
  a changed delivery path (the project's `deliveries`) → the step before the merge, then `merged`; none → the
  owner's Yes (`approvals.gate`, action `merge`, bound to the head) before the merge (the run holds the card meanwhile),
  then the step on the merged head, and `merged` only after its `pass`. A card without a live step ends `merged` as before. A batch is delivered by it too (below).
- Who commits and where it goes are project settings (`projects/<name>.toml`, next to `delivery` and `target`):
  `commit_author` (`Name <email>`; the harness commits and merges as it, else as the machine's `identity`) and `remote`
  (a remote's name or empty, the default: none; the local delivery never touches one). A hook reads both with
  `singlepane project-setting <project> remote|commit_author`; wiring a repository's own `.githooks/pre-push` to it is a change in
  that repository. The stand of the step is a `stand` table with the
  adapter's name (`adapter = "none"` or `"allocation_server"`) and its options (`url`, `token_file`, `policy`, `scope`,
  `resources`, the create request's `initialResources`). The old `allocations*` and `allocation_*` keys are gone: a
  project that still sets one is refused at load (unknown key). `singlepane doctor` lists the runs still inside the
  old step `qa` (a step the role did not make; it is finished by the same code) and is green when none remains.
  The lease of the stand is kept by the port layer (`ports/stand_leases.py`), not by the step: it is stored on the run
  attempt as `{idempotency_key, state: requested | allocated | released | unconfirmed, lease_id?, lease_until?, head}`, the
  key and `requested` before the allocation request and the answer after it, so a restart repeats an unanswered request
  under the same key and asks the stand for the status of a stored lease (active: used again; gone: released, then a new
  key; unknown: routed). A release is `released` only on the stand's read-back; an unconfirmed one stays recorded and is
  routed once. Both go to the workflow target `[workflow.stand] on_unknown` (`owner`, the default and only value now:
  an open owner item of the run with the lease evidence, closed when the stand confirms the release).
- `harness/tests/live/rehearse_local_delivery.py <sandbox repo API> <token file>` rehearses all of it on a throwaway
  loopback Forgejo and a temporary Git repository with a bare `origin`, with readback of the merge, the status, the
  journal and the remote's refs (it refuses a non-loopback API).
- A tracker plugs in by `handoff_port(project)` (`look`, `claim`, `release`, `finish`; `forgejo_local.py` is the Forgejo
  adapter, independent of the planning adapter); a tracker without it cannot run a local delivery.

## Delivery grouping

Whether the cards of an epic are delivered as a group is a workflow setting (`singlepane workflow show`; layers as for the
other workflow keys: the shipped preset, `[defaults.workflow]`, the project's `[workflow]`):

- `[workflow.delivery] grouping = "epic" | "none"` (default `epic`). `epic`: a member attempt is merged into the epic's
  group branch. `none`: one card per delivery; no group, no group branch (`local_delivery.batch_of` returns no batch).
- `[workflow.grouping] order = "epic" | "number"` (default `epic`): the order members merge into the group branch, the
  epic's order (its blockers, ties by number) or the card number. A member whose earlier open member is not in the group
  yet waits; a closed member does not hold the next. With `number`, blockers among the open cards that contradict the
  card numbers would make the members wait for each other, so such a group is refused before any merge (a closed
  blocker is not compared): keep the two in agreement. The open card last in the merge order delivers the group.

The member merge (`group_delivery.merge_member`, run by `local_delivery.merge_into_group`) takes the group's own lock
(`<git-common-dir>/group-locks/group-<branch>.lock`), then: the group head must be an ancestor of the member's head and
equal to the expected head when the caller names one; the ref moves by `update-ref <ref> <new> <old>`, so a head that moved
meanwhile moves nothing; membership is read back from the ref (`in_group`); no status is written. A member of another group
and a group whose branch is checked out in a worktree are refused. A group head that went ahead of the member goes back to
the member's worker as a merge of the group branch into the member's branch.

The group head is delivered by its last card (the open card last in the merge order) through the ordinary
`kanban_run.deliver`, from its worktree on the group branch, once every other member is in the group or closed
(`local_delivery.group_problems`): the commits above the target carry a member's `Task:` line; the project check runs
once on the head; `[merge] requires` is read on the group head like on a PR head (`local_delivery.group_condition`,
`approver = run`: a result counts for the head it names, a head that moved gets `after_push` and `on_reset` once); the
project's table of deliveries decides `plain`, `before` (the step `qa` on the head, the merge after its `pass`) or
`after` (the owner's Yes before the merge, the step after it) for the whole group (a QA block of the epic or any card).
The merge is one `--no-ff` merge of the checked SHA under `integration.lock`, with the group ref read again inside it: a
ref that moved merges nothing and the new head is checked. A negative result of a checking role (not the writer or the
reviewer, whose results are routed when their board task is read) follows that role's `on.<verdict>` route with the group
head and its cards as findings, once per result. After the merge the roles of `merge.after_merge` run as for any run, and
the cards are finished in the group's order (`local_delivery.settle_group`): each member's status goes through the
journal of the member's own run and is read back, the run of a member whose card reads back closed ends `MERGED`, and a
stop in the middle is finished by the next pass from Git and the tracker (the head found merged, only the missing
statuses written, no second merge or check); a merge that awaits its step `qa` finishes the cards after the step passes.

## Local delivery of a batch

An epic is a card that has subtasks, not a status: its own status follows them (`idea` before any is started, `in-progress` once one is started or closed, `done` and closed when everything it waits for is closed; `Workflow.settle`). A batch is an epic: its subtasks are the members, and the order is the Forgejo `blocks` relations (ties by number); the
last member is the one that carries the batch to the target. It is not a second strategy and not a second queue: the
same `delivery = "local"`, the same `tick` / `kanban start` / `kanban sweep`, the same planner, the same card form.
There is no batch status, no header line and no check task: membership is read from Git (a member is in the batch when
its `Task: <ID> #<N>` commits are on the batch branch), the claim stays with the member's own run until the delivery.
A project that does not deliver locally never sees it, and a production project stays a `preview` (no start, no sweep, no write) until the machine file sets `delivery = "local"` for it.

- Planning. A card with a live step is taken like any other. The last member is not ready (`batch-waiting`) until every
  other member is in the batch or closed; a blocker that is in the batch counts as settled.
- Start (`local_delivery.batch_of`, before any claim or worktree). A member's worktree is cut from the batch branch's
  head (the branch is created from the target when it is missing), not from the target. The last member works in a
  worktree on the batch branch itself (no `-b`); a failed start never deletes that branch.
- Sweep, a member (`local_delivery.deliver_member`, `group_delivery.merge_member`). The commits above the batch branch
  carry `Task: <ID> #<N>`; there is no project check; under the group's lock the merge is `commit-tree` and
  `update-ref <ref> <new> <old>` (a head that moved moves nothing); a batch that went ahead goes back to the worker as a
  merge of it into the task branch; the member counts as in only after the readback of the ref (`in_batch`). The run ends
  `IN_BATCH` and keeps its claim.
- Sweep, the last member (`kanban_run.deliver`, `local_delivery.integrate`). The project check runs once per head on the batch head; the merge into
  the target is one `--no-ff` merge of the tested SHA under the lock with the batch ref and the main tree checked again
  inside it (clean, on the target); then `merged` on every member, each read back (`local_delivery.settle_group`). Mode by the
  runbook's table, with the paths of the project's `deliveries` table (`*.md` never counts): no QA block in any card →
  `merged`; a QA block and a changed delivery path → the step `qa` on the batch head after the final tests, the merge only
  after its `pass` for that head; a QA block and no delivery path → one `approvals.gate` question (action `merge`,
  settings in `controls.json`) naming the head; on Yes it merges, the step runs on the same head and, on `pass`, every
  card is `merged`; on No the run ends `DECLINED` with nothing merged. While a step runs, the run stays `RUNNING` (before)
  or `STATUS_PENDING` (after the merge) with `waiting`; a `fail` before the merge goes back to the worker with the
  evidence, after it to the orchestrator (`WAITING_OWNER`, the cards stay with the run).
- Partial failures. A stop after the merge is `STATUS_PENDING`; the next sweep finds the head merged in Git, computes the
  mode from what the merge brought and writes only the missing statuses: no second merge, no second test run, no second
  step before the merge.
- The step `qa` (`qa_role.py`, the check of the role `qa`; local, batch and checkpoint deliveries use it too) is the same for every project; the core knows no game or server. The scenario is the `## QA` block of the card: the epic's block first, then its members' in the batch's order (a card in no batch: its own). The harness asks the project's server for an
  Allocation for the time of the step (the `stand` table's `url` and `token_file`: `POST /allocations`, a
  heartbeat `POST /allocations/<id>/heartbeat` on every pass, `DELETE /allocations/<id>` when the step ends; a project
  with no `stand` asks none), creates a board task for the role `qa` (`roles/qa.md`), run by the least busy open pool's profile,
  one that is not the run's or the batch's author or reviewer when another is open, with the scenario, the head and the Allocation, and takes
  `kanban_complete(metadata={"verdict": "pass"|"fail", "sha": <head>, "evidence": [...]})` from it. The result is bound to
  the head and the stage it was asked for: another head, another stage, a head that moved while it ran or a lease the
  server no longer knows void it (the next pass starts a new step; an old result is never reused); a task that ends
  without a verdict is an error, never a pass. Which resources the Allocation holds, and cleaning them up, is the
  server's. The decision on a `fail` is the orchestrator's. See `harness/live-batch-scenario.md` for the block.
- `harness/tests/live/rehearse_batch_delivery.py <sandbox repo API> <token file>` rehearses the plain batch on a throwaway
  loopback Forgejo and a temporary Git repository with a bare `origin`, through the public commands only (`tick
  --dry-run --json`, `kanban start`, `kanban sweep`, `kanban show`): a preview project that never starts, and a plain
  batch with a status that fails after the merge (it refuses a non-loopback API). The live-check modes are covered by the
  unit tests (`test_batch_strategy.py`, `test_group_delivery.py`, `test_qa_role.py`) on fakes of the board and
  the server.

## Cutover of a project to the queue

A project goes from its manual cycle to the harness in two separate acts: the code is laid out (every project file and
machine file keeps `delivery = "preview"` or its old value, so nothing acts), and the owner enables it by his own
decision. The enabling is a machine-file change (`delivery = "local"` for an isolated test project;
a production project's `projects/acme.toml` stays `preview`; the machine file replaces it with `local` only, config.py) together with the queue in
`controls.json` and the work mode; nothing else changes.

- Back to the manual path: take the project's queue intents out of the queue store (`singlepane controls set '{"queue": [...]}'`, or `singlepane stop`) and wait for the
  active runs (`singlepane kanban list`) or stop them (`stop.running = "stop"` and `singlepane stop`); the cards, the
  claims, Git and the leases are never reset. The same CLI then starts and delivers by hand (`kanban start`,
  `kanban sweep`). A project of another delivery keeps its own path.
- The push rules of a hook: `singlepane project-setting <project> remote` prints the remote's name (an empty line: none, a
  push is refused) and `commit_author` prints `Name <email>`. A hook must read both from there, refuse a push to any
  remote other than the named one, and compare `git config user.name` / `user.email` with the author it read; the project
  registers on the machine in `[projects.acme]` (`repo`, `key`) for the command to know it.

## Installed versions

The command does not run from the clone it delivers into: a merge there would change code under running steps. Each
version of singlepane is the tree of one commit with its own venv under `~/.local/share/singlepane/versions/<commit>/`
and is never changed after it was installed; `~/.local/share/singlepane/current` is a symlink to the one that runs, and
the command (`~/.local/bin/singlepane`) is a symlink through it. `singlepane install` (with pip or without) and
`singlepane update` install the clone's HEAD as a version beside the running ones (`--clone` of `update` names another
clone); the first install makes it the running one and writes the `.pth` file naming `current`, so `import singlepane`
works from anywhere. With pip, `install` first removes the distributions that would shadow it (the old `agent-harness`,
an editable `singlepane` of the clone). The plugins and gateway hooks are linked through `current`, so they follow the
version that runs and not a tree that is pruned later.

The venv of a version sees the site directories of the python that installed it (recorded in `layout.json` and passed
on by later installs), so a tracker adapter or a package installed there is found by every version.

After every merge into the clone the versions came from, the next version is installed beside the running one, and
`update.apply` (shipped `between_runs`; layered like every workflow setting) says when it becomes the running one:

- `between_runs`: when singlepane is idle, checked by the tick (before anything else) and right after the merge. Idle
  means no `events.hold` lock of any subject is held, no other tick, reconcile or `events run` process works, and no
  board task of a live run is `running`: the last task of each run that is not over, a QA task without a verdict, the
  task of a role waiting after the merge, and what a merged run still owes. A board, a task or a run file that cannot be
  read counts as busy. A switch is one atomic rename of `current` over the old link.
- `manual`: the version is installed and never switched to; `singlepane update --switch` switches (when idle).

Every tick, reconcile and `events run` holds a shared lock (`activity.lock` beside the sweep lock) for its whole life; a
switch takes it exclusively while it checks and renames, so no pass starts in between. A process that started from the
version just replaced starts over from the command with the same arguments and lock. What a tick starts (the inbox
runner, the hooks, the scheduled `events run`) is started from the installed command, which runs the version that is
current at that moment.

The three newest versions are kept; the running one and the waiting one are never removed.

## Tracker columns

The project's `[statuses]` table (`projects/<name>.toml`) names the column slug per event, and the harness moves the
run's card there: `started` (run begins), `pr_open` (PR opened), `fix` (a review asked for changes: `fix-pr`),
`published` (fixes pushed), `merged` (the sweep sees the PR merged; the run's phase becomes `MERGED`). Done is set by
the owner after testing. A blocker in the `merged` column counts as settled for `tick`. A failed move is
printed and never stops a run; a tracker without `set_status` is skipped.

## The orchestrator

A blocked board task fires the shell hook `kanban_task_blocked` (`singlepane/core/blocked_hook.py`), which wakes an
agent with the skill `harness-orchestrator` through the gateway's webhook route `kanban-blocked`, with the kind of
block (`question`, `repeat`): only blocks made outside the process reach it, since no role blocks its task. The open
findings of a reviewer at the review limit go to the `orchestrator` role, a board task of its own that ends with a
verdict. The agent answers the technical questions of writers, gives a card it cannot finish to another account and
unblocks it; splitting a card is the
architect's; the owner gets a message only for product meaning, money, keys or infrastructure. A run that crashed (a gateway restart) is
restarted by `deliver` up to 3 times without any agent. `deliver` never forwards an agent's own question to the owner.

## Delivery target and stacked pull requests

The target is project configuration: `master` on a home server; at work the newest `release-*` branch on `origin`
(after a fetch; highest version in the name, commit date as tie-break), resolved at the start of a run.

Where merging needs a PR with approval, the next card does not wait for the previous PR: `--on <run>` cuts the
branch from `origin/<PR branch of the parent run>` (the parent must be in `PR_OPEN`); `--on-pr 455,456` (by hand
only) branches from the lowest open PR and merges the others in; `tick` never does that, it starts a card with
several open blocker PRs only when they form one stack and branches from its top (`delivery.top_of_chain`). While the parent is not merged the child's PR opens with
base = the parent's PR branch and the line `Stacked on <parent PR url>` in its text. Review goes bottom up.

## Limits

`singlepane status [--json]` reads every pool's windows from the provider and says whether it is open (an endpoint pool shows `up` or `down` instead of percents), without
spending a model turn. `--json` is `{"pools": [...], "runs": [...]}`: `runs` has one row per live run
`{run, project, card, step, since, expect, attempt}` (the step the run's record holds, what it waits for, its last
attempt), and `status` prints a line for each. While no agent works on a run, its last board task's title starts with
`[<step>]` (for example `[merge_wait] SP-21 ...`); the prefix goes when an agent starts or the run ends.

- Claude Code: `CLAUDE_CONFIG_DIR=<account> claude -p "/usage" --output-format json`; parse "Current session:
  N% used" (5 hours) and "Current week (all models): N% used".
- Codex: `codex app-server` over stdio JSON-RPC: `initialize`, `initialized`, then `account/rateLimits/read`
  → `rateLimits.primary` (5 hours) and `.secondary` (week): `usedPercent`, `resetsAt`.

A pool is open when its 5-hour use is below `five_hour_max` (85%), its weekly use is below `weekly_max` and at
most the elapsed fraction of the week plus `weekly_buffer`. The pool is closed when the plan runs on credits
(Claude extra usage, Codex credits), which cost money. `singlepane report [--days N]` turns the journals of past
runs into tokens per 1% of each window per pool and model.

A pool with `kind = "endpoint"` (a local model, see `machine.example.toml`) has no windows: it is open while
`GET <check_url>/models` answers 200 within `check_timeout` seconds (default 5), else closed with "endpoint not
answering". `concurrency` (default 1 for this kind) keeps the planner from giving it a task while that many run,
the writer and the reviewer of an active run each holding one; `roles` limits it to some of worker, reviewer, qa.

Past its plan window a Codex account goes on drawing paid credits, with both windows still filled in. The setting
`credits = "deny" | "allow"` (shipped default `deny`; `[limits] credits` for the machine, `credits` in a `[pools.<name>]`
table for one pool, the pool's own winning) decides whether such a pool may run: `deny` closes it until the used window
resets (`closed: plan limit used, resets 07:45 UTC; credits not allowed`), `allow` keeps it open while credits remain
(`open on credits`). A reached spend control closes the pool under both values; an unknown value stops the settings
load. `status`, the limits widget and the pool choice show the windows, their reset times and this state; none of it
is an alarm. A reply without rate limits stays an error and an alarm. Claude accounts' extra usage is unchanged.

## State

The tracker owns the tasks and the decision records; Git owns the code. The harness keeps only operational
state in `<git common dir>/harness/`: `kanban/<run>.json` (run state) and the old `journal.jsonl` that `report`
still reads.

## Configuration

One harness, one configuration on every machine. The settings come from the config repository: its folder is
named by `HARNESS_CONFIG` or by `config_repo` in the machine file (the variable wins). Without one the harness
refuses to start and says what to set. `harness.toml` in the config repository holds what is the same everywhere:
pools (accounts), tiers and limits. The machine's own `~/.config/singlepane/machine.toml` holds only what is
local: the owner channel and the projects whose repositories live on that machine (their names and tokens never go
into `harness.toml`). Per-project settings that are not machine facts live in `projects/<name>.toml` of the config
repository; the machine file's `[projects.<name>]` overrides any key of it and adds the repo path, token file and
commit identity. The layers, lowest first: `harness.toml`, `projects/<name>.toml`, the machine file; tables merge
key by key. See `machine.example.toml`.

`[review] other_account` in `harness.toml` chooses what happens when no pool but the writer's is open:
`"prefer"` (the default) puts the reviewer on the writer's own pool, `"require"` starts nothing until another pool
opens. The limit gate holds for every pool either way; `singlepane tick --dry-run` prints "reviewer on the writer's
account: no other pool open" for the fallback. Any other value is a configuration error.

### Project commands run by the harness

Per project:

- `prepare`: a shell command run once in a new task worktree before the worker starts (install, build), with
  the harness's own network. A worker's sandbox may have none.
- `verify`: a shell command run on the task's HEAD before the PR is opened. A failure goes back to the worker
  (at most twice, then the owner). `{base}` in either command is replaced by the task's base branch.
- `regenerate_on_conflict`: a list of `{paths = [glob, ...], command = "..."}` (default empty). A merge of a base into a
  PR branch (stack sync, a fix run's moved branch, the stacked PRs of a new card) whose conflicting paths all match
  an entry is finished without a worker: one side of those paths is taken, the entry's command runs in the worktree
  (for example `pnpm install --lockfile-only`), no conflict marker may remain, the merge is committed and the
  project check runs before the push. Another conflicting path, a failing command or a failing check goes to the
  worker as before.
- `on_run_end`: a list of shell commands (default empty) run in a run's worktree when the run ends (merged, declined
  or removed), at least once, so each must be safe to run twice (for example `docker compose down`, `nx reset`); then the
  processes of the worktree are stopped. Timeout, retries and the cleanup of a deleted card's runs are workflow settings:
  `limits.run_end.timeout`, `limits.run_end.retries`, `reconcile.orphans`, `orphans.on_unsafe` (docs/events.md, "Run end
  and deleted cards").
- `areas`, `labels`: PR reviewers and labels by the touched paths (`singlepane/core/pr_rules.py`).
- `notes`: appended to every worker brief (how to run the tests, local quirks).

A Forgejo project can set `api` to its tracker repository's API base (`https://<host>[/<prefix>]/api/v1/repos/<owner>/<repo>`),
independent of the repository's Git remote. When omitted, the API is derived from `origin` as before. `token_file`
is the project's issue token, not its Git credential. Both the harness and the task CLI use the same transport:
HTTPS with system trust plus `ca_file` (or `FORGEJO_CA_FILE` / `~/.config/forgejo/ca-file`), direct access only for
loopback or an exact match in `FORGEJO_DIRECT_HOSTS` / `~/.config/forgejo/direct-hosts`, and SOCKS5 otherwise
(`FORGEJO_SOCKS` / `~/.config/forgejo/socks`). Redirects are errors; connection failures and truncated
responses are retried for GET, never for a write.

A project that uses a tracker plugin sets `tracker = "<name>"` and whatever settings that plugin documents. A plugin
may read, for example, a workspace id, a project id, a `token_file` (an API key file, machine file) and an optional
`api`, and may wait out its API's rate limit (HTTP 429, Retry-After); these are examples of one adapter, not a
contract of every plugin. Trackers are plugins: a tracker is a factory registered by name
(`@tracker.register("linear")` on `factory(project) -> tracker`, see the docstring of `tracker.py` for the
methods). The machine file lists the modules (`trackers = ["~/.config/singlepane/trackers/linear.py"]`); an entry
is a `.py` file, a directory with an `__init__.py` (its parent goes on `sys.path`, the package is imported by its
folder name) or a dotted module name (`"my_company.linear"`); anything else is an error naming the entry. The core
names no tracker. Such a module runs with the harness's rights: list only your own.

A tracker adapter that is not Forgejo is a separate package (it imports only `singlepane.api`); importing it
registers its name, and the machine file lists it under `trackers`. Its tests run apart from the core suite.

## Owner channel

The machine file's `[owner] channel` says where owner messages go; agents send theirs with `singlepane notify
"<text>"`, never by another path.
- `desktop` (the work laptop): a message that wants something from the owner becomes a pin on the corkboard
  plugin's pane in Hermes (`hermes corkboard add`, its link, one pin per text); pure info (`▶️`, `ℹ️`) only goes
  to the log, the board shows it anyway.
- Any other value is a `hermes send -t` target, e.g. `telegram` on a home server.

Questions with options are pinned by the orchestrator with the `corkboard` tool, `reply_to` the board task. The
owner's button posts `Owner decision: ...` on the task; a comment does not resume a blocked task in Hermes, so the
default profile's `on_kanban_dispatch_tick` hook (`singlepane/core/owner_decision.py`) unblocks every blocked task
with such a comment after its latest block, and the worker reads the answer.

## Owner controls

`controls.json` (machine file, not git) holds what the singlepane tab sets (the owner's queue lives in the queue store; `doctor` reports a `queue` key still left in the file): the jobs the agents do by
themselves (`review_colleagues` switches the `colleague_review` entries of the queue; on a machine that still has the cron job `pr-review-colleagues` it is also paused and resumed with the switch unless the project's `sources` name `colleague_review`, then it stays paused, and `queue adopt colleague-reviews` removes it;
`pr_fixes`, `comments_to_me`, `stack_sync`) and per action `ask` or `auto` (merge, post a review, publish fixes,
open a PR, move a card). `ask` pins a Yes/No question on the corkboard and the action waits for the next pass
after his answer (`singlepane/core/approvals.py` reads the answer from corkboard's database); wired so far: opening
a card's PR (after the check, which is not run again), publishing fixes on our PRs, and merging an approved,
green PR of ours that sits on the release branch (a merge commit of that head; `gh pr merge --match-head-commit`).
The job `stack_sync` (`singlepane/core/stack_sync.py`, each `tick` while the mode is not paused): every open PR of
ours whose base moved on gets the base merged in, lowest PRs first, with the project check before a fast-forward
push; never a rebase or a force push. A conflict or a failing check becomes a board run for a worker
(`kanban_run.sync_pr`, kind `sync`), pushed once checked. An approved PR is synced only when GitHub needs it
(behind a base that requires it, or in conflict).
The job `comments_to_me` (`singlepane/adapters/github/comments_to_me.py`, each `tick`, also while paused: it only reads) pins
on the corkboard the tracker's comment and mention notifications. What people write to the owner on GitHub (a mention, a
comment on his PR or issue, a reply to his review comment; a review comment on his PR stays with `pr_fixes` while that is
on) is pinned by the `comment_reply` entries of the queue. The first pass only sets the starting point.
Reviews of colleagues' PRs (job `review_colleagues`: the `colleague_review` entries of the queue, or the cron `pr-review-colleagues` until the machine is adopted): the agent writes a draft
(`.md` to read, `.json` to post) and registers it with `singlepane review-draft`; each tick asks the owner through
the approval `post_review` (`singlepane/adapters/github/colleague_reviews.py`). A Yes posts exactly the draft at the head it
was written for; a No drops it; a moved head drops it unposted until the next review.
GitHub events without a webhook: `singlepane watch` (`singlepane/adapters/github/watch.py`) runs as the user service
`harness-watch` (`~/.config/systemd/user/harness-watch.service`, `ExecStart=env -u PYTHONPATH
singlepane watch`, `Restart=always`). It asks GitHub for the owner's notifications and each
project repository's events with `If-None-Match`; an unchanged feed answers 304, which does not count against the
rate limit, and a changed one runs `singlepane hook board-done` (one tick under its lock). The interval is GitHub's
`X-Poll-Interval` (60 s now). `If-Modified-Since` is not used: measured 2026-11-19, it got 200 every time and
spent the limit. Stop it with `systemctl --user disable --now harness-watch`.
`singlepane stop` sets `[queue] intake = off` in the machine file (the machine's `[defaults.workflow.queue]` and each
project table of the file that sets `intake`) and `singlepane start` sets it back to `on`. What running work does is the
project's `[stop] running`: `finish` (default) lets running runs end, `stop` ends them through the single-card stop
(`core/workers.py`). There is no Stop all: a board task is never blocked by Stop. Tasks the old Stop all left blocked
with its reason are unblocked once by the next tick (or `start`) and the `stopped` field of `controls.json` is dropped. `singlepane tracker epics|cards <project> --json` feeds the queue picker.

## Work modes

`singlepane mode show|set` says when `tick` may start new cards, switched by the owner with the work-mode panel
in the singlepane tab (or by asking in a chat): `nonstop` (every free slot, up to `--max-active`), `window`
(`--start`/`--end` local time, one card at least `--every` minutes apart), `pause`; `--today` lasts until midnight,
then the mode before returns. Started cards always finish. The mode is a machine file (`mode.json` beside the
machine config), not git (`singlepane/core/modes.py`).

## Health and failures

Every failure the harness gives up on reaches the owner as a ⛔ message through the owner channel
(`singlepane/core/alarms.py`); when the channel itself refuses, a desktop notification and
`~/.hermes/logs/harness-alarms.log` take it. Each real `tick` runs `singlepane doctor` first
(`singlepane/core/doctor.py`): owner channel, default model (cached an hour), webhook route (signed probe),
GitHub login, worker hooks, tick timer (the cron job `harness-tick`, which runs `singlepane reconcile` every
`reconcile_every` minutes; `singlepane timer` sets it), GitHub watch, the desktop tab's copy, blocked tasks nobody answered for
15 minutes, live runs on the old batch path (a warning), tracker. A failed blocking check stops new cards; the tab shows the last pass.

## Tests

`python3 -m pytest -q tests` checks our logic on fakes. The fakes copy what the live systems answered;
`HARNESS_LIVE=1 python3 -m pytest -q tests/live` checks those contracts against the tracker, GitHub and Hermes
(read-only, one corkboard pin dismissed at once). Run it after a change at a boundary and before Start after an
update of Hermes; a failing contract means the matching fakes are wrong too.

A test that runs longer than 120 s fails with its traceback and the stacks of the other threads, and the run goes
on (`pytest-timeout`, in the `test` extra: reinstall it in an older environment). `PYTEST_TIMEOUT=<seconds>` or
`--timeout=<seconds>` changes the limit on a machine (0 turns it off); a test that needs longer marks itself with
`@pytest.mark.timeout(<seconds>)`. The method is `signal`: it needs `SIGALRM`, and it cannot stop a call into C code
that never checks for signals.

The engine names no workflow, node, edge, interrupt or role of the shipped schemes outside its registries.
`tests/engine/test_renamed_schemes.py` checks it by running: it replaces every such name of the shipped settings with a
generated one (also the names inside conditions, such as `result('reviewer')`), runs a flow of each shipped scheme
(`task`, `task local`, `epic`, `epic local`, `pr review`, `pr comments`) to its end with fake agents on both sets of names,
and requires the same journal shape. A new literal of a shipped name in `decide` or `interpret` fails it; no test reads
source text.

The list of private names (`tests/test_deny_terms.py`) is not in the repository: it is the file `deny_terms.txt` in
the machine folder (`~/.config/singlepane/`), one term per line,
compared case-insensitively as substrings. `SINGLEPANE_DENY_TERMS=<file>` points to another file. A machine without
the file skips the check; `SINGLEPANE_DENY_TERMS_REQUIRED=1` makes a missing file a failure (set it in the project's
`verify`).

### Structured `[statuses]` (card process as data)

A project whose `[statuses]` has `events`, `definitions` and `form` tables (e.g. `projects/acme.toml`) gets a
`tracker.WorkflowForgejo`: `build(project).workflow()` returns the `forgejo_workflow.Workflow` that runs the table
(`set_status`, `claim`, `release`, `set_body`, `create`, `rename`, `set_parent`, `block`/`unblock`, `takeable`,
`reconcile_labels`). Its ordinary `close`, `create`, `edit` and `rename` are refused, a comment cannot start like a
claim, release or owner-word marker, and a run's `set_status(number, status)` goes through the guards. A change that
stops midway raises `PartialTransition`; the same call again finishes it and adds nothing to the journal. Labels
are written only by `reconcile_labels()`. Other projects keep the flat form and the plain `Forgejo` client.
