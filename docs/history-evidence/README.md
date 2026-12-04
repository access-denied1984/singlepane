# History sources and Desktop session reopening: evidence packet (SP-3)

Read-only probe taken 2026-12-03. Nothing was launched, queued, posted or written to a tracker; the state stores
were opened read-only. Fixtures are in `fixtures/` (free text replaced by a length marker; ids, timestamps and
counts kept, because they are the source ids being mapped).

Legend: **PASS** = observed on the real system in this probe. **READ** = established from source only, not run.
**GATE** = the history implementation must not rely on it until closed.

## 1. Installed revisions

| Component | Where | Revision |
| --- | --- | --- |
| Harness (`singlepane`), local | `~/.local/bin/singlepane` runs the checkout `~/projects/singlepane` | `1d70b7ccf6b99dc11b98146604468bb45beada07` (clean) |
| Harness before the rename (ran HAR.33), local | `~/projects/harness.pre-split` | `ab5a23b`; HAR.33 merge `a61f4bc2982da3089af65ec5e860f77ef0553976` is in it |
| Harness, remote (`dev`) | `~/.local/bin/harness` runs `~/work/harness` | `42056c04e030e3c52641f4bf5bff377d8794db46` (pre-rename, command is still `harness`) |
| Hermes, local | `~/.hermes/hermes-agent` | `a6d60eda2aa6d0bf59189a79647ca8e35600a141`, v0.23.6; running Desktop is `apps/desktop/release/linux-unpacked/Hermes` |
| Hermes, remote (`dev`) | `~/.hermes/hermes-agent` | `caafe5389ae585ef77387a962aee05b1bcf17029`, v0.23.3 |

Local and remote Hermes differ by a minor version; every Desktop finding below is for the local revision only.

## 2. The Kanban case HAR-33: source id of every attempt, return and session

Run state `fixtures/har33-harness-run-state.json` (archived at `.git/harness/forgejo-era-runs/HAR-33.json`) holds
the task ids (`tasks`, and `qa.task`), the fix count and the merge; it holds **no run ids, no review rounds and
no session ids**. Everything below comes from `~/.hermes/kanban.db` (`task_runs`, `task_events`) and the owning
profile's `state.db` (`sessions`); full rows in `fixtures/har33-kanban-runs.json`.

Source ids:
- attempt = `task_runs.id` (integer, one per claim), in the task `t_...`;
- review return = the `task_events` row of kind `changes_requested` with that `run_id` (the run's outcome is
  `changes_requested`); a review request is kind `review_requested`; an approval is `completed`;
- recorded session = `task_events.payload.session_id` of the `owner_admitted` event of that run; the row is in
  `profiles/<run profile>/state.db`, table `sessions`, `id` equal to that value. For `review_requested` and
  `completed` runs `task_runs.metadata.worker_session_id` repeats the same id (checked equal for all 8 runs
  that carry it); `blocked` and `changes_requested` runs carry no metadata session id.

| Task | Run | Profile | Outcome | Session (first 14 chars) | Row in own profile store |
| --- | --- | --- | --- | --- | --- |
| t_34a54d7e | 452 | codex | blocked | local-90c1579af1 | yes, 11 messages |
| | 455 | codex | blocked | local-3a4debae64 | yes, 48 |
| | 457 | codex | blocked | local-c4a07cf2a0 | yes, 259 |
| | 459 | codex | review_requested | local-b9771dd3e5 | yes, 347 |
| | **463** | claude-personal | **changes_requested (the review return)** | local-917b14e636 | yes, 32 |
| | 464 | codex | review_requested | local-b727a22457 | yes, 54 |
| | 465 | claude-personal | completed (GO, approved `7ddd1fa`) | local-680d6d9496 | yes, 11 |
| t_28b6f3a2 (fix 1) | 466 / 467 | codex / claude-personal | review_requested / completed | local-385a19a150 / local-1c75f5d875 | yes / yes |
| t_1e6d9333 (fix 2) | 468 / 469 | codex / claude-personal | review_requested / completed | local-6bebef0c8c / local-fb099b3fa3 | yes / yes |
| t_504f600d (QA, `qa.task`) | 470 | claude-personal | completed (verdict fail, accepted by owner) | local-fa95977d96 | yes, 31 |

Result: **PASS** for all 12 runs: each has exactly one `owner_admitted` session and the row exists, only in the
store of the profile that ran it (the 4 codex ids are absent from the claude-personal store and the reverse).
Full ids are in the fixture.

Gaps, not inferred:
- The `owner_admitted` event payload carries `db` (absolute path of the owning profile's `state.db`) next to
  `session_id`, `request_id`, `pid`, `birth`; checked on all 12 events and equal to the run profile's store. The
  fixture keeps it as `payload_db` with the home directory shortened to `~`. Portability limit: `db` is an absolute path
  on the machine that ran the worker, so on another machine or connection it is only a locator to be resolved by
  `(connection, profile)`, not a path to open. The session id alone does not name the store.
- The Harness run state and the board `tasks.session_id` column (null for all four tasks) carry no session.
- The review return's reason text lives in the `changes_requested` event payload and in a task comment of the
  reviewer (`task_comments`); the finding list is not structured.
- Run 463's `changes_requested` has no `metadata`; the round number is derived by counting such events (one here).
- Run state `tasks` lists three task ids; the QA task is only reachable through `qa.task`. The task order in
  `tasks` is creation order, the fix tasks are children (`task_links`) of the previous task.

## 3. Colleague PR review: can `review-draft` record the reviewing session?

The real launcher is the Hermes cron job `pr-review-colleagues` (id `8ef5cd60bdec`, every 10 minutes, skill
`pr-review`). It writes `<PR>-<head>.md/.json` under `~/.hermes/state/pr-review/` and calls
`harness review-draft --repo … --pr … --sha … --review … --author … --title … --summary …`.

Findings (fixture `fixtures/review-draft-provenance.json`):
1. **GATE: `review-draft` has no session argument.** `singlepane review-draft --help` lists exactly the seven
   options above; `colleague_reviews.add` stores `repo, pr, sha, review_file, author, title, summary`
   (`singlepane/adapters/github/colleague_reviews.py`, `add`). Nothing reads `HERMES_SESSION_ID` (grep of
   `singlepane/cli.py` and the module: no match). So a recorded draft cannot name the reviewing session today.
2. **GATE: the launcher's command no longer exists.** The cron prompt still says `env -u PYTHONPATH harness
   review-draft`; on this machine `harness` is not on PATH (only `singlepane`), so a run today would fail at the
   registration step. (The Dec 1 session ran when `harness` still existed: its transcript shows
   `~/.local/bin/harness` and the call with `--pr 531`.) Not repaired: production settings are out of scope.
3. No pending draft to read: `~/.hermes/state/pr-review/pending.json` is `[]`. Existing draft files (e.g. PR 531,
   head `35265a7b…`) are the only data; the registration record that held the item is gone once the owner answered.
4. The session can be recovered **only by time and title**: default-profile session
   `local-df641f051d0f0c28b1256aba58bc6d041da8c08eb2d7b05e2389439bf05f4aae`, source `cron`, title
   `pr-review-colleagues · Dec 01 14:19`, 14:16:20–14:19:09 local, contains the `review-draft` call for 531;
   the draft file mtime falls inside that window. The cron executions table (`cron/executions.db`) has no
   session column, so the execution row cannot link them either. This correlation is a heuristic, not a source id.
5. The colleague review's session lives in the **default** profile store (`~/.hermes/state.db`), not in a
   worker profile.

Needed before the history can link a review session: a session field on `review-draft` (read from the launcher's
environment) persisted in the pending item and kept in the posted-review record, plus the launcher prompt using
the existing command name. Both are changes outside this probe.

## 4. Stock Desktop: reopening sessions (local revision `a6d60eda2a`)

Method: source read of `apps/desktop` and `tui_gateway`; the running Desktop was **not** driven (no UI automation
was available to this run), so no route is observed live.

| Case | Local | Remote (`dev`, SSH connection) |
| --- | --- | --- |
| Exact saved session | READ: hash route `#/<id>` (`app/routes.ts` `sessionRoute`, `SESSION_ROUTE_PREFIX = '/'`); a plugin opens it with `host.navigate('/<id>')`, an OS link with `hermes://open/<id>` (`lib/hermes-open-target.ts`; ids without `:` or `..` pass `isSafeAppPath`). The id is resumed with RPC `session.resume` (`tui_gateway/methods_session.py`). | READ, same code, but **GATE**: the route carries only the id. Resume is routed by `(connectionId, profile)` (`store/session-request-router.ts`, `resume-owner.ts`); an id with no owner hint falls back to the ambient connection and profile `default`, and `resume-owner.ts` documents the failure for that case ("sends an SSH session id to the wrong machine", "session not found"). A worker-profile session therefore reopens only when the id is already listed under its connection/profile; an exact reopen needs an owner route the stock link cannot carry. UNVERIFIED live. |
| Unavailable session | READ: `session.resume` answers error `4007 "session not found"` (`_resume_locate`); the UI toasts "Resume failed / Session not found" (`use-session-actions/index.ts`, comments near lines 664 and 1172). UNVERIFIED live. | READ, same. A session of another connection or profile is indistinguishable from a missing one. |
| Orchestrator draft, no message sent | **GATE, no stock route found.** `hermes://chat` is a reserved kind but `pathFromHermesDeepLink` returns null for it (no handler); the new-chat route `/` takes no draft or prompt parameter (no `searchParams` read in the chat area); the only stock composer insert from a link is `hermes://blueprint/<name>`, which inserts `/blueprint …` without sending. A plugin can call the composer insert helpers only through Desktop internals, not a documented host API (not verified). | Not applicable until the local route exists. UNVERIFIED. |

Two more constraints for the contract: the OS handler for `hermes://` may belong to another application on dev
machines (`electron/main.ts`, comment above `HERMES_PROTOCOL`), and `hermes://open` is not confirmed to be the
registered handler of this install.

Verified-not-implemented: none of the three cases is observed on the real Desktop. Treat all three as unverified
until one live run per route exists.

## 5. Owner access to the proposed history endpoint

- The singlepane plugin API is served by the Desktop dashboard process (`plugins/singlepane/dashboard/plugin_api.py`,
  router on `/api/plugins/singlepane/…`). A history route does not exist yet, so there is nothing to call.
- Observed (PASS): the dashboard on `127.0.0.1:46251` answers `/` with 200 and `/api/plugins/singlepane/mode` and
  `/api/plugins/singlepane/history` with `401 {"detail":"Unauthorized"}` without credentials. The auth is the
  `X-Hermes-Session-Token` header or a Bearer token (`hermes_cli/web_server.py`, `_has_valid_session_token`).
- **GATE: authenticated owner access is unverified.** The token was not found in the served page, and the probe
  did not read it from any store. No authenticated call was made, so it is not shown that the owner (Desktop) can
  read a plugin route, nor how the remote connection's token (`gateway-connections.json`, `ownerTokens`)
  applies to a plugin route on `dev`.
- The history contract and execution plan are in the operator's private notes and were not available to this run
  (searched the repository docs and the playbook: no contract text). **GATE 0: the contract is not available.**

## 6. Source to contract mapping (provisional, not a completed mapping)

The table maps sources to the fields a history entry plausibly needs. It is NOT a mapping to the named contract:
without the contract (GATE 0) coverage and field semantics cannot be checked. Unmapped until the contract is read:
every contract field name and type, required/optional status, id format, ordering and paging, how a missing
session is represented, and the shape of the colleague-review part. Source-side facts above stay valid.

| History field | Source | Status |
| --- | --- | --- |
| attempt id | `task_runs.id` | present |
| attempt kind and outcome | `task_runs.status`, `outcome` | present |
| who ran it | `task_runs.profile` | present |
| time span | `task_runs.started_at`, `ended_at` | present |
| review return | `task_events.kind = changes_requested` with `run_id` | present; reason text only in the event/comment |
| review round number | count of `changes_requested` events of the task | derived, not stored |
| approved head | `task_runs.metadata.approved_commit` (completed runs) | present for completed reviews only |
| session id | `owner_admitted` event `payload.session_id` | present for 12/12 runs |
| session store | `owner_admitted` event `payload.db` (absolute `state.db` path; same profile as `task_runs.profile`) | present for 12/12; absolute path, not portable across machines |
| session transcript size and times | `sessions.message_count`, `started_at`, `ended_at` | present |
| Harness run to task link | run state `tasks`, `qa.task` | present, no run ids |
| colleague review session | none; time/title match of a `cron` session | GATE (section 3) |
| colleague review record after posting | pending file is emptied | GATE (section 3) |
| open exact session in Desktop | `#/<id>`, `hermes://open/<id>` | GATE for owner routing (section 4) |
| open draft without sending | none | GATE (section 4) |
| endpoint access for the owner | token header | GATE (section 5) |

## 7. Gates to close before the implementation relies on them

0. The history contract is read and the table in section 6 is redone against its fields.
1. `review-draft` records the reviewing session; the cron prompt names an existing command.
2. A live run of each Desktop route (exact session local and remote, missing session, draft), with the owner route
   resolved by `(connection, profile)` rather than by id alone.
3. An authenticated call to a plugin route by the owner, locally and through the remote connection.
4. The history reader carries `(profile, session id)` and tolerates a missing session row.
