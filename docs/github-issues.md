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
| issue list | `GET /repos/{r}/issues?state=open`, by `Link: rel="next"`; rows with `pull_request` are left out |
| one issue | `GET /repos/{r}/issues/{n}`; a payload with `pull_request` is no issue (`missing`) |
| blockers | `GET /repos/{r}/issues/{n}/dependencies/blocked_by` |
| sub-issues | `GET /repos/{r}/issues/{n}/sub_issues` |
| native status | one GraphQL query over the open issues, by cursor |

A list is complete or the read fails: a page the server repeats, a next link to another host or more than 500
pages raise. Rows seen twice are kept once (repository and number). Project drafts have no issue number and
are never listed.

## Cards

An epic is an open issue with sub-issues, named by its issue number (`name = "<n>"`, `title = "#<n> <title>"`).
A card is takeable only when it is open, has exactly one known `ready` status, a non-empty title and body, and
is assigned as `issue_readiness` asks (the authenticated login, case-insensitive; any other assignee means
`owned`). In `native` status mode it also needs the dispatch label (`issue_ready_label`).
Other answers: `closed`, `not-ready` (no status, an unknown or duplicate status, unassigned under
`assigned_ready`), `invalid-form`, `owned`, `inaccessible` (a record the credential may not read).

Status in `labels` mode is exactly one `status/*` label (names from `issue_statuses`, default `status/<name>`);
open/closed state is checked separately and wins. In `native` mode it is the Status of the item in `project_id`.

A blocker is settled only by a verified closure in this repository: closed as completed (or closed with no
recorded reason). Closed as not planned or duplicate settles only with `not_planned_settles`. Blockers of another
repository, pull requests and anything unreadable stay unsettled. A read that cannot be completed raises; it never
yields a takeable card. `missing` (404) is reported only after the repository itself reads.

## Settings inventory

| Setting | Type / variants | Default | Consumer |
| --- | --- | --- | --- |
| `issue_readiness` | `assigned_ready` \| `ready` | `assigned_ready` | `GitHubPort.refusal` |
| `issue_status_mode` | `labels` \| `native` | `labels` | `GitHubIssues.status_of` |
| `issue_statuses` | table `idea/ready/working/review/done/not_planned` -> name | `status/<name>`; native needs `ready` | status mapping |
| `issue_ready_label` | label name | `ready-for-work` | native readiness |
| `not_planned_settles` | bool | `false` | `GitHubPort.settled` |
| `issue_graph_page_size` | integer 1..100 | `100` | every list read |

All are per-project keys of the machine file or `projects/<name>.toml`; the defaults above are the machine
defaults. Existing settings used: `tracker`, `repo`, `key`, `skip_labels` (watched tags), `project_id`, `api`.
