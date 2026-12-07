# Forgejo's answers to a dependency change

Recorded on a Forgejo sandbox (`anon/harness-sandbox`, host shown as `forgejo.example`; server version `15.0.10+gitea-1.22.0`).
Two issues were created: A (#20) and B (#21). Each step is one read of
`GET /repos/anon/harness-sandbox/issues?state=all&type=issues&limit=50`; only the rows of A and B are kept.

| Step | Write before the read | `updated_at` of A | `updated_at` of B | List `ETag` | Other row fields that changed |
|---|---|---|---|---|---|
| 0 `issue_rows_before.json` | A, B created | `…:15Z` | `…:15Z` | none | – (baseline) |
| 1 `issue_rows_after.json#added` | `POST /issues/21/dependencies {index: 20}` ("B depends on A") | **changed** (`…:17Z`) | **changed** (`…:17Z`) | none | none |
| 2 `issue_rows_after.json#closed` | `PATCH /issues/20 {state: closed}` | **changed** (`…:20Z`) | unchanged (`…:17Z`) | none | A: `state` open→closed, `closed_at`; B: none |

## Findings

- **Adding an edge moves `updated_at` of both issues**, the blocked one (B) and the blocker (A). No other field of the row moves.
- **Closing a blocker moves only the blocker's row.** B's row is byte-identical before and after; the list does not tell that B became free.
- **The list rows carry no dependency fields at all**: no `issue_dependencies_summary`, no blocked-by count, no sub-issue count
  (unlike GitHub). So `open_blockers`, `blockers_total` and `subtasks` of `ports.Task` stay `None` for Forgejo, and
  `queue_tree.blockers_due` keeps every open Forgejo node due at each poll (the blockers of B are read with
  `GET /issues/{n}/dependencies`).
- **This Forgejo sends no `ETag`** (nor `Last-Modified`) on the list, only `x-total-count`; a conditional GET cannot be used for
  it. A change of the list is seen by comparing `updated_at` (and `state`) of the rows.
- Consequence for the tree: a new edge is visible as a moved `updated_at` of the blocked issue (a cue to re-read its blockers);
  a closed blocker is visible only as the blocker's own `state`, so `queue_tree.closed` must free the blocked nodes from the tree,
  not from B's row.

The three files were taken from one run; A and B were closed at the end.
