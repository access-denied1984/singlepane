# Live check of a batch: a recipe for the main session (blocked, not run)

STATUS: BLOCKED AND NOT RUN. This file is a recipe, not a check and not a result. Nothing in it was executed by the
harness, by a background session or by the worker that wrote it: no game, no stand server, no lease, no grant.

Why it is blocked. The harness has no channel it can trust to bring the result of a live check: no operation that takes
«the live scenario of batch head <SHA> ran and its cleanup is done» from the main session and can tell the main session
from any other process of the same Unix user. What exists, checked in this repository:
- `lease.py` takes the holder from `--holder` or from the environment (`CLAUDE_CODE_SESSION_ID`, `CODEX_SESSION_ID`);
  its key files are `~/.acme/lease-keys/*`, mode 0600 of the one user, readable by every process of that user, a
  board worker included. A holder string, a flag and an environment variable are claims, not authentication.
- The stand server authenticates a session key and records its leases (`server/API.md` → «Аренды ресурсов узла»), but
  it records no live-check result for a commit, and its read endpoints give the harness no closed lease with a
  receipt (`GET /resource-leases` is by session key and lists open leases; `GET /owner-resource-leases` is by the
  admin cookie and lists open ones).
- The rule «game tools: main session» (`AGENTS.md` → «Механизмы по агентам») is a convention, not a mechanism.
- The harness's owner channels are the corkboard Yes/No and a tracker comment of a configured login: they carry the
  owner's word, not a live result.
So the harness takes no live result at all (`harness kanban …` has no command for it): a batch whose runbook table puts
the live check before the merge stays WAITING («живая проверка до вливания (live)…»), and a batch whose check follows
the merge ends in `awaiting-live-check` after the owner's word, never in `verified-live`. Whatever the main session
does with this recipe, the harness does not learn of it; the owner decides what a manual check means for a card.

The operation that would unblock it: an operation of the stand server (or of Hermes) that records, under the main
session's key, `{taskId, commit SHA, scenario, outcome, cleanupComplete}` and lets the harness read it back with a
credential no background worker holds. Until it exists there is nothing to wire; no flag, environment variable or
callable stands in for it.

## The recipe (for the main session, when the owner wants a manual check anyway)

Everything is addressed by what the harness itself reports; no placeholder is needed before it exists.

1. The batch and its head, read-only. `<checker run>` is the run `reh-<N>`/`<key>-<N>` of the check task:
   ```sh
   env -u PYTHONPATH /home/user/agent-playbook/harness/harness status                  # both limits below their maxima
   env -u PYTHONPATH /home/user/agent-playbook/harness/harness kanban show <checker run>   # "worktree", "batch": {"branch": …}
   git -C <worktree from the line above> rev-parse HEAD                              # = <SHA>, the batch head; note it
   git -C <worktree from the line above> status --porcelain                          # empty
   ```
   The worktree is the check task's, on the batch branch itself; the head is the one the final check ran on. Stop if a
   pool is closed or the reserve is thin.
2. Your own copy, by the stand skill («Копия своей выдачи»), no lease for it (the runbook: own copies need none):
   issue a grant with `POST /grants` (`note` = the check task's ID, one `{kind: server}` item, and a `{kind: client}`
   item only if the scenario needs one) under your session key. The response names the grant number: call it `<N>`,
   a result of this step, not an input. Wait for stage `ready` in `GET /grants/<N>`.
3. Put `<SHA>` on the copy: `stand/server-agent/server-release publish --commit <SHA> --grant <N> --wait 1800`, and, if the
   batch touches `addon/`, `node/tools/copy-deploy --grant <N> --source <SHA> --shim build`. Run both from a tree that
   has them, the repository's main tree on `master` is enough for the tools, the commit is `<SHA>`.
4. The scenario named in the check task's card («Живая проверка») through `POST /game/operations` on the copy; read the
   results with `GET /game/operations/<id>`, the state with `GET /game/state` and `GET /game/logs`.
5. A node resource (`farm_container`, `template`, `node`, `server_instance`) is out of this recipe; if the card names
   one, the lease steps of `docs/runbooks/agent-coordination.md` → «Аренды ресурсов узла» apply (`lease.py acquire`,
   `extend`, `release` with `{outcome, finalState, cleanupComplete}`), run by you, and the owner is told first.

## Expected results (all of them, or the check failed)

- `git -C <worktree> rev-parse HEAD` is `<SHA>` again after the scenario; the scenario results match the card; no
  error in `GET /game/logs`.
- After cleanup: `GET /grants/<N>` lists no copy, `lease.py status` shows no open lease of this session, the main tree and
  the check worktree are clean.

## Stop (any of these, then only the cleanup)

The batch head is not `<SHA>`; a server refusal you did not expect; a harness pool closes; a lease (if any) ended.

## Cleanup (always, also after a stop)

`DELETE /grants/<N>` and wait until the copies are gone; `lease.py status` shows nothing of this session (release any
lease with the true receipt); the session key is revoked by the person who issued it. Then tell the owner the result: it
is the owner's word that moves a card on from `awaiting-live-check`, not a command of the harness.
