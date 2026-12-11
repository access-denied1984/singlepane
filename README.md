# vataga

A single pane for AI coding agents. vataga runs tracker cards as separate agent sessions with distinct roles
(writer, reviewer, orchestrator) and keeps the work inside the limits of your existing subscriptions.

It is a deterministic program: it does not run a model itself. The writing and the review are sessions of
[Hermes Agent](https://hermes-agent.nousresearch.com/docs) profiles, one profile per subscription account.

## The old name

The project was called `singlepane` until 2026-12-10. For one transition period the command `singlepane` prints a notice and runs
`vataga`; a `SINGLEPANE_*` environment variable is read when its `VATAGA_*` name is not set; and `~/.config/singlepane`,
`~/.local/state/singlepane` and `~/.local/share/singlepane` are read when the `vataga` folder does not exist. Each fallback is logged once.

## What it does

- Takes one tracker card and runs it on the Hermes Kanban board: makes the worktree, runs the project's checks,
  pushes the branch and opens the pull request.
- Splits the work by role. One session writes, another reviews, a third routes the result; each reads its own role file.
- Chooses who does what by the load of each subscription account, so one account is not drained while others are idle.
- Stops review loops with a round limit that lives in code, not in a prompt.
- Reports the limit windows of every account and whether it may take another turn.
- Keeps a read-only history of every card (attempts, reviews, checks, PR, merge) that the Desktop plugin shows.

## Roles

| Role | Does |
| --- | --- |
| Writer | Implements the card on its own branch and hands it to the reviewer |
| Reviewer | Reviews in one pass and answers with changes or a verdict |
| QA | Checks the result on a stand before the merge, where the project asks for it |
| Orchestrator | Decides what a verdict leads to when the card needs a decision |
| Architect, critic | Design and challenge work in a dialogue, before cards are written |

## Requirements

- Python 3.11 or newer
- Hermes Agent with one profile per subscription account
- A tracker the project is configured for (GitHub issues are supported)

## Usage

```bash
vataga --help                      # every command
vataga engine daemon               # keep the queue and move the tasks on
vataga engine queue                # the queue: mode, parallel and the tasks in the owner's order
vataga engine tasks                # each task: its step, since when, its PR
vataga engine inbox                # what the engine asks of the owner
```

The engine's settings are described in [`docs/engine-settings.md`](docs/engine-settings.md).

## Documentation

[`docs/engine-settings.md`](docs/engine-settings.md), [`docs/engine-trackers.md`](docs/engine-trackers.md),
[`docs/adapters/`](docs/adapters), [`product/glossary.md`](product/glossary.md).

## License

MIT, see [`LICENSE`](LICENSE).
