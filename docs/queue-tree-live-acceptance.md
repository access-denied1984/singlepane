# Queue tree: live acceptance (Q11, #439)

Run on the sandbox repository `access-denied1984/harness-sandbox` with a test daemon config, against the spec's
"Done when" 1-4 of #425. The results are stated as measured. The per-poll request logs were not kept; the transport
counts and timings below are the figures recorded at the run, not a fresh capture.

## Result

| # | Criterion | Outcome |
|---|-----------|---------|
| 1 | A poll over an unchanged tree | **Fails the written wall-time bound.** Requests pass: +0 x 200, +3 x 304, none for waiting tasks. Wall time 2.0-2.25 s fails the "< 2 s" bound; of it 1.93 s are the 3 GitHub round trips and 0.08 s is engine time. |
| 2 | First poll after a restart over the kept tree | Written counts met: 3 x 200 queue reads, 0 blockers reads. The first poll took 227 s and 486 requests; they come from `read_known` fact reads (`run.read`) of every non-resting task, not from the queue tree. Open follow-up. |
| 3 | An edge added or removed is picked up | Webhooks off: passes. Webhooks on: not run: the webhook endpoint is set up after this merge. |
| 4 | The list read fails | 0 requests beyond the failed read, nothing stepped, tree unchanged. |

## Transport counts and timings

| Poll | 200 | 304 | Blockers reads | Wall | Engine |
|------|-----|-----|----------------|------|--------|
| Quiet poll, unchanged tree (1) | 0 | 3 | 0 | 2.0-2.25 s | 0.08 s |
| First poll after restart (2) | 3 queue reads (+ fact reads) | n/r | 0 | 227 s | n/r |
| Failed list read (4) | 0 beyond the failed read | 0 | 0 | n/r | n/r |

The restart poll made 486 requests in total (n/r: not recorded separately by status).

## Follow-ups (outside this card)

- Criterion 1: the wall-time bound is not met; 1.93 s of the 2.0-2.25 s are 3 GitHub round trips.
- A restart should not re-read the facts of every kept non-resting task (`read_known` -> `run.read`): 486 requests,
  227 s after a restart over the kept tree.
- Criterion 3 with webhooks on, once the webhook endpoint exists.
- `queue.parallel=0` still runs unslotted steps.
- Per-poll raw logs were not captured; a rerun of one quiet poll and one restart poll is needed to paste them.
