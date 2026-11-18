# Harness

The harness runs an epic end to end with separate Claude Code and Codex sessions: an architect designs, a
critic checks the design, an orchestrator leads the work, workers implement one task at a time, reviewers
check each diff. It is a deterministic program and the only loop: no session waits for another, the harness
runs one turn of the right session per event and reads its structured result. This file is the protocol;
the code follows it.

One codebase, one set of rules for every project. Differences between projects (tracker, delivery target)
and machines (accounts, paths, owner channel) are configuration, not separate rules. An instance runs on
the machine that holds the repository: work repositories on the work laptop, home server repositories on the
home server. Both instances share the same subscription accounts.

## One card on the Kanban board (current path for task cards)

`harness kanban start <project> <N> [--on <run>]` runs one tracker card on the Hermes Kanban board instead of
the task loop below. The harness makes the worktree on the PR branch (from the target, or a parent run's PR
branch), runs `prepare`, copies `AGENTS.md` into it and creates the board task for profile `worker`; the
worker hands off with `kanban_request_review` to profile `reviewer` (another model family), which answers with
`kanban_request_changes` or completes the task. When the task is done, `harness kanban sweep` (cron
`harness-kanban-sweep`, no agent) runs `verify` on the head; a failure goes back to the worker as a child task
(at most twice, then the owner), a pass pushes and opens the PR with the project's labels and reviewers.
A blocked task (`kanban_block`) is reported to the owner once. State: `<git dir>/harness/kanban/<run>.json`.
Roles: `roles/worker.md`, `roles/reviewer.md`, section "On the Hermes Kanban board". The epic flow below
remains for the architect's design of an epic until it moves to the board too.

## Roles

| Role | Does | Decides | Tier |
| --- | --- | --- | --- |
| architect | Designs the epic: the Epic and its task cards with contracts, a before → after table (each entity of the request → the file, table or interface where it physically appears) and, for every extensible part, how a second variant is added without changing the core. Short session. | Contract and scope, together with the critic. | strong |
| critic | Gets only the owner's epic text and the created cards, never the architect's reasoning. Finds cut corners: old behaviour under a new name, hardcode where the epic asks for extension, requirements without a card. Checks the delivered result against the epic at the end. | Blocks the start until `APPROVE`. | strong, other model family than the architect when available |
| orchestrator | Leads the epic: dispatches tasks in order, answers workers' technical questions within the contract, accepts or rejects a task, records decisions that set a precedent on the Epic. | Technical choices inside a contract. Never forwards a question of its own level to the owner. | standard |
| worker | One task in its own worktree: red test from the card, code, affected tests, review to `GO`, commit. | Everything inside the card's contract. | standard |
| reviewer | One review of the task diff; a project reviewer as well where the project names one for the changed paths. Read-only. | `must` / `nit`; a `nit` never blocks. | standard |
| owner | — | Product meaning, money, keys and infrastructure, a dead end after the architect. | — |

Each role's definition is `roles/<role>.md`: its frontmatter names the tier, the preferred model family, the
reasoning effort per event and what the role may write; the body is its instructions. Effort starts at the
role's base and rises on the events its frontmatter names (a revision, a second review round, a
rejection). Tiers map to models in the machine configuration; the starting values are measured per role
(review rounds, rejections, critic findings, limit spent) and changed only on those numbers.

Escalation goes one level at a time: worker → orchestrator → architect (with critic) → owner. A question
answered by a lower level never reaches a higher one.

Rules that answer observed failures:

- A worker after `NO_GO` first states the root cause and rereads the affected module, then changes code.
- A worker does not edit its own red tests while making them pass, unless a reviewer found a flaw in them.
- A reviewer reports every finding in one pass. Round 2 sees only the fix diff and its own previous
  findings; a new `must` there is allowed only on changed lines. After two `NO_GO` rounds the task goes to
  the orchestrator.
- Deterministic checks (lint, types, affected tests) run before any model review. Reviewer lenses
  (`agents/reviewer-*.md`) are not used by default; one is added when a replay over past PRs shows the single
  reviewer misses a defect class.

## Epic lifecycle

```
DESIGN ──► CRITIQUE ──► RUN ──► FINAL_AUDIT ──► DELIVER ──► DONE
   ▲  └───────┘  ≤2 rounds, then the owner
   └── a contract change from RUN (only the changed cards go back to the critic)
```

After `APPROVE` the workers start at once; the owner gets the plan as a notification and can pause
(`harness epic pause <id>`: the epic stops before its next step; `resume` goes on from there).

The architect returns cards as data; the harness makes each card a tracker issue whose body ends with
`Epic: #<n>` and `Depends on: <ids>`, edits it on a revision, and posts the Epic (outcome, scope, before →
after, decisions, out of scope) as a comment on the epic's issue. Task ids are `<KEY>-<issue>`. The critic
runs in another account than the architect when one is open, so its session shares nothing with the design.

The harness works through a queue of epics and single tasks, one at a time. A single task is an epic of
one card: when the owner's card already has the card layout, the architect is skipped and the critic checks
the card alone (one short turn) before the worker starts; otherwise it goes through the full design.

Tasks run one at a time:

```
queued → dispatched → working ⇄ (question | review) → submitted → accepted → integrated
                                                          └─ rejected → working
```

Delivery: the epic has its own branch `epic/<id>` cut from the delivery target; accepted tasks merge into
it. The epic branch goes into the target only on the owner's command after the final audit. The target is
project configuration: `master` on the home server; at work the newest `release-*` branch on `origin` (after a
fetch; highest version in the name, commit date as tie-break), fixed for the epic at its start. A newer
release appearing mid-epic is a notification, never a silent retarget. A merge conflict goes to the
orchestrator, which has the worker update its branch.

## Turn results

Every role ends its turn with one JSON object that matches its schema; the client validates it (Claude
Code `-p --json-schema '<schema>' --output-format json` → `structured_output`; Codex `exec --output-schema
FILE`). An invalid or missing result is asked for once more, then the task becomes `BLOCKED`.

```jsonc
// architect
{"status": "DESIGNED", "epic": {...}, "tasks": [{...}]}       // cards as data; the harness writes the tracker
{"status": "REVISED",  "tasks": [{...}], "change": "what changed in the contract"}
{"status": "QUESTION", "question": "...", "options": ["..."], "recommendation": "..."}
// critic
{"status": "APPROVE"}
{"status": "MISMATCH", "items": [{"card": "ACME-122", "requirement": "quote of the epic", "problem": "..."}]}
// orchestrator — one action per turn
{"action": "DISPATCH", "task": "ACME-121", "brief": "..."}
{"action": "ANSWER",   "decision": "...", "record": "decision and why, 1-3 sentences for the Epic, or null"}
{"action": "ACCEPT",   "task": "ACME-121"}
{"action": "REJECT",   "task": "ACME-121", "remarks": ["..."]}
{"action": "ESCALATE", "to": "architect | owner", "question": "...", "options": ["..."], "recommendation": "..."}
{"action": "EPIC_DONE"}
// worker
{"status": "REVIEW_REQUEST", "range": "epic/ACME-120...HEAD"}
{"status": "DONE", "branch": "...", "sha": "...", "red_runs": ["quoted line"], "affected": "summary line",
 "unclear": "..."}
{"status": "QUESTION", "question": "...", "options": ["..."], "recommendation": "..."}
{"status": "BLOCKED",  "reason": "...", "evidence": "quoted output"}
// reviewer
{"verdict": "GO | NO_GO", "findings": [ /* agents/reviewer-output.md lines */ ]}
```

A worker never starts a reviewer itself: it asks with `REVIEW_REQUEST`, so every launch passes the budget
governor and the harness enforces the round limit. `DONE` without a `GO` recorded by the harness is refused.

## Messages between sessions

Sessions never see each other's transcripts. What passes between them is a turn result or a brief built
by the harness from tracker records, each with a fixed shape (`harness/schemas/<role>.json`) and a size cap
the harness checks (a longer one is sent back to be shortened):

| Message | Holds | Cap |
| --- | --- | --- |
| brief (orchestrator → worker) | the card, the decisions that concern it, the paths it names | the card's size + 1 KB |
| question / blocked (worker → orchestrator) | the question, options, recommendation, quoted evidence | 1 KB |
| answer (orchestrator → worker) | the decision, the record line if any | 0.5 KB |
| done (worker → orchestrator) | branch, commit, red lines, affected-tests line, open points | 1.5 KB |
| findings (reviewer → worker) | `agents/reviewer-output.md` lines | 4 KB |
| handoff note (orchestrator → its successor) | phase, current task, promises, recorded decisions, risks, next step | 2 KB |

- A worker's turn ends only with `REVIEW_REQUEST`, `DONE`, `QUESTION` or `BLOCKED`. Progress reports and
  "waiting" do not exist: a long action is waited for inside the turn. A turn that ends without a valid
  result is resumed by the harness ("continue") and never reaches the orchestrator.
- The orchestrator wakes only on a routed event, and its turn input is that event plus the snapshot, not
  the worker's or reviewer's session. It never asks a worker for status: the harness state is the status.
- Cached prefixes: a resumed session keeps its own context, so a turn adds only the new message; nobody
  rereads the epic per event.

## Routing

| Event | Next turn | Checkpoint |
| --- | --- | --- |
| `epic.start` (owner) | architect | |
| architect `DESIGNED` / `REVISED` | critic (only the changed cards on `REVISED`) | |
| critic `MISMATCH`, round ≤ 2 | architect | |
| critic `MISMATCH`, round > 2 | owner | |
| critic `APPROVE` | orchestrator; plan notification to the owner | ✔ |
| `DISPATCH` | harness creates the worktree from the epic branch, starts the worker | |
| `REVIEW_REQUEST` | reviewer: round 1 a new session, round 2 resumed with the fix diff | |
| reviewer verdict | worker | |
| second `NO_GO` | orchestrator | |
| worker `QUESTION` / `BLOCKED` | orchestrator | |
| `ANSWER` | worker (resumed) | ✔ |
| `ESCALATE` → architect | architect → critic → orchestrator → worker | ✔ |
| `ESCALATE` → owner | owner channel; the epic waits | |
| worker `DONE` | orchestrator | |
| `ACCEPT` | harness merges into the epic branch, updates the tracker | ✔ |
| `REJECT` | worker (resumed); after two rejections `ESCALATE` | |
| `EPIC_DONE` | critic, final audit | |
| audit `APPROVE` | owner: report and the delivery command | |

## State

- The tracker owns the Epic, the tasks and the decision records; Git owns the code. The harness keeps only
  operational state in `<git common dir>/harness/`: `state.json` (slots, mailbox, epic phase, the fixed
  delivery target) and `journal.jsonl` (every event, for recovery after a crash).
- Tracker cache: at the epic start the harness reads the Epic and its cards once. Agents never query the
  tracker: cards come in their prompts. Every tracker write is a harness action derived from a turn result
  (the architect returns cards as data, `ACCEPT` becomes a status change, a decision record is posted on the Epic),
  written to the tracker first and to the cache second. At each checkpoint the harness compares `updated_at`;
  an outside edit becomes an event for the orchestrator with the diff. When the tracker is down, writes queue.
  The cache is dropped after the epic and can be rebuilt from the tracker at any time.

A slot:

```json
{"id": "w-7", "role": "worker", "client": "codex", "pool": "codex", "model": "...", "session_id": "...",
 "worktree": "...", "branch": "task/ACME-121", "epic": "ACME-120", "task": "ACME-121",
 "status": "running | waiting_answer | waiting_budget | closed",
 "context": {"tokens": 81000, "window": 200000, "pct": 40},
 "review_round": 1, "reject_count": 0, "turns": 9, "created": "...", "last_event": "..."}
```

Context use comes from the session stream (Claude `usage` per turn, Codex `token_count`), never from the
model's own estimate.

## Rotation and handoff

At each checkpoint the harness checks the orchestrator's `context.pct`. Above the threshold (about 55%):

1. It asks the orchestrator for a handoff note (≤ 2 KB): phase, current task and its state, promises made
   to workers, decisions with the place each is recorded, risks, next step. A decision without a
   `recorded_in` is refused: what the tracker does not hold is a defect, not something to hand over.
2. A new orchestrator starts from the harness snapshot (slots, mailbox, `git log` of the epic branch), the
   Epic from the cache and the note, and answers with an acknowledgement and its next step.
3. The old session is closed.

The state is complete when an epic survives a rotation at every checkpoint; that is how the harness is
tested. The same mechanism moves a worker whose context is full (note: done, left, last red or green run;
same worktree), replaces a crashed session (the note comes from the journal) and moves a session to
another pool.

Moving a Claude session to the other account: each `CLAUDE_CONFIG_DIR` keeps its own `projects/`; copying
`<account>/projects/<cwd slug>/<session id>.jsonl` into the other account's same directory lets
`--resume <session id>` continue there with the full context. A handoff note is the fallback.

## Budget governor

No limit window may be exceeded on any account: neither the 5-hour one nor the weekly one. Before every
turn, a resume included:

1. The role names a tier; the machine configuration maps tiers to `pool:model` candidates.
2. A pool qualifies when its 5-hour use is below the threshold (85%), its weekly use is at most the elapsed
   fraction of the week plus a small buffer, and the provider has not refused it.
3. Use is read from the provider, so the other machine's spend counts too; no turn is spent on it:
   - Claude Code: `CLAUDE_CONFIG_DIR=<account> claude -p "/usage" --output-format json` (0 turns); parse
     "Current session: N% used" (5 hours) and "Current week (all models): N% used".
   - Codex: `codex app-server` over stdio JSON-RPC: `initialize`, `initialized`, then
     `account/rateLimits/read` → `rateLimits.primary` (5 hours) and `.secondary` (week): `usedPercent`,
     `resetsAt`. A free rate-limit reset credit, when offered, is the owner's to spend.
4. Among the qualifying candidates a new session takes the pool under the least pressure, so the
   accounts fill up together and none hits its wall while another idles: the larger of the 5-hour use,
   discounted by the share of the window still to run (a window about to reset counts as nearly empty, its
   remainder burns anyway), against its threshold, and the weekly use against what the even pace allows now.
   Ties keep the tier order. A percent is not the same amount of work on every account (`harness report`
   measures tokens per 1%); the pressure compares percents as they are.
5. Every role may run on either client. Codex keeps a worktree's git directory read-only in its sandbox,
   so a Codex worker does not commit: its `REVIEW_REQUEST` or `DONE` names the message and the paths in
   `commit`, and the harness commits them (paths inside the worktree only, the project's identity, trailer
   and UTC), then checks the commits as for any worker. The reviewer goes to another client than the
   worker's first, the critic to another pool than the architect's.
6. A resume goes to its own pool; when that pool is closed the harness waits for the reset or moves the
   session to an open pool, whichever comes first within the configured wait.
7. No pool qualifies: the epic parks as `WAITING_BUDGET` with its pending step (the orchestrator's event or
   the worker's next turn, both on disk) and the time the pool reopens (a window's reset, or when the even
   weekly pace catches up), and the owner is told. `harness epic resume <id>` takes that step;
   `--wait HOURS` on `start`, `answer` and `resume` sleeps until the reopening when it is within HOURS.
   Every pick journals the usage it read; `harness report [--days N]` turns the journal into tokens per 1%
   of each window per pool and model, each token kind apart (the account's other use in the same span is
   counted in too; a temporary limit raise shows as a jump between spans).
8. A limit hit mid-turn (`rate_limit_event`, Codex `rate_limits`) sets `waiting_budget`; the same session
   resumes after the reset.
9. Never beyond the subscription: past the plan's limits both providers bill credits (Claude extra usage,
   Codex credits), which cost money. A Claude pool is open only while `/usage` says it runs on the
   subscription; a Codex pool only while `ordinaryUsageAllowed` holds and neither `rateLimitReachedType` nor
   `spendControlReached` is set. A Claude turn whose result carries a `fallback_credit`, or a Codex turn
   after which the pool reads outside ordinary usage (Codex reports no billing in the turn), stops the epic (`STOPPED`)
   and tells the owner; nothing resumes it automatically. The thresholds (85% of 5 hours, the even weekly
   pace) leave room for a turn in flight.

## Configuration

One harness, one configuration on every machine. `harness/shared.toml` (in the playbook, so it travels with
`git pull`) holds what is the same everywhere: pools (accounts), tiers and limits. The machine's own
`~/.config/agent-harness/machine.toml` holds only what is local: the owner channel and the projects whose
repositories live on that machine (work projects on the laptop, home server projects on the home server; their names
and tokens never go into `shared.toml`). The machine file is overlaid on the shared one: tables merge key by
key, so a machine can override one limit or one pool's binary. The example below shows both parts together.

Machine, `~/.config/agent-harness/machine.toml`:

```toml
[pools.claude-personal]  client = "claude"  env = { CLAUDE_CONFIG_DIR = "~/.claude" }
[pools.claude-work]      client = "claude"  env = { CLAUDE_CONFIG_DIR = "~/.claude-work" }
[pools.codex]            client = "codex"

[tiers]   # Codex names a family; the launcher takes its newest listed version
strong   = ["claude:opus", "codex:sol"]
standard = ["claude:sonnet", "codex:terra"]
cheap    = ["claude:haiku", "codex:luna"]

[limits]   five_hour_max = 85   weekly_buffer = 5   rotate_after_wait_min = 30
[rotation] context_pct = 55
[owner]    channel = "telegram:<chat id>"   detail = "full | minimal"
```

Project, `project.json` → `harness`:

```json
{"tracker": "forgejo | acmetrack", "target": "master | release-*", "affected_tests": "tools/test-affected --range {range}",
 "project_reviewers": [{"role": "addon-reviewer", "paths": ["addon/**"]}]}
```

### Project commands run by the harness

Per project in the machine file (see `machine.example.toml`):

- `prepare`: a shell command run once in a new task worktree before the worker starts (install, build), with the
  harness's own network. A worker's sandbox may have none. A failure never costs a worker turn: an environment
  fault (`ENOTFOUND`, `EPERM`, `command not found`, ...) parks the epic and asks the owner.
- `verify`: a shell command run on a task's HEAD before its DONE reaches the orchestrator. A failure goes back to
  the worker (after 3 failures the task is escalated). Without `verify` the orchestrator is told that nothing was
  verified: the worker's own checks are a claim, not a result.
  `{base}` in either command is replaced by the task's base branch (for example `nx affected -t lint test --base={base}`).

### Stops that ask the owner, and cost

- An environment BLOCKED, or the same BLOCKED twice in a row, stops the epic with a question to the owner instead
  of going to the orchestrator and the architect. The owner's answer reaches the worker through the orchestrator.
- A worker session whose turn re-reads more than 2.5M cached tokens is replaced; the new one gets the card, the
  branch's commits and the diff stat.
- Cards are checked by the harness before the critic: Cyrillic text, the project's `card_forbidden` words and
  `card_max_lines` send them back to the architect (at base effort, twice at most). A revision returns only the
  cards it changed. The owner's answers carry the rule that tracker text stays English.
- `epic_group = true` (project): the architect's design is created as an epic, a tracker group (in the AcmeTrack
  Tracker a label `Epic: <title>`; its cards carry the label); the owner's task gets no design comment. The
  epic's outcome and scope have no place in that tracker, so only the harness state keeps them.
- Role rotation: every role (architect, critic, orchestrator, worker) starts its session on the client after the
  one its previous session used (Claude, Codex, ...; kept per role in `<git dir>/harness/rotation.json`), so both do
  every role while the machine is tested. The critic additionally takes the client other than the architect's. The limits
  stay in charge: a client whose pool is closed or busier than 75% of what the governor allows is skipped. The
  reviewer is always of the other client. `harness compare [project]`: per worker, tasks done, review rounds,
  rejects, failed checks and tokens per task, then every role by who did it.
- `harness cost <epic>`: turns, tokens and cost per role (Codex reports no cost: shown as n/a).
- `harness epic start <project> <number> --group "<epic name>"`: the epic named there (AcmeTrack Tracker: the label
  `Epic: <name>`) has open tasks already written as cards; they become the tasks, in number order and with the
  tracker's `blocks` relations; the number only names the run. Items not written as cards are refused with their
  numbers. Forgejo has no such group.
- The AcmeTrack Tracker project settings: `tracker = "acmetrack"`, `workspace` and `project_id` (ids), `token_file` (the API
  key file, machine file), optional `api`. The adapter waits out the API's rate limit (HTTP 429, Retry-After).
- Trackers are plugins: a tracker is a factory registered by name (`@tracker.register("linear")` on
  `factory(project) -> tracker`, see the docstring of `tracker.py` for the methods). The machine file lists the
  modules (`trackers = ["~/.config/agent-harness/trackers/linear.py"]`); the core names no tracker. Such a module
  runs with the harness's rights: list only your own.
- `harness epic start <project> <number> --ids 21,20`: a queue the owner names; the cards run in that order
  (each waits for the one before). Works on any tracker, no group needed.
- Stacked pull requests (delivery = pr): where merging needs a PR with approval, the next card does not wait
  for the previous PR. `harness epic start <project> <n> --ids <card> --on <run>` starts a run on top of an
  earlier run `<run>` that is in `PR_OPEN`; anything else is refused. The branch is cut from `origin/<PR branch
  of the parent>`; the state keeps `parent` (the run id) and `parent_tip` (the parent branch's sha at that
  moment); `target` stays the release branch. While the parent is not merged the child's PR opens with
  base = the parent's PR branch and the line `Stacked on <parent PR url>` in its text. Each run knows only its
  parent, so a chain has any length. Review goes bottom up.
  `harness epic restack <run>` (also done by itself before delivery and in `finish`) brings the branch onto
  the parent's present state, parents first, rebasing in a scratch worktree (the main checkout is untouched):
  parent merged (squash too) -> `git rebase --onto origin/<target> <parent_tip> <branch>`, `push
  --force-with-lease` to the PR branch (lease = the sha the harness pushed last, so a foreign push is not
  overwritten), `gh pr edit --base <target>`; parent has new commits -> `rebase --onto <new parent tip>
  <parent_tip>`, `parent_tip` updated, same push. A conflict is aborted, nothing is changed, the run goes to
  `WAITING_OWNER` with the question (after the owner has settled it, `harness epic answer <run> done` retries).
  `finish` of a child is refused until the parent is `DONE`: merge and finish bottom up.

  ```
  harness epic start acme 31 --ids 31                 # card 31 -> run NT-31, PR #1 on release-2.4
  harness epic start acme 32 --ids 32 --on NT-31      # card 32 -> run NT-32, PR #2 on NT-31's branch
  harness epic start acme 33 --ids 33 --on NT-32      # card 33 -> run NT-33, PR #3 on NT-32's branch
  # review fixes land on #1: restack picks them up
  harness epic restack NT-33                              # NT-32 first, then NT-33
  # #1 is squash-merged: #2 is retargeted to release-2.4 and keeps only its own commits
  harness epic finish NT-31; harness epic restack NT-33; harness epic finish NT-32; ...
  ```
- `harness architect analyze|rework <project> (--group N | --ids 1,2) <instruction>`: one read-only architect turn
  on existing cards (roles `roles/architect/<mode>.md`, schemas `schemas/architect/`). `analyze` writes a report
  to `<state>/reports/`; nothing goes to the tracker. `rework` writes a proposal to `<state>/proposals/` (every
  card appears once: keep, rewrite, or a new card from a split). `harness architect apply <project> <proposal>`
  prints the plan (dry run); `--yes` applies it, refusing any card edited since the proposal unless `--force`.

## Owner channel

- Questions and reports go to Telegram through `hermes send -t telegram:<chat id>` (no agent turn, the
  Hermes gateway runs as a service on the home server; the laptop reaches it over Tailscale).
- `detail = "minimal"` (work projects): project, task ID, the question, the options and how to answer, no
  code, logs or card text. `detail = "full"` (home server): adds the epic, the task and the evidence
  (`file:line`, the failing test).
- Answers: the owner replies to Hermes (`12 B`); a Hermes skill turns it into `harness answer 12 B` on the
  instance that asked. CLI: `harness start <epic>`, `status`, `answer <id> <text>`, `pause`, `resume`,
  `stop`.

## Hooks in harness runs

The client hooks were written for interactive sessions. In harness runs the question tool does not exist
(a question is a turn result) and every turn ends with a result, so hooks split into two sets: those that
guard commands and output (both modes) and those that police interactive turns (interactive only).
Role sessions do not load the owner's personal layer (user `CLAUDE.md`, `~/.codex/AGENTS.md`, user hooks such
as Study App): their prompts are written by the harness, not the owner. The harness sets
`AGENT_HARNESS_ROLE=<role>` in every session it starts so user-level hooks can stay silent.

Claude Code role sessions run in `--safe-mode`: no `CLAUDE.md` of any level, no hooks, MCP servers or skills.
Automatic instruction loading is not reliable for this (a `~/.claude/CLAUDE.md` counts as a parent
`.claude/CLAUDE.md` for every project under the home directory and switches `AGENTS.md` off), so the
harness appends the project's `AGENTS.md` and the role to the system prompt itself. The project's guard
hooks do not run there; what they guard (explicit staging, no attribution, the commit identity) the
harness checks on the worker's commits before `DONE` reaches the orchestrator.

Every role session gets its own `HOME` (`<git common dir>/harness/home`, kept between tasks for caches),
and its commands lose `CLAUDE_CONFIG_DIR` and `CODEX_HOME` (Claude Code sources `CLAUDE_ENV_FILE`, which
unsets them, before each Bash command); the client itself still logs in from the account directory. A
project's tests and installers therefore cannot write the owner's `~/.claude*`, `~/.codex` or other
dotfiles through `~` or those variables. The commit identity and `TZ=UTC` come from the project
configuration as `GIT_AUTHOR_*`/`GIT_COMMITTER_*` and `TZ`. This is not a sandbox: an absolute path still
reaches the owner's files.
