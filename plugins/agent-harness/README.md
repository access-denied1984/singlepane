# agent-harness

A Hermes desktop plugin for the [agent harness](https://git.example.invalid:3000/owner/config-repo/src/branch/master/harness)
epics. Limits of the subscription accounts are a different plugin (`agent-limits`); the two do not depend on
each other.

- A status-bar chip: `harness 2 ❓1 ✅1` = open epics, questions to the owner, epics ready to deliver.
- A page (**Agent harness** in the sidebar, or click the chip): every open epic as a card.
- A live card the assistant puts in a chat with a line `::epic{id="EC-2"}` (or `id="all"`): phase, who works now
  and for how long, tasks, the open question with answer buttons. It polls every 10 seconds while shown, and an
  epic it cannot find makes it ask the backend to read the state at once (an epic created a moment ago).

Two halves:

- `dashboard/` - the backend, runs in the Hermes gateway on the machine with the harness: `harness kanban list --json`
  (state files only, no provider call, no model turn), cached for 5 seconds. Harness path: env
  `AGENT_HARNESS_BIN`, default `~/agent-playbook/harness/harness`. Routes: `GET /epics`, `POST /refresh`.
- `desktop/plugin.js` - the window.

## Install

```bash
git clone <this repo> ~/hermes-plugins/agent-harness
ln -s ~/hermes-plugins/agent-harness ~/.hermes/plugins/agent-harness
hermes plugins enable agent-harness
```

Desktop app: Capabilities -> Plugins -> Rescan, then switch **Agent harness** on.

## Tests

```bash
python3 -m unittest discover -s tests
```
