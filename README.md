# singlepane

A single pane for AI coding agents. singlepane runs tracker cards as separate agent sessions with distinct roles
(writer, reviewer, orchestrator) and keeps the work inside the limits of your existing subscriptions.

It is a deterministic program: it does not run a model itself. The writing and the review are sessions of
[Hermes Agent](https://hermes-agent.nousresearch.com/docs) profiles, one profile per subscription account.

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
singlepane --help                      # every command
singlepane status                      # limit windows of every account
singlepane kanban start <project> <N>  # run one tracker card
singlepane kanban list                 # list runs
```

Machine settings (accounts, paths) are a TOML file; start from
[`docs/machine.example.toml`](docs/machine.example.toml).

## Documentation

Start with [`docs/README.md`](docs/README.md). Other entry points: [`docs/events.md`](docs/events.md),
[`docs/engine-trackers.md`](docs/engine-trackers.md), [`docs/github-issues.md`](docs/github-issues.md),
[`docs/glossary.md`](docs/glossary.md).

## License

MIT, see [`LICENSE`](LICENSE).
