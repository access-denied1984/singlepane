# Findings ledger

`ledger/findings.jsonl` in the data repository (README, "Review data") holds one JSON object per finding.
Categories change only through a retro, so trends stay comparable; a new kind of finding goes to the
closest category and is raised at the next retro.

## Record

| Field | Meaning |
| --- | --- |
| `id` | `<project-prefix>-h<n>` for a human finding, `<project-prefix>-a<n>` for an agent finding. |
| `project`, `repo`, `stack` | Where it was found. `stack`: `ts-node`, `ts-react`, `go`, `python`, `ops`, or null. |
| `pr`, `path` | Pull request and file; `path` is null for a review summary. |
| `source`, `reviewer`, `lens` | `human` or `agent`; the reviewer's login or `subagent`; the review round for an agent (`pre-pr-1`..`pre-pr-3`, or the round's name). |
| `category`, `kind` | Category below; `S`, `T` or `O` (below); null for "Not a defect". |
| `confidence` | `high`, or `low` when the classification is a judgement call. A retro shows low-confidence records to the owner before building on them. |
| `summary` | One English line: what the defect is. |
| `verdict` | Agent findings: `accepted`, `rejected` (not a real defect), `deferred` (real, left on purpose), `suppressed` (the reviewer saw it but did not report it). Human findings: `accepted` (the defect is real on the merits, not merely fixed because it was asked), `disputed` (the comment is wrong or its fix is worse than an alternative), or null when not yet assessed. A human comment is a claim like an agent finding: retros and replay count only assessed records as defects. |
| `rule_existed` | Whether a written rule already covered it: true, false or null when not yet checked. |
| `target` | The kind of guidance that would prevent it (`core/knowledge-kinds.md`): `style`, `automation`, `work-rule`, `checklist`, `decision` or `preference`. |
| `rule_ref` | The id of the guide item that covers it (`BE-11`), or null. |
| `rule_status` | `covered` (an item exists and was broken), `not-covered`, or `contradicted` (the finding disagrees with an item). |
| `fix` | Commit that fixed it, if any. |
| `body` | Verbatim human comment; null for agent findings. |
| `recorded` | Date the record was added. |

## Kinds

- `S` — mechanically self-checkable: grep, the nearest sibling file, or re-reading one's own diff finds it.
- `T` — needs deliberate thinking: failure paths, timing, security, resource use, UX consequences.
- `O` — needs an outside view: design taste, product decisions.

## Categories

| Category | Typical form |
| --- | --- |
| Design/simplification | More layers or mechanism than needed; an existing mechanism or library does it. |
| Unhandled failure or edge case | Swallowed or misclassified error, a flow failing partway, a flag combination with no way back. |
| Breaks a local convention | Differs from how the project does the same thing elsewhere (helpers, layering, naming, visibility). |
| Duplicates an existing helper, constant or rule | Re-implements or hardcodes something that already exists. |
| Performance or resource use | Unbounded memory, repeated work, missing streaming or backpressure. |
| Change not carried to all affected paths | A changed concept still used the old way by another consumer. |
| Unclear name, comment or doc | Stale, misplaced or misleading wording; text describing a removed version. |
| Test quality or coverage | A test that cannot fail, overlaps another, or a branch with no test. |
| Frontend UX or form defect | Form state, input handling, feedback the user does not get. |
| Security, authz or abuse | Who can call it, input limits, what leaks. |
| Timing, race or stale state | State between async steps, concurrent work, stale data shown. |
| Not a defect | Question, clarification, praise. |

## Recording

- Records are made at the retro, from the data repository's `raw/`: the rounds of agent review saved by the implementer
  (`core/review.md`, "Output") and the human comments `scripts/collect.py` fetched for the repositories in
  `ledger/sources.json`. A record carries the comment's `url` or the round's file name in `run`; that is how
  `scripts/collect.py --status` tells what is still unassessed.
- Observations a reviewer listed as fine that a rule says are defects are recorded as `suppressed`.
- Records are appended, never rewritten, except to fill `verdict`, `rule_existed` or `fix` later.
