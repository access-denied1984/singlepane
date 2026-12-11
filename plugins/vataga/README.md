# vataga

A Hermes desktop plugin: the engine's own page in one tab, and the Telegram buttons of the engine's questions.

- `dashboard/` - the backend in the Hermes gateway. It calls `vataga engine endpoint`. Route: `GET /page` (see `dashboard/plugin_api.py`).
- `desktop/plugin.js` - the window: a sidebar entry and the page embedded in a frame.

`vataga install` links this folder into `~/.hermes/plugins/` and every profile, like the other plugins, and runs `vataga engine setup --host hermes` (it writes `telegram.via = "hermes"` into the machine's `engine.toml` only when that key is not set there).

With `telegram.via = "hermes"` the gateway loads `register(ctx)`, which adds a Telegram handler for the `sp:` buttons of the engine's questions; it forwards each tap to the local API (`POST /api/answer-tap`).

## Tests

```bash
python -m pytest -q plugins/vataga/tests
```
