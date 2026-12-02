# GitHub Issues as a tracker (read side)

`tracker = "github"` reads a project's queue from the issues of its GitHub repository and hands it to the planner
through `planning_port(project)`; `singlepane tracker epics|cards <project>` and `tick --dry-run` show it without
starting work. Nothing is written: every write method answers `unsupported` (`write=none`) before a request.

Code: `singlepane/adapters/github/issues_client.py` (tracker client, factory), `issues_plan.py` (planning port),
`issues_transport.py` (HTTP, Link pagination, error classes). The repository is the one `gh repo view` names in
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

## Settings inventory

| Setting | Type / variants | Default | Consumer |
| --- | --- | --- | --- |
| `issue_readiness` | `assigned_ready` \| `ready` | `assigned_ready` | `GitHubPort.refusal` |
| `issue_status_mode` | `labels` \| `native` | `labels` | `GitHubIssues.status_of` |
| `issue_statuses` | table `idea/ready/working/review/done/not_planned` -> name (native: status name or id), one name per status | `status/<name>`; native needs `ready` | status mapping |
| `issue_ready_label` | label name | `ready-for-work` | native readiness |
| `not_planned_settles` | bool | `false` | `GitHubPort.settled` |
| `issue_graph_page_size` | integer 1..100 | `100` | every list read |
| `tracker_public` | bool | `false` | `ports.tracker.build` wraps the client in `core/public_guard.Guarded`; `actions.perform_reply` |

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
