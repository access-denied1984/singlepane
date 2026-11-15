# agent-limits

A Hermes desktop plugin: a status-bar chip with the limit windows of every subscription account the agent
harness uses (`W 17·64` = work Claude, 5 hours 17%, week 64%), coloured green / yellow / red, plus a page
(**Agent limits** in the sidebar, or click the chip) with reset times, the reason a pool is closed and the
harness's open epics with their questions to the owner.

Two halves:

- `dashboard/` — the backend, runs in the Hermes gateway on the machine with the
  [agent harness](https://git.example.invalid:3000/owner/config-repo/src/branch/master/harness): it calls
  `harness status --json` (provider usage, no model turn) at most every 5 minutes in the background and
  `harness epics --json` every 20 seconds. Harness path: env `AGENT_LIMITS_HARNESS`, default
  `~/agent-playbook/harness/harness`.
- `desktop/plugin.js` — the window: chip, page, sidebar entry, and a live card the assistant can put in a chat
  with a line `::epic{id="EC-2"}` (or `id="all"`): phase, who works now and for how long, tasks, the open
  question with answer buttons, limits. Polls the backend every 20 seconds while shown.

## Install

On the gateway machine (the backend):

```bash
git clone <this repo> ~/hermes-plugins/agent-limits
ln -s ~/hermes-plugins/agent-limits ~/.hermes/plugins/agent-limits
hermes plugins enable agent-limits
```

In the desktop app (the window), when it connects to a remote gateway: Capabilities → Plugins → Install from
Git with this repository's URL and the Desktop target, then switch **Agent limits** on. With a local gateway the
desktop half is picked up from the linked package (Capabilities → Plugins → Rescan, then switch it on).

## Tests

```bash
python3 -m unittest discover -s tests
```
