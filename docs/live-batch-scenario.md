# Live check of a batch: the scenario for the main session

STATUS: PREPARED, NOT RUN. Nothing below was executed by the harness, by a background session or by the worker that
wrote it: no game, no stand server, no lease, no grant. The main session runs it, one executor, when the owner has a
channel that permits live effects (`live_handoff.NO_CHANNEL` permits nothing today). This is the live check of
ACME-TRACKER-HARNESS.8 #499: «на выделенной партии подтвердить проверку текущей головы, передачу игровых действий
основной сессии и уборку». Production `acme` stays a preview; the batch is on a dedicated sandbox project.

Names in `<angle brackets>` are filled in by the main session from the run; every other word is exact.

## Target resource

- The session's own grant copy: `grant:<N>`, one `{kind: server}` item (a copy of the stand server, its base a snapshot
  of the stand's base without secrets) and, only if the batch's scenario needs a client, one `{kind: client}` item.
  It is the session's own copy: per the runbook it needs no lease (`docs/runbooks/agent-coordination.md`, «Аренды
  ресурсов узла»: «Свои копии выдачи аренды не требуют»).
- A node resource (`farm_container`, `template`, `node`, `server_instance`) is out of this scenario. If the batch's card
  line names one, the steps marked LEASE below apply, and the handoff must list that resource: `authorize` denies
  a step on it without a lease of this session that is neither released nor expired.
- Data: the dedicated sandbox data of the batch's check task (`<ID check task>`), never production data.

## Before the main session starts

1. Limits and the batch, read-only, from the worktree of the check task `<checker worktree>`:
   ```sh
   env -u PYTHONPATH /home/user/agent-playbook/harness/harness status          # both limits below their maxima, with reserve
   git -C <repo> rev-parse refs/heads/<batch branch>                           # = <SHA>; note it
   git -C <checker worktree> status --porcelain                                 # empty
   ```
   Stop here if a pool is closed or the reserve is thin; this scenario waits for the next window.
2. The handoff (a paper; runs nothing), prepared by the harness side with the exact steps below:
   ```sh
   env -u PYTHONPATH python3 -I -c '
   import sys; sys.path.insert(0, "/home/user/agent-playbook/harness")
   from agent_harness import live_handoff as h
   steps = [h.Step(**s) for s in STEPS]    # STEPS: the table in "Steps" below, as dicts
   print(h.prepare("<repo>", branch="<batch branch>", holder="<agent>:<session id>", steps=steps, store="<store dir>"))'
   ```
   `holder` is the main session's key as `lease.py` names it (`claude:<id>` / `codex:<id>`). The handoff is bound to
   `<SHA>`; any new commit on the batch branch voids it.

## Steps (each is asked of `live_handoff.authorize` before it runs; a refusal is a stop)

| name | effect | resource | command | expected |
|---|---|---|---|---|
| head | read | grant:<N> | `git -C <repo> rev-parse refs/heads/<batch branch>` | equals `<SHA>` |
| grant | game | grant:<N> | `POST /grants` with `note=<ID check task>`, one `{kind: server}` (+`{kind: client}` if needed) item, under the session key | `201`, grant number `<N>` |
| ready | read | grant:<N> | `GET /grants/<N>` until stage `ready` (`clientUp=true` for a client) | `ready`, within the wait of `server/API.md#выдача-сессии` |
| deploy-server | stand_server | grant:<N> | `stand/server-agent/server-release publish --commit <SHA> --grant <N> --wait 1800` | exit 0, the copy runs `<SHA>` |
| deploy-addon | game | grant:<N> | `node/tools/copy-deploy --grant <N> --source <SHA> --shim build` (only if the batch touches `addon/`) | exit 0 (exit 3: restart the client per `skills/stand`, then repeat) |
| scenario | game | grant:<N> | the check task's one scenario, through `POST /game/operations` (`Idempotency-Key` UUIDv7, `containerId` of the copy) | each result `GET /game/operations/<id>` as the check task's card says |
| state | read | grant:<N> | `GET /game/state?containerId=<copy>` and `GET /game/logs?containerId=<copy>` | state equals the scenario's expected state; no error in the log |
| head-again | read | grant:<N> | `git -C <repo> rev-parse refs/heads/<batch branch>` | still `<SHA>` |
| cleanup | game | grant:<N> | `DELETE /grants/<N>` | copies leave, `GET /grants/<N>` no longer lists them |
| lease-clear | read | grant:<N> | `.agents/skills/stand/lease.py status` | no open lease of this session, no resource awaiting reconcile |

LEASE variant, only for a node resource named by the check task: before `deploy-*`, step `lease` (effect `lease`):
`.agents/skills/stand/lease.py acquire <request.json>` (resources, `taskId`, `targets`, `actions`, `rollbackPoint`,
`cleanup`, `ttlSec`), expected exit 0 with the lease ids; a `resource_leased` refusal (exit 1) is a stop, not a wait
loop. Every acting step after it is asked with that lease (`Lease(id, holder, expires_at, released)` as the server
answered); work longer than the term: `lease.py extend <id> --minutes N` before it ends, never after. At the end
`lease.py release <id> <receipt.json>` with `{outcome, finalState, cleanupComplete}`; unfinished cleanup is
`cleanupComplete: false`, never a guess.

## Expected results (all of them, or the check failed)

1. Every acting step was permitted by `authorize` while the batch head was `<SHA>` (and the lease, if any, live).
2. The scenario's results match the check task's card; no step was run by a background session.
3. After `cleanup`: no grant copy of `<N>`, no open lease, `git status` of the main tree and the checker clean, the
   batch ref still `<SHA>`.

## Stop (any of these; do nothing further except cleanup)

- `authorize` raises `Denied` (no channel, head moved, lease expired or released, another holder, unknown step or resource).
- The batch head is not `<SHA>`, a pool of the harness closes, a server answer is a refusal you did not expect.
- A step takes longer than its term: do not extend after the lease ended; start the cleanup.

## Cleanup (always, also after a stop)

1. `DELETE /grants/<N>`; wait until the copies are gone (`GET /grants/<N>`); the session key is revoked by the person
   who issued it (`node/tools/session-key revoke`), not by the agent.
2. `.agents/skills/stand/lease.py status` shows nothing of this session; release any lease with the true receipt.
3. Record the result, from the main session, on the SHA only:
   ```sh
   env -u PYTHONPATH python3 -I -c '
   import sys; sys.path.insert(0, "/home/user/agent-playbook/harness")
   from agent_harness import live_handoff as h
   hand = h.load("<store dir>", "<batch branch>")
   print(h.record_result(hand, "<repo>", sha="<SHA>", passed=<True|False>, cleanup_complete=<True|False>))'
   ```
   `record_result` refuses a head that moved and a pass with unfinished cleanup. Then the check task's `deliver`
   (`batch_delivery.deliver(..., evidence=<that Evidence>)`) merges, or — after the merge in the `after` mode —
   `finish_live`. Do not mark the game done before this evidence exists.
