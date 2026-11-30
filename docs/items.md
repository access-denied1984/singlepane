# Open items — contracts (annex to cards HAR.A–F), revision 6

Target repository file: `docs/items.md` (card A copies this annex there). Verified against `owner/singlepane` master
`42056c0`, the Hermes board database and GitHub on 2026-11-26 (§11). Critic round 1: MISMATCH (25), round 2: MISMATCH (partial + 5 new), answered here.
Owner decisions (2026-11-26): a thread resolved by somebody else closes its item; until the harness tab exists a
waiting item is announced by `harness notify`; every rule below that is not a safety or honesty invariant is a
setting (§12), including who accepts an agent's refusal and every language.

Scope: requests written on OUR open pull requests (by anyone except text the automation itself posted) and owner
decisions on the board tasks of live runs. Requests in other people's PRs and comments on tracker cards are out of
scope of these cards (a separate card after A, see the cards file).

## 1. Item record
`<state dir>/items/<subject>.json` — `{"subject": str, "items": [Item]}`; every read-modify-write happens under an
exclusive `fcntl` lock on `<state dir>/items/<subject>.lock`, written atomically (temp file + rename).
```
Item {
  id:          str        # comment:<databaseId> | review:<databaseId> | decision:<task id>:<task_comments.id>
  subject:     str        # pr:<number> | run:<run id>
  source:      thread_comment | conversation | review | decision
  ref:         str        # GitHub URL of the comment/review; "board:<task id>" for a decision
  thread:      str|null   # GraphQL id of the review thread (thread_comment only); replies go there
  author:      str
  text:        str        # current full text
  text_sha:    str        # sha256 of `text`; a change of it after closing reopens (§2)
  created_at:  time
  status:      open | done | not_doing
  by:          str|null   # "owner" | "session:<name>" | <profile> | "github:<login>" | "action:<name>"
  evidence:    str|null   # done: what proves it (commit SHA, file:line, URL, id of what was created)
  reason:      str|null   # not_doing: why
  closed_at:   time|null
  confirmed:   bool|null  # reviewer's check of a close made by a profile; owner/session/github/action closes: null
  actions:     [Action]   # requested non-code actions (§8)
  waiting:     [{qid: str, kind: owner_question | refusal | action, action_index: int|null, question: str,
                 asked_at: time, answer: null | {text: str, at: time}}]   # one entry per question, never reused
  history:     [{at, from, to, by, note}]
}
```
One item per comment: every comment by somebody else in a thread, the PR conversation or a review body is its own
item, so two requests in one thread are two items, and our later reply closes nothing by itself.
"Somebody else" = any author except text the automation posted: every comment and review body the harness or an
agent posts carries the marker line `<!-- harness -->`; a comment from our own login without it (the owner writing
by hand) is an item too. Bot comments (`[bot]` logins) are items only when the setting `include_bots` is true
(§12; default false).

## 2. States
```
open --close done (with evidence)--------> done
open --close not_doing (with reason)-----> not_doing
done | not_doing --text_sha changed------> open       (text replaced, confirmed=null, history note "edited")
done | not_doing (by a profile) --reviewer confirmed=false or missing--> open
open --thread resolved on GitHub by somebody else--> done (by "github:<login>", evidence "resolved by <login>";
                                                     setting `resolved_closes`, §12)
```
A thread resolved by us changes nothing. A comment deleted on GitHub keeps its item as it is (history note).
Known limits: intermediate edits between two reads are not items (the author replaced them; the item holds the
final text); several requests inside one comment are one item, closed with one evidence that must cover all of
them (the reviewer checks it).

## 3. Collection
- When: every tick before fix runs start, and again inside each gate (§5) for the subjects it checks.
- Our open PRs: GraphQL `search(query: "is:pr is:open author:<me> repo:<slug>")` with full pagination. Per PR,
  GraphQL with full pagination (`first: 100` + `pageInfo { hasNextPage endCursor }` until `hasNextPage` is false,
  no page cap) on `reviewThreads`, each thread's `comments`, `comments`, `reviews`: thread `id isResolved
  resolvedBy{login}`, comments/reviews `databaseId url author{login} body createdAt`. A failed read (an error, a
  page with `hasNextPage` and no cursor) marks the subject `unreadable`: the gate refuses for it (§5) and one alarm
  is sent per subject until a read succeeds.
- Live runs: every run file whose phase is not one of `MERGED PUBLISHED DECLINED SYNCED NO_CHANGES PREPARE_FAILED`
  (`WAITING_OWNER`, `VERIFY_FIX`, `PAUSED`, `PR_OPEN`, `IN_BATCH` included). Their board tasks' comments starting
  `Owner decision:` are read from the board database `task_comments` (read-only, as `test_gate.py` does).
- A run with a PR checks two subjects: `run:<id>` and `pr:<number>`. A fix run's subject list is `pr:<number>`
  plus its own `run:<id>`.
- Locks, always in this order: `<state dir>/items/.collect.lock` (exclusive) for collect + decide + start; then a
  subject lock per read-modify-write. A fix run's start is recorded by its run file, written before its board task
  is created (as today); a tick that finds a live fix run file for the PR (phase not finished) starts nothing. Two ticks cannot start two fix
  runs for one PR.
- A fix run's board task is created with the idempotency key `harness:<run id>:fix` (Hermes returns the existing
  task for a repeated key). A run file with empty `tasks` is completed on the next pass by creating the task with
  that same key, so a crash between creating the task and saving its id gives the same task, not a second one.
- A fix run starts for a PR when it has an open item of source thread_comment/conversation/review and no live fix
  run of that PR exists. Items that appear while a fix run is live reach it only through the gate at its
  `publish` (§5): the gate refuses and the `ITEMS_OPEN` task carries them. Nothing is injected into a running
  session.
- `pr-fixes-seen.json` is retired: on the first collection it is renamed `pr-fixes-seen.json.retired`; nothing is
  imported (only open PRs are tracked; items are collected fresh from GitHub).

## 4. Closing
- Worker, card/sync run: `kanban_request_review(summary, metadata={"items": [ItemClose], "actions": [Action]})`.
- Worker, fix run: the assessment is keyed by item: `[{item: "<item id>", verdict: fixed | fixed_differently |
  disagree | owner | action, why: str, reply: str|null, evidence: str|null, actions: [Action]}]` for every open item of its subjects (both
  subjects of §3, so an `Owner decision:` on the fix run's own board task is an entry too). fixed/fixed_differently → done (evidence = the fix commit SHA, or
  the given evidence); disagree → not_doing (reason = why); owner → stays open with a new `owner_question`.
- `ItemClose = {id, status: done | not_doing | action, evidence: str (done), reason: str (not_doing),
  actions: [Action] (action)}`. Rejected (the run goes
  back to the worker with the list): an open item of its subjects with no entry, an unknown id, done without
  evidence, not_doing without reason.
- Verdict `action` / `ItemClose.status = "action"`: the item stays open with its `actions` pending; the reviewer
  confirms the request; after the reviewer's GO the harness performs the actions (§8) and closes the item from
  their results before the gate runs.
- Reviewer: `kanban_complete(summary, metadata={"items": [{id, confirmed: bool, why: str}]})` with one entry for
  every item a profile closed or set to `action` in this round. A missing entry counts as `confirmed: false`; an
  unknown id is ignored and listed in the run's errors; for a repeated id the last entry counts; metadata that is
  not this shape counts as no entries.
- Who accepts a refusal (`not_doing` by a profile) is a setting (§12 `refusal_accepted_by`): `reviewer`
  (default; the reviewer's confirmation closes it) or `owner` (a `refusal` question; closes only on `yes`).
- Evidence check (the reviewer's job, written into the reviewer's brief): an entry is `confirmed: true` only when
  its evidence shows the current text of the item (the brief shows `text_sha` and the text) is done — the commit or
  file:line contains the change asked, the URL is the created record.
- Owner and his sessions: `harness item mark` (§6). These closes need no reviewer: the owner's word is the
  evidence (owner decision: done by anyone). Action closes carry the result the harness itself received (§8).
- The brief lists the open items of the run's subjects (id, source, author, ref, text) and the two shapes above.

## 5. Gates
`kanban_run.deliver` (card and sync runs), `kanban_run.publish` (fix runs) and the local merge in
`local_delivery` first re-collect their subjects (§3), then refuse when any item of the subjects is `open`, closed
by a profile without `confirmed: true`, or the subject is `unreadable`. A refusal does not use `verify_failed`
(no `MAX_VERIFY_FIXES` count): it creates a board task for the worker titled `<ref> open items` whose body lists
the items, sets the phase `ITEMS_OPEN`, and the next pass continues as after a verify fix. After `max_item_returns` (§12)
refusals in a row with the same open item set, each of those items gets a new `owner_question`
("returned <n> times: <the worker's last note>") and the run goes to `WAITING_OWNER`; the owner answers
item by item (§6). An
item with an unsettled question sends the run to `WAITING_OWNER` at once. A question is settled when: `owner_question` has any answer; `refusal` or `action` has
`yes` or `no` (§6); an item is settled when all its questions are. A new question is always a new entry with a new
`qid` and no answer, so an earlier answer never settles it. When every waiting item of the run is settled, the next pass creates a worker board task with
the answers (as `ITEMS_OPEN`) and the run goes on.
The merge offer of a PR (`kanban_run.offer_merge`, `approvals.merge`) is gated the same way. Known limit: a
comment written in the seconds between the gate's read and the push is not stopped; the PR stays open, so the next
tick collects it as an item.

## 6. CLI
```
harness item list [<subject>] [--open] [--waiting] [--json]
harness item mark <subject> <id> done "<evidence>" [--by session:<name>]   # default by = "owner"
harness item mark <subject> <id> not-doing "<reason>" [--by session:<name>]
harness item answer <subject> <id> [<qid>] "<text>"   # qid needed only when the item has several open questions
```
Exit 0; 2 on an unknown subject/id or a missing evidence/reason, reason on stderr. `answer` fills `answer`; for
`waiting.kind = action` and for a refusal waiting for the owner, the text `yes` (exactly, after trimming, any case)
accepts, `no` (exactly) rejects (action: only that action counts as `off` and the item closes by the §8 outcome
rule once every action has an outcome; refusal: the item opens again for the worker), and anything else is kept as
the answer and the question stays unsettled.
Where the owner sees questions until the harness tab card: `harness notify` with one line per new waiting item
(`ждёт тебя: <subject> <id>: <question> — ответ: harness item answer …`) and `harness item list --waiting`.
Existing approvals (`approvals.gate`: open_pr, merge, publish_fixes, post_review) are unchanged by these cards.

## 7. Replies
A reply goes where its item lives: thread_comment → `addPullRequestReviewThreadReply` on `thread`; conversation
and review → a PR conversation comment that starts with a link to the item's `ref`. Every reply carries the
`<!-- harness -->` marker. Whether a reply is posted is the `pr_reply` action's mode (§8): `auto` keeps today's
behaviour (fixed_differently and disagree replies go out at publish), `ask` makes each reply a waiting action,
`off` posts none (the item still closes by its verdict). The default of `pr_reply` is `auto`, so installing
card C changes nothing for a project that does not set it.

## 8. Actions outside the code
- Registry `agent_harness/core/actions.py`: `ACTIONS = {name: {params: JSON Schema, default_mode: str,
  find(project, key, params) -> {result: str} | None, perform(project, params, key) -> {result: str}}}`; a new action is a
  new entry, no change elsewhere. `key = <item id>:<text_sha first 12>:<name>:<index in the item's actions>`, so a
  new version of a reopened item gets new keys. Every built-in writes both markers, `<!-- harness -->` (§1, so it is never
  collected as an item) and `<!-- harness:<key> -->`, into what it creates (the card body, the tracker comment, the
  PR reply), and `find` looks for the key marker first. `find` raises on a failed or partial search; a raise keeps
  the action `performing` and retries on the next pass (counted by `max_action_retries`), never `perform`. Before `perform` the
  item records `{key, state: "performing"}`; a pass that finds `performing` without a result calls `find`, and
  only when it returns nothing, `perform`.
- Built in: `tracker_task {title: str, body: str}` → the created card id (default_mode `ask`); `tracker_comment
  {card: str, text: str}` → the comment URL (default_mode `ask`); `pr_reply {item: str, text: str}` (§7) → the
  reply URL (default_mode `auto`). A request to ask another person is a `pr_reply` or `tracker_comment` addressed
  to them; no other action exists until a registry entry adds it.
- Requested by an agent as `Action = {item, name, params}` in its handoff metadata (`actions`) or assessment entry
  (`actions`). Unknown name or params failing the schema → the item gets a new `owner_question` with the request.
- Project setting:
  ```toml
  [actions]               # projects/<name>.toml; one key per registry name; a missing key: the action's default_mode
  tracker_task = "ask"    # auto | ask | off
  tracker_comment = "ask"
  pr_reply = "auto"
  ```
  An unknown key or value → `ConfigError` naming it.
- `auto`: performed by the harness after the reviewer's GO, once per key. An item with several actions closes when
  each has an outcome: all performed → done, `by: "action"`, evidence = every result; some `off` → not_doing, reason
  lists what was performed (with results) and what is off; all `off` → not_doing; any failure → the item stays open. A failure keeps the item open
  with the error in its history and is retried on the next pass, at most `max_action_retries` (§12) times, then a new
`owner_question`.
  `ask`: one `action` question per such action (`action_index` set); each is performed after
  its own `yes` as for auto; `no` makes that action count as `off`. `off`: the action is not performed
  (reason "action <name> is off for this project"); the project setting is the owner's decision, so no
  confirmation is asked.

## 9. Language
Every text has an audience, and each audience has its own language setting (§12), project first, then machine:
`language.owner` (summaries, board comments, item evidence and reasons, `question.txt`, the assessment's owner
fields, every message the harness writes to the owner itself; default `"ru"`), `language.tracker` (cards and
tracker comments; default `"en"`), `language.code` (code, comments in code, commits; default `"en"`),
`language.colleagues` (PR texts, replies on GitHub; default `"en"`). `comment_ru`/`did_ru` are renamed
`comment_owner`/`did_owner`; the old names are still read.

## 10. Tests the cards must carry (each against real shapes recorded from GitHub and the board database)
two comments in one thread are two items; our marked reply closes nothing; an unmarked comment of our login is an
item; an edit after closing reopens; a resolved-by-other thread closes; a missing reviewer entry reopens; a comment
arriving between tick and gate stops the gate; three refusals go to WAITING_OWNER; an unreadable PR stops the gate;
pagination past 100 threads; two concurrent ticks start one fix run.

## 12. Settings (every non-invariant rule above)
`projects/<name>.toml`, over the machine file's `[owner]` and `harness.toml` defaults (the existing config layers):
```toml
[items]
refusal_accepted_by = "reviewer"   # reviewer | owner — who accepts an agent's not_doing (§4)
resolved_closes = true             # a thread resolved by somebody else closes its item (§2; owner's default)
max_item_returns = 3               # gate refusals with the same open set before WAITING_OWNER (§5)
max_action_retries = 3             # failed performs before a question (§8)
announce = "notify"                # notify | none — how a new waiting item reaches the owner (§6)
include_bots = false               # bot comments are items (§1)
[actions]                          # §8
[language]                         # §9: owner, tracker, code, colleagues
```
Unknown keys or values → `ConfigError` naming them. Invariants that are not settings: an item is never closed
without evidence or a reason; a close by a profile needs the reviewer's confirmation; nothing is merged or
published past an open item.

## 11. Probes (2026-11-26)
- `hermes kanban show --json` comments carry `author, body, created_at` only; `task_comments.id` exists in the
  board database. Runs carry `metadata` (task_runs 450, 451 hold request_review and complete metadata).
- GitHub GraphQL: `lastEditedAt`, `userContentEdits`, `resolvedBy` exist; PR 509 shows a thread comment rewritten
  36 minutes after creation and a conversation comment rewritten three times.
- `pr-fixes-seen.json` holds 4 threads of PRs 497, 503, 504 recorded as seen with no assessment entry.
- `local_delivery.py:324` and `:338` both run `git status --porcelain` (before the merge and after an abort).
