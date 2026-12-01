# singlepane

A Hermes desktop plugin that shows the whole agent harness in one tab: the limit windows of every subscription
account (status-bar chip `W 17·64` and a panel), the work mode chip, the Start / Stop / Stop all buttons, the queue,
capacity, settings per project, and the live card `::epic{id="EC-2"}` (or `id="all"`) for a chat. It holds every
view of `agent-harness` and `agent-limits`, which stay as they are until they are removed.

- `dashboard/` — the backend in the Hermes gateway. It calls `singlepane …`, and `harness …` where `singlepane`
  is not on PATH. Routes: see `dashboard/plugin_api.py`.
- `desktop/plugin.js` — the window: two chips, the page, the sidebar entry, the chat card.

`singlepane install` links this folder into `~/.hermes/plugins/` and every profile, like the other plugins.

## Tests

```bash
python -m pytest -q plugins/singlepane/tests
```
