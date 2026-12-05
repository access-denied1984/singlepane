# singlepane

A Hermes desktop plugin that shows the whole agent harness in one tab: the limit windows of every subscription
account (status-bar chip `W 17·64` and a panel), the work mode chip, the Start / Stop buttons, the queue,
capacity, settings per project, the read-only History tab of a task or a colleague PR review (with a button that opens an unsent discussion draft for an orchestrator), and the live card `::epic{id="EC-2"}` (or `id="all"`) for a chat.

- `dashboard/` — the backend in the Hermes gateway. It calls `singlepane …`. Routes: see `dashboard/plugin_api.py`.
- `desktop/plugin.js` — the window: two chips, the page, the sidebar entry, the chat card.

`singlepane install` links this folder into `~/.hermes/plugins/` and every profile, like the other plugins, and runs `singlepane engine setup --host hermes` (it writes `telegram.via = "hermes"` into the machine's `engine.toml` only when that key is not set there).

With `telegram.via = "hermes"` the gateway loads `register(ctx)`, which adds a Telegram handler for the `sp:` buttons of the engine's questions; it forwards each tap to the local API (`POST /api/answer-tap`).

## Tests

```bash
python -m pytest -q plugins/singlepane/tests
```
