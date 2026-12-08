# Queue tree: live acceptance (Q11, #439)

Run on the sandbox repository `access-denied1984/harness-sandbox` with a test daemon config, against the spec's
"Done when" 1-4 of #425. The numbers are the ones the acceptance run recorded; the raw request logs were not kept in
the repository.

## Result

| # | Criterion | Outcome |
|---|-----------|---------|
| 1 | A poll over an unchanged tree | Counts met. Requests: +0 x 200, +3 x 304, none for waiting tasks. Engine time 0.08 s; wall 2.0-2.25 s, which is 3 x ~0.65 s of tracker latency, so a "< 2 s" bound is not met on wall time. |
| 2 | First poll after a restart over the kept tree | Written counts met: 3 x 200 queue reads, 0 blockers reads. The poll took 227 s and 486 requests, from per-task fact reads of every non-resting task (`read_known` -> `run.read`). |
| 3 | An edge added or removed is picked up | Passes with webhooks off. Webhooks on: not run. |
| 4 | The list read fails | 0 requests beyond the failed read, nothing stepped, tree unchanged. |

## Accepted by the owner

Criteria 1, 3 (webhooks off) and 4 pass; 2 meets its written counts. The 227 s first poll goes to a follow-up.

## Follow-ups (outside this card)

- A restart should not re-read the facts of every kept non-resting task (`read_known` -> `run.read`): 486 requests,
  227 s after a restart over the kept tree.
- `queue.parallel=0` still runs unslotted steps.
- Criterion 3 with webhooks on was not run.
