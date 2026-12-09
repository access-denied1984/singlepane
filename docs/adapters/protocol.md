# Adapters in any language: the process bridge

An adapter is a program the engine starts and speaks **JSON lines** with: one JSON object per line on the program's stdin and stdout, UTF-8.
It serves one or more *ports* (`tracker`, `host`, `notify`) for one repository (or, for notifications, for the machine). The engine's
side is `singlepane/engine/bridge.py`; a working adapter is `examples/adapters/file-tracker/index.js` (Node.js, no dependencies; the
tracker port over a JSON file).

## Settings (machine layer, `engine.toml`)

```toml
[adapters.file]
command = ["node", "~/adapters/file-tracker/index.js"]    # a word that starts with ~ is expanded as a path
timeout = 60            # seconds a call may take; shipped in [adapter_defaults], with the three below
restart_wait = 5        # seconds a killed process waits before the next call starts a new one
max_line = 1048576      # the longest line (bytes) the engine accepts
log_line = 2000         # characters of a stderr line kept in the log
[adapters.file.env]     # {env:NAME}, {file:PATH} (the file's stripped text) or a literal
TOKEN = "{file:~/.config/file-adapter.token}"
[adapters.file.settings]    # passed to the program as is
file = "/home/me/tasks.json"

[repositories.demo]
tracker = "process:file"        # the tracker port is served by [adapters.file]
code_host = "process:file"      # (optional) the host port too: one program, one process
```

A secret reaches the program only as a path (`*_file`) or through `env`; no setting holds a secret value.

## Lines

The engine sends `{"jsonrpc": "2.0", "id": n, "method": "<port>.<method>", "params": {...}}`; the program answers with the line that has the
same `id`: `{"jsonrpc": "2.0", "id": n, "result": ...}` or `{"jsonrpc": "2.0", "id": n, "error": {"code": 1, "message": "...", "data": {"kind": "..."}}}`.
`kind` is one of `not_found`, `incomplete`, `stale_head`, `remote_moved`, `refused`, `unsupported`, `transient`, `other`
(missing: `other`); each port raises the exception its callers catch for it (`bridge.RAISES`). A line without an `id` and with the method
`changed` or `tap` is an event the program sends on its own.

Calls to one process are serialized: one request is on the wire at a time. **Anything but the answer's line** — a line that is not JSON
(a stray `console.log`), one longer than `max_line`, another `id`, the end of the program's output, no answer within `timeout` — kills the
process and fails the call as `transient`; the next call starts a new process after `restart_wait`. What the program writes to stderr goes
to the engine's log, redacted (a credential it was given becomes `***`) and cut at `log_line` characters.

## hello

The first request of every process: `{"protocol": 1, "ports": ["tracker", "host"], "repository": "demo" | null, "settings": {...},
"repository_settings": {...}}`. `repository_settings` is the repository's settings as a nested table (`repository_defaults` overlaid by the
repository's own keys; `statuses` is `{event: status}`; a secret is left out, a `*_file` key keeps its path). The answer is
`{"protocol": 1, "methods": {"tracker": ["task", ...]}}`. A protocol other than 1, or a method of a listed port that is missing, refuses the
repository (the engine names what is missing). The exception is the `host` port: a host lists the methods it implements, and the engine
refuses to enable a workflow whose steps need one it lacks (`supports()`); a call of an unlisted one fails as `unsupported`.

## Methods and answers

`docs/adapters/schema/methods.json` gives, for every method of the three ports, its named params and the schema of its result;
`values.json` holds the shared values (`Task`, `Epic`, `QueueEntry`, `Pr`, `Thread`, `Comment`, `Mention`, ...). The engine checks every answer
against them before it uses it; a violation fails the call as `other`, naming the path (`result[0].task.state: expected string, got 3`).
The schema language is a small subset: `type`, `required`, `properties`, `items`, `enum`, `nullable`, `additionalProperties`, and `$ref`
to `values.json#/<Name>`.

Tracker (`tracker.<method>`): `task`, `queue`, `set_status`, `blockers`, `add_blocker` (`{"number", "blocker"}`: `blocker` blocks `number`; `false` when the edge is there, and the write is read back), `blocking` (the open tasks `number` blocks), `close`, `closing_reference`, `epic`, `epic_tasks`, `epic_members` (the epic's member tasks, open and closed, as `Task` values with their counts; `[]` for an id that is no epic), `epic_of`,
`set_epic_status`, `close_epic`, `split`, `create_task` (`{"title", "body"}` and, only when there are any, `"labels"`, a list of label names: always a new task, its number), `attach` (`{"parent", "child"}`: `child` becomes a sub-task of the epic `parent`, an integer or a string as the tracker names its ids; `false` when it is one), `mentions`, `mention`, `open_labelled` (`{"label"}`: the open tasks, no PRs, that carry the label; `Task` values), `comment` (`{"number", "text"}`: post it and read it back; the comment's id); the last two are not in the `hello` contract: the source `tracker label` is an error for an adapter without them. `set_status` and `set_epic_status` get the status the settings map the
event to (`{"number", "event", "status"}`), so the program never needs the engine's event names. A task and an epic are two kinds of queue
entry (`{"kind": "task", "task": {...}}`), a task's number and an epic's id never collide.

Every write the engine makes through an adapter passes the forbidden-words check of a `public` repository first, as the built-in
adapters' do.

## Reloading

Changing `[adapters.<name>]` and reloading the settings stops that adapter's processes; the next call starts a new one. The daemon's stop
stops them all.

## Code hosts, notifications and events

`code_host = "process:<name>"` serves the `host` port (`pr_for_branch`, `open_pr`, `merge(pr, head)` and the rest of `methods.json`); `merge` of a head
that is no longer the PR's raises `stale_head`. `telegram.via = "process:<name>"` serves `notify` for the machine: `send` gets every item after the
forbidden-words check (an item holding one is logged and never sent); any error of `send` or `close` is a notification error the daemon logs.
Taps are events, not `taps` results: `{"method": "tap", "params": {"qid", "option", "user"}}`, answered when `user` is one of `telegram.owners`.
`{"method": "changed", "params": {"refs": ["<repository>#<reference>", ...]}}` wakes those references at the next tick (reason `adapter <name>`);
`{"repository": "<r>"}` polls that repository at the next tick. A reference or repository the process does not serve is dropped and logged.
`examples/adapters/file-tracker/index.js` serves all three ports (a bare repository, a notes file, a tap on request).

## Checking an adapter

`singlepane engine adapter check <name> --repository <r> [--task N] [--pr N] [--write]` runs every read method of each port the adapter serves
for `<r>` (the tracker's, the code host's, `notify`'s `taps`) and checks each answer against `methods.json`. One line per method:
`passed`, `failed` (with the path of the wrong value, e.g. `result.number: expected integer`) or `not exercised` (the object it needs is
absent: no epic, no pull request, a code-host method the adapter does not list). The objects are `--task` / `--pr`, else the first entries of
`queue()` / `open_prs()`. The exit status is 1 when any line failed, 2 when the command refused to run.

`--write` is for sandbox repositories only: it is refused, before any call, unless the repository is in `adapters.<name>.sandboxes`
(machine layer), `--task` is given, and `adapters.<name>.check_event` (shipped `taken`) is an event of the repository's `statuses`. It then
`split`s the task into one child `adapter check <utc time>`, sets the child's status to `check_event` and reads it back as the mapped status,
closes it with the repository's `close_reason` and reads it back closed. When the adapter returns no child the later steps are
`not exercised`; a failing step names the child (`#<number>`) so it can be cleaned by hand. An adapter that serves `notify` is sent one item
`adapter check`. The check never calls a code-host write method.

`examples/adapters/github-reader/index.js` reads the GitHub REST API (settings `slug`, optional `token_file`) and refuses every write; it is
what `adapter check` was tried against on a sandbox repository.
