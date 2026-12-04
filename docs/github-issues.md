# GitHub Issues as a tracker

`tracker = "github"` reads a project's queue from the issues of its GitHub repository and hands it to the planner
through `planning_port(project)`; `singlepane tracker epics|cards <project>` and `tick --dry-run` show it without
starting work. Issue writes (create, edit, rename, close, assign, block, comment, existing labels, status) are listed under
"Writes"; every other write method answers `unsupported` (`write=none`) before a request.

Code: `singlepane/adapters/github/issues_client.py` (tracker client, factory), `issues_writes.py` (writes),
`issues_plan.py` (planning port), `issues_transport.py` (HTTP, Link pagination, error classes). The repository is the one `gh repo view` names in
the project's `repo`; the token is the existing `gh auth token` login, read once and never stored or printed.
`api` overrides the API host.

## What is read

| Need | Call |
| --- | --- |
| issue list | `GET /repos/{r}/issues?state=open`, by `Link: rel="next"`; rows holding a `pull_request` key (any value) are left out |
| one issue | `GET /repos/{r}/issues/{n}`; a payload holding a `pull_request` key is no issue (`missing`), and one of another number fails the read |
| blockers | `GET /repos/{r}/issues/{n}/dependencies/blocked_by` |
| sub-issues | `GET /repos/{r}/issues/{n}/sub_issues` |
| native status | one GraphQL query over the open issues, by cursor: `Issue.status { id name }` (the issue's own status; no Project item is read) |

A list is complete or the read fails: a page the server repeats, a next link to another host or more than 500
pages raise. Rows seen twice are kept once (repository and number). Project drafts have no issue number and
are never listed. A row that lacks what a card is built from (number, title, state, labels, assignees, and the
closure reason of a closed one), a blocker or sub-issue row that is not a numbered object, and a payload of another
number fail the read; they are never dropped, so a partial answer cannot leave a card with no blockers.

## Cards

An epic is an open issue with sub-issues, named by its issue number (`name = "<n>"`, `title = "#<n> <title>"`).
A card is takeable only when it is open, has exactly one known `ready` status, a non-empty title and body, and
is assigned as `issue_readiness` asks (the authenticated login, case-insensitive; any other assignee means
`owned`). In `native` status mode it also needs the dispatch label (`issue_ready_label`).
Other answers: `closed`, `external-blocker`, `not-ready` (no status, an unknown or duplicate status, unassigned under
`assigned_ready`), `invalid-form`, `owned`, `inaccessible` (a record the credential may not read).

Status in `labels` mode is exactly one `status/*` label (names from `issue_statuses`, default `status/<name>`);
open/closed state is checked separately and wins. In `native` mode it is the issue's own `status` (matched by name or
id against `issue_statuses`), not a Project's Status field: an issue whose status is Backlog is not ready even when a
Project item shows Todo, and an issue with no Project item reads like any other. One name (case-insensitive) must stand
for one semantic status; a mapping that gives two statuses the same name, or a name that collides with the default
`status/<name>` of an unset one, is refused when the settings load and when the client is built.

A blocker is settled only by a verified closure in this repository: closed as completed (or closed with no
recorded reason). Closed as not planned or duplicate settles only with `not_planned_settles`. Blockers of another
repository, pull requests and anything unreadable stay unsettled. An issue number is unique only inside its
repository, so a blocker of another repository, or a pull request, is not given a number: the card is held
(`external-blocker`, no blocker list) and an epic whose member has one is refused (`invalid`). A read that cannot be
completed raises; it never yields a takeable card. `missing` (404) is reported only after the repository itself reads.

## Writes

| Method | Request | Read-back |
| --- | --- | --- |
| `create(title, body, labels=, assignee=, status=, blocked_by=)` -> number | one `POST /repos/{r}/issues` with `title`, `body`, `labels` (existing repository labels, never `status/*`), `assignees` and, in `labels` mode, the mapped status label. With no `status` the card is made ready: the ready status, the assignee when `issue_readiness` is `assigned_ready` (this login unless one is named) and, in `native` mode, the `issue_ready_label`; another status makes no readiness field. Then the native status mutation and one `block` per blocker. The whole payload, those generated values included, is vetted on a public tracker before the request | the issue is read: title, body, open, labels and assignee exactly as sent; a failure after the issue exists is `partial` and names its number |
| `create_group(title, body)` -> `"<n>"` | `POST` with `title` and `body` only: a bare issue, unassigned, no labels | the issue is read: title, body, open, unassigned |
| `edit(n, body=None, title=None)`, `rename(n, title)` | `PATCH /issues/{n}` with the named fields | the fields are read back |
| `assign(n, login)` | `POST /issues/{n}/assignees` (adds the login) | the login is among the assignees |
| `block(blocker, blocked)` | `POST /issues/{blocked}/dependencies/blocked_by` with `issue_id` of the blocker (REST "Add a dependency an issue is blocked by"); no request when the dependency exists. Refused before the request: a self link, a missing issue or pull request, an issue without an id, and a cycle (the blockers of the blocker, read over the dependency lists only, lead back to `blocked`); a blocker of another repository or a pull request in the list of `blocked` or on that walk, an unreadable list and an incomplete row or page (judged before the pages are deduplicated) are refused too; both issues and the repository are read again just before the request | the dependency list of `blocked` holds the exact issue (number and id); the repository and the ids of both issues are read again and must be the same. A failed write is read back and never sent again: the edge shows -> `partial`, it does not, or cannot be read -> `unknown`; only a refusal before the request is `none` |
| `set_parent(child, parent, replace=False)` (`parent` an issue number, or `None` to remove the parent) | `POST /issues/{parent}/sub_issues` with `sub_issue_id` of the child (REST "Add sub-issue"; `replace_parent: true` only when the child has another parent and `replace` is true) or `DELETE /issues/{parent}/sub_issue` ("Remove sub-issue"); no request when the edge already holds. Refused before the request: a self link, a missing issue or pull request, another existing parent unless `replace`, and a cycle (the parents of the new parent, read with `GET /issues/{n}/parent` only, lead to `child`); a parent of another repository or a pull request on that walk and an unreadable or incomplete row are refused too; a 404 of `/parent` means "no parent" only when the issue itself reads; the ids of the child, the new (or removed) parent and the repository are read again just before the request | `GET /issues/{child}/parent` is the exact parent issue (number and id), or "no parent" after a removal; the repository and the ids are read again and must be the same; a failed write is read back and reported as for `block` |
| `close(n, reason="completed")` | `PATCH /issues/{n}` `state=closed`, `state_reason` `completed` or `not_planned` | state and closure kind |
| `comment(n, text)` -> `{id, body, url}` | `POST /issues/{n}/comments` | `GET /issues/comments/{id}`: id and body |
| `label(n, name)` | `POST /issues/{n}/labels` for a label that already exists; `status/*` names are refused | the label is on the issue |
| `set_status(n, status)`, `labels` mode | `PUT /issues/{n}/labels` with the unrelated labels plus the one mapped label (every other status label leaves) | the exact label set |
| `set_status(n, status)`, `native` mode | GraphQL `setIssueStatus(input:{issueId,statusId})`; the id is looked up in `Repository.planningStatuses` by the configured name or id | `node(id){... on Issue{status{id name}}}` |

A `set_status` value outside `idea/ready/working/review/done/not_planned`, a status or label the repository does not
have, an edit that changes assignees and a `create` into an epic are refused before any request. `is_mine` reads the assignment from the issue itself, never from a cached list. `look`, `claim`, `release`, `finish`, `batch`, `scenario`, `settle`, `checkpoint*` and `team_docs` stay `unsupported`.

The GraphQL names `planningStatuses` (`PlanningStatus{id name category}`), `setIssueStatus` and `Issue.status` were read
from the schema of github.com (introspection, no write). The REST endpoints of `assign`, `block` and `set_parent` (also "Add sub-issue", "Remove sub-issue", "Get parent issue") were read from the GitHub REST documentation ("Add assignees to an issue", "Add a dependency an issue is blocked by"). No mutation was sent to GitHub: write behaviour is tested on
the in-memory server, which answers with the documented shapes.

**Uncertain effects.** A write with no usable answer (dropped connection, 5xx, an answer that is not JSON) is `unknown`.
An idempotent write (edit, rename, close, label, status) is then read back: applied counts as done, not applied is a
failure with `write=none`, an unreadable state stays `unknown`. A `create` or `comment` is never sent again: the new
issue is looked up (one new issue of the authenticated login with this exact title and body, number above the newest
one read before the write) and the new comment (one comment of the login with this exact text after the comments read
before), and anything else is `unknown`.

**Errors.** `GitHubError` (a `TrackerError`) carries `reason` and `write`; `port_error` turns it into the port record
(`PartialWrite` for `partial`).

| Reason | Source | `write` |
| --- | --- | --- |
| `missing` | 404/410, after the repository itself reads | `none` |
| `scope` | 401/403, or a 404 while the repository does not read | `none` |
| `invalid` | 400/422, a refused argument | `none` |
| `rate_limited` | 429, 403 with an exhausted limit | `none` |
| `conflict` | 409, a read-back that differs from what was accepted | `none` / `partial` |
| `unsupported` | a method this adapter does not do | `none` |
| `transient` | other 5xx, a dropped connection, an unreadable answer | `none` for a read, `unknown` for a write (a read-back that does not show the change does not clear it) |

**Capability `notifications`.** The client advertises `capabilities = {"notifications": False}`; `notifications()` itself
raises `unsupported`. The owner's comment job takes the tracker's notifications through
`ports.tracker.notification_events`, which gives none for a client without the capability or a project with
`tracker_notifications = "none"`, so it never fails on every pass and GitHub's own comments are still read. `doctor`
(`tracker inputs of <project>`) fails when a project selects `provider` and the client cannot serve it; methods the
project does not use are not reported.

## Settings inventory

| Setting | Type / variants | Default | Consumer |
| --- | --- | --- | --- |
| `issue_readiness` | `assigned_ready` \| `ready` | `assigned_ready` | `GitHubPort.refusal`; an assignment alone never adds the native `issue_ready_label` |
| `issue_status_mode` | `labels` \| `native` | `labels` | `GitHubIssues.status_of`, `Writes.set_status` |
| `issue_statuses` | table `idea/ready/working/review/done/not_planned` -> name (native: status name or id), one name per status | `status/<name>`; native needs `ready` | status mapping |
| `issue_ready_label` | label name | `ready-for-work` | native readiness |
| `not_planned_settles` | bool | `false` | `GitHubPort.settled` |
| `issue_graph_page_size` | integer 1..100 | `100` | every list read, the dependency walk of `block` included |
| `tracker_notifications` | `provider` \| `none` | `provider` | `ports.tracker.notification_events`, `doctor.tracker_capabilities` |
| `tracker_public` | bool | `false` | `ports.tracker.build` wraps the client in `core/public_guard.Guarded`; `actions.perform_reply` |
| `statuses.events` (for GitHub) | table `started`, `fix`, `published`, `pr_open`, `merged` -> semantic status | none: an event with no entry moves nothing | `core/projection.propose` |
| `regenerate_on_conflict` | array of tables `{paths = [glob, ...], command = "..."}` | `[]` (every conflict goes to a worker) | `core/regenerate.resolve`, used by `core/stack_sync.RealGit.merge_and_check`, `kanban_run.pull_moved_branch` and the stacked merges of `kanban_run.start`; the machine file's `[projects.<name>]` key replaces the whole list |
| `merge_approval` | `github` \| `run_review` | `github` | Deprecated (`singlepane doctor` reports it wherever it is set): `[workflow.merge] approver` (`github` \| `run`) replaces it and `mode` replaces `approvals.merge`; while the workflow sets none of them the old values decide (`merge_condition.effective`). `github` takes the reviewer's result from GitHub's reviews, `run_review` from the run's review task; what a PR needs to merge is `[workflow.merge] requires` either way (`kanban_run.pr_approved`); the machine file's `[projects.<name>]` key overrides the project file |
| `approvals.tracker_move` (controls) | `ask` \| `auto` | `auto` | `core/projection.process` through `approvals.gate` |

All are per-project keys of the machine file or `projects/<name>.toml`; the defaults above are the machine
defaults. Existing settings used: `tracker`, `repo`, `key`, `skip_labels` (watched tags), `api`.

## Public tracker guard (`tracker_public`)

A project whose tracker is public sets `tracker_public = true` (the production GitHub project opts in; the machine
default is `false`, which changes nothing). `ports.tracker.build` then wraps the client in `core/public_guard.Guarded`,
so every adapter, plugin and import route that writes through a built client goes through one check, and the
`pr_reply` action checks its text too. The list is the private-name list of `core/deny_terms.py`: same file, same
loading, case-insensitive substrings (the text is also folded to NFKC and stripped of invisible format characters).

- Checked before any request: every string of a write's arguments, i.e. the rendered title, body and comment, label
  and status names, and any embedded metadata (an HTML comment in a body is part of the body). A bulk entry point,
  `public_guard.publish_all(project, writes)`, checks every write of a batch before sending the first.
- Text an adapter renders itself (status change, claim, release, finish, settle, close, block; for Forgejo also the
  execution marker, the executor line, the journal comments and the labels): the guard installs its check on the
  client (`vet`), and the card process hands it the final strings before its first request, label changes
  included, so the check sees what is sent. A client that cannot do this is refused for these writes, and so is
  `publish_all` (the final text exists only when the write runs, after the earlier ones).
- Fail closed: with the setting on, an absent, unreadable or empty list blocks every write, clean text included.
- Refused as not covered: a payload that is not text (bytes, a file, so attachments), and any method the guard does
  not know (for Forgejo `workflow`, `handoff_port`, `attach`).
- A refusal is `Blocked` (a `TrackerError`) and names the field and which numbered term of the list matched;
  neither the text nor a term is in it, and nothing is sent to GitHub.
- Outside the guard: a write made in the GitHub web UI or with another client, and pull request text sent through
  `gh` by the delivery code (it is covered by the code-scanning policy, which this setting does not change).

## Delivery events on the issue (`delivery = "pr"`)

A GitHub project's run moves its issue through `core/projection.py`; other trackers keep the move they had. The
project's `statuses` maps an event to a semantic status (the example is the recommended map, there is no built-in
default):

```toml
[statuses]
started = "working"
fix = "working"
published = "review"
pr_open = "review"
merged = "done"
```

- An event with no entry moves nothing, and a newer event replaces the stored projection of the issue
  (`<state dir>/projections/<number>.json`: run, event, status, verified head, state, attempts, diagnostic). It is
  the latest intent, not a status; the issue's own status stays the only one.
- Every projection asks `approvals.tracker_move`. `auto` writes; `ask` pins one question tied to project, run, event
  and verified head (`<project>/<run>/<event>@<head>`) and writes only after Yes. Pending, No or a dismissed question
  write nothing; an answer for an event that a newer one replaced is never read, so it cannot move the issue back.
- Before a write the issue is read: a status already held is not written again, and a closed issue is not reopened by
  a non-closing event. A failed or unknown write leaves the projection `pending` with a diagnostic; the next sweep
  reads the issue and writes what is still missing (status first, then the close).
- `done` is written only for the run's own PR, read as merged into the run's final target or the newest release
  (`baseRefName`; a fix run of a stacked PR keeps the final target of the run it fixes, not its PR's current base), with
  the head the forge reports for the merged PR as the verified head. A merge into another PR's branch (an intermediate
  merge of a stack) moves and closes nothing; a run whose issue number is not its own (a `PR-<n>` ref) is not projected; the
  issue of a stacked card is settled by its own merge or by reconciliation, which is not part of this delivery. In native
  mode one status write selects `done` and GitHub closes the issue; in `labels` mode the label and the close are two
  checked writes of the same projection, both behind the same gate. A closed issue confirms the terminal projection
  only when it is read as closed as completed; closed with no reason stays `pending` with a diagnostic, closed as not
  planned or a duplicate is skipped. The run leaves `PR_OPEN` only after its merge projection is stored.
- The PR names its issue by a plain `Issue #<n>` line; a closing keyword in the PR text (`Fixes #n`) (also `closes: <issue URL>`, `Resolves owner/repo#n`, `fix GH-n`) is rewritten to
  `Refs`, in the text of a new PR and of an update, so no Development link and no automatic close bypass the gate. Only `create` (a ready card) and `assign` assign, and a person's
  assignment in the GitHub UI does not make a native-mode issue takeable (it needs `issue_ready_label`).
