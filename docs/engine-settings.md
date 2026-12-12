# Settings in the UI

The page's **Settings** tab shows every key of the engine's settings (`vataga/engine/settings.py`, `SPEC`) and
writes the ones the owner may change. It is a form over the same layers the engine reads; no key has code of its own
except the providers and roles views.

## Layers

A key's value comes from the first layer that has it: **this machine** (`engine.toml` beside the machine file), then
the **settings repository** (`repositories/<name>.toml`, when a repository is selected), then the **recommended**
values shipped with the engine. The page labels each field with its layer. `Reset to recommended` removes the key from
`engine.toml`, so the layer below shows again.

The UI writes only the machine's `engine.toml` (and role instruction copies under `<machine folder>/roles/`). It never
writes the settings repository and never runs git. A file is written only after the edited machine layer passes every
check `settings.load` runs, for the merge without a repository and for every repository the settings list; an error
names the key (and the repository) and nothing is written.

## Keys

In the API a key is written in TOML dotted-key syntax: segments joined by `.`, a segment quoted unless it is
`[A-Za-z0-9_-]+`, e.g. `queue.parallel`, `repositories."o/app.example".public`, `workflows.task.edges."merge: behind".to`.

- `GET /api/settings` gives the list of sections; `?section=<path>` one of them, `?repository=<name>` everything of one
  repository (see "Reading by section").
- `PUT /api/settings` takes `{"version", "repository"?, "set": {key: value}, "reset": [key]}`. A new provider is one
  `set` of several leaves of one name.
- Keys the engine calls secret (a name with `token`, `key`, `secret` or `password`, and `agents.*.env` values that are
  not a single reference) are shown as `set` / `not set` and are not settable from the UI. `agents.*.env` entries are
  written as references only: `{word}`, `{env:NAME}` or `{file:PATH}`.
- Every answer, error and event passes through a redaction of the secret values the layers hold.

## Schemes: `nodes`, `edges`, `interrupts`

A workflow with `nodes` is a scheme. Its keys live under `workflows.<w>` (and `repositories.<r>.workflows.<w>`), one leaf each:
`start`, `on_end`, `again_when`, `starts_when`, and the tables `nodes.<id>`, `edges.<id>`, `interrupts.<id>`. An id holds spaces and `:` but no `.`,
so a key with one is quoted: `workflows.task.edges."reviewer: no_go".to = "@owner"`.

- The layers merge leaf by leaf: a machine `engine.toml` that sets `edges."reviewer: no_go".to` changes that leaf and nothing else of the edge.
  `disabled = true` on a node, edge or interrupt removes the entry of every lower layer.
- A repository's own `repositories.<r>.workflows.<w>.*` leaves are laid over the global ones; each repository's merge is checked on its own, and an
  error names the file, the path, the key and the repository.
- A key a scheme does not have stops the load (`unknown key`), naming the layer file and the key.
- The check is `scheme_check.check` (the same one the scheme's own tests use): an edge to a node that does not exist is an error in every layer,
  the shipped one included. The first error stops the load; the others are in `Settings.problems`, the warnings in `Settings.warnings`.
- A workflow has `steps` or `nodes`, not both: setting both is an error naming both keys (until the old format is gone).
- A settings reload (a file edit or a PUT) with a scheme that does not pass keeps the old settings and logs the error.
- `options` of an `ask` node are at most three, each of one to three words.
- A `command` node runs `run`, a program and its arguments, in the task's worktree; no shell parses them. The words `{folder}`, `{branch}`,
  `{head}`, `{ref}`, `{file:PATH}` (the file's content) and `{env:NAME}` are replaced; another `{word}`, or a `NAME` that `env` does not list,
  is a load error. The process gets the daemon's variables `env` names and `RUN_DIR`, nothing else (list `PATH` or `HOME` if it needs them).
  The results are `ok` (exit 0), `failed` and `timeout` (killed because it was still running after `timeout` seconds when the engine next
  looked, so one that ended before that look is `ok` or `failed`; without the key there is no limit; a child started without `RUN_DIR`
  in its environment is not found and survives a timeout or a stop), with
  `data: {exit, tail}`; an output that holds a secret is `***`. Secret means: a secret of the settings, a `{file:}` or `{env:}` value of
  `run`, and a variable of `env` whose name says it is one (such as `token`, `key`, `secret`, `password`); the value of another variable,
  for example a URL with a password inside, reaches the journal if the command prints it. The node needs `repeat = "safe"` or a `done_when`: a run that left no
  result is started again, and a true `done_when` is `ok` without a process.

## `daemon.python`

The interpreter the engine's systemd unit (`vataga engine install`) runs, and the one each installed version's virtual
environment is built from (the launcher runs that environment's `python`, which stays with the version). Machine-only. The shipped default is the name `python3`: the first executable of that name on `PATH`
whose directory is not a virtual environment's `bin` (a `pyvenv.cfg` beside it, or the active `VIRTUAL_ENV`), so removing the
environment that ran the install does not break the unit or the hooks. A value with a `/` is a path and is used as given. The
unit also sets `Environment=PYTHONPATH=<clone>`, which brings the engine's own code but not its dependencies. The QA scenario
reader (`vataga/engine/walk/scenarios.py`) needs the third-party package `gherkin-official` (version 43.1 or newer): install
it where the unit's interpreter, this one, can import it. An installed version does not install it either: its environment
sees only the site directories of the Python that ran the install. `vataga doctor` (check `interpreters`) names a launcher or unit file whose interpreter does not exist.

## `queue.take`: which cards make the queue

`queue.take` (shipped `status`; machine and settings layers) and `repositories.<r>.queue_take`, which wins for its repository.

- `status`: every card in the repository's queue status (`statuses.queue`); those `queue.order` names go first, the others follow
  as the tracker lists them.
- `order`: only the cards `queue.order` names. A name is `<repository>#<number>`: a task, or an epic, which stands for its open
  tasks in dependency order (an epic workflow's own reference, `<repository>#epic-<number>`, names the same epic). A named card
  is taken while it is open, whatever its status; nothing else is taken. Cards in the queue status that are not named are not
  started; the queue lists them as "not in the order". The sources that are not the queue (pull requests, mentions) are not
  affected.

A run already under way finishes whatever the setting becomes; a change applies to the next pick. `GET /api/queue` has `take`
(the value per repository), `not_in_order` (`ref`, `title`) and `unresolved` (`ref`, `reason`: `closed`, `unknown`,
`no open task`); `vataga engine queue` prints the same.

Under `order` the queue screen's "add" and "remove" still change only a card's status: they move a card the order does not name
into or out of "not in the order", and a named card stays in the queue; neither changes what is taken. A named epic's tasks are
shown at the epic's place; a task named by itself and through its epic stands where it is named first. Dragging a row (or "move to top") moves the names, it does not change them: an epic stays
one name, placed where the first of its tasks' rows is, a name with no row moved (closed, unknown, an epic with no open task) keeps
its place, and a card that no name stands for is not added. When any repository takes by order, the screen sends the moved rows as
`PUT /api/queue {"rows": [...]}` for this; `{"order": [...]}` replaces `queue.order` as given.

A task that already works against its epic's branch (`epic_branch`) keeps that epic, also when the epic leaves `queue.order` or the
queue status. A name that is no card (a pull request, a comment) orders its own source and is not listed as unresolved.

## `stack_in_epic`

`repository_defaults.stack_in_epic` / `repositories.<r>.stack_in_epic` (bool, shipped `false`, next to `stack_on_blockers`). With `epic_branch`
on, a member of an epic whose one undelivered member blocker has an open PR starts on that PR's branch; its own PR is retargeted onto the epic
branch when the blocker merges, and the `merge gate` holds it until then. A member with two undelivered member blockers, a blocker without a PR, or
another blocker beside the member (an outside one with an open PR included) waits as without the setting. `task local` ignores it. The setting needs
`merge_method = "merge"`: squash and rebase rewrite the blocker's commits, so the settings check refuses the pair, naming both keys.

## `daemon.queue_refresh`

Seconds between two full rebuilds of the queue tree from the tracker (shipped 1800; machine and settings layers). It replaces
`daemon.epic_refresh`: the old key is refused with a message naming the new one. The snapshot of an epic (members, their
states, dependency order) is derived from the tree, so this is the only timed read of an epic; a member the engine closes
shows at once.

## `daemon.idle_notice`

Seconds (shipped 900; machine and settings layers; 0 = off). When a repository has a free slot (fewer running agents and
steps than `queue.parallel`), the last poll found a task the daemon could start (not held by a blocker, not waiting for an answer, not
ended or given up), starting is allowed (`queue.mode`, GitHub's rate reserve) and no step of the repository has started for
this long, the inbox shows one notice, "the queue stands still", in the repository's journal 0 (like the GitHub rate-limit
notice). The next start of a task of the repository closes it; a stall after that posts a new one.

Independent of this setting, a poll that takes longer than `daemon.poll_interval` is logged with its seconds and the
transport's request counts of the last hour.

## `report.reading_reuse`: a recent limit reading is not read again

Before a role starts the engine reads each subscription's limits (`claude -p /usage`, the Codex app-server). The readings are
written to `<state>/providers.jsonl` (at most once per `report.reading_interval` per provider). A provider's latest line younger
than `report.reading_reuse` seconds (shipped 300) is used for a model choice, and for the provider rows of the Settings screen,
instead of running its reader; a line older, absent or unparsable runs the reader as before and records its reading. A line
whose `five_hour_resets` or `week_resets` has passed is not used. A failed read is not recorded, so the next choice reads again.
`0` reads at every choice. Callers without a state (`engine providers` on the command line) always read.

## Hand edits and `409`

`version` is the sha256 of `engine.toml` as the page read it. The file is still the owner's: editing it by hand is
allowed at any time. If the file changed after the page read it, the next `PUT` answers `409 {"error": "settings
changed", "version": <current>}`, writes nothing, and the page reloads ("changed elsewhere, reloaded"); the hand edit is
kept. Keys the file defines as a dotted key or inside an inline table are rewritten where they are, every other byte of
the file stays. When an edit cannot be proven to change only what was asked (for example inside an array of tables), the
answer is `409 {"error": "edit <key> in engine.toml by hand"}`.

Instructions of a role have their own routes, `GET|PUT|DELETE /api/roles/<name>/instruction`; their `version` is
`<sha256 of engine.toml>.<sha256 of the instruction file>`, so a hand edit of either makes the next write `409`.

## Reading by section

`GET /api/settings` answers the version and the list of sections (`path`, `title`) and nothing else.
`GET /api/settings?section=<path>` answers that section's keys and tables; `providers` and `roles` also carry the state
of the providers (and, for `roles`, the pick of each role). With `repository=<name>` and no `section` the answer is the
whole merge of that repository, as a `PUT` answers for every section. Add `repository=` to a section read for that
repository's values.

The provider and role state of every answer comes from the readings the engine stored (`providers.jsonl`); reading the
settings runs no probe. A `local` provider is shown by the engine's latest check of its current `url`
(`<state>/local_checks.json`, written each time the engine chooses a model of a role that names it). A provider with
nothing stored is closed as `not read yet`.

## `web.first_screen_ms`

The time budget in milliseconds of the reads the first screen of the Settings tab makes (`?section=look` and
`GET /api/look`). Shipped `500`; a test holds the engine to it.

## `web.budget_kb.<page>`

What a page of the owner interface may take: the KB (1024 bytes) of the answers of its reads, the inbox count
included. The pages are `inbox`, `tasks`, `queue`, `report`, `settings` and `providers`. Shipped `100`;
`tests/test_page_budget.py` holds the engine to them on a state with hundreds of tasks and journals.

## `web.row_output_chars`

The most characters of a task's last output a row of the page's lists carries (`GET /api/tasks?view=page`). Shipped
`200`; the task's own page and `GET /api/tasks` have the whole output.

## `web.settings_edit`

Machine layer only; a list of the listeners that accept settings writes: `local`, `public`. Default
`["local", "public"]`. A listener not in the list shows every field read-only and answers `403` to a write. `[]`
turns the screen into a viewer.

## `web.public_readonly`

Machine layer only; a list of patterns of keys that are shown but not written from the **public** listener (the Mini
App behind the tunnel; the local listener is not affected). A pattern is dot-separated segments, `*` matching one
whole segment; it matches a key when it matches the key's first segments, so `api` covers every `api.*`. Shipped:
the listeners and credentials (`api`, `telegram`, `web`, `funnel`, `daemon`, `agents`, `skills`), what runs a
repository (`repositories.*.check`, `repositories.*.setup`, `repositories.*.live_check`, the same two of `repository_defaults`, `repositories.*.merge_without_owner`), `providers.*.credits|url|config_dir` and `roles.*.instruction`.

The workflow schemes (`workflows.*` and `repositories.*.workflows.*`: nodes, edges, interrupts) are not in the list: the
phone edits them, and every write is validated per repository before the file is written.

From the public listener a `set` of a matching key answers `403`; so does a `reset` of it, a `reset` of a table that
holds one on this machine, and an edit of a role instruction. Nothing is written in those cases. Edit the list in
`engine.toml` from the local listener or by hand.

## `setup`: a command run in the new worktree

`repositories.<r>.setup` (machine layer; shipped `""`, also a key of `repository_defaults`) is a shell command the step
`setup` runs in the task's worktree (an epic's: its epic worktree) before any role starts, e.g.
`ln -s ../../.venv .venv`. The step stands after `branch` in `task` and `task local`, after `epic branch` in `epic` and
`epic local`; with no command it is skipped. It runs like the `check` command: a process of its own whose handle is
journalled before it starts, found again after a daemon restart and never started twice. On exit 0 the engine writes
`<worktree>/.vataga/setup` with the sha256 of the command and records `setup: ok`; a recreated worktree or a changed
command makes that entry stale, and `setup` runs again before the next role (also before the worker a base conflict
routes to; an open question is not taken back, and its answer is not refused for `setup` alone). Exit ≠ 0, a lost process
or `daemon.setup_timeout` seconds (shipped 600; the process group is killed) record `failed` with the last
`daemon.output_tail_lines` lines (shipped 20); the daemon tries it again until it has failed `daemon.failures` times,
then the inbox says `setup: gave up`. A Stop during `setup` stops its process group before anything is cleaned up. The
public listener shows `setup` and does not write it.

## Result checks and `walk`: what the QA role walks

`roles.<r>.check` names the result check of a role: a key of the registry `CHECKS` (`vataga/engine/checks.py`; shipped: `walk`, set on `qa`; the
other roles have none). The check gives the `{qa}` part of the prompt, reads the report and owns the words `no scenario` (the role is not started)
and `invalid verdict` (the report fails the check); the role's `verdicts` list them. `roles.<r>.tail_lines` (`qa`: 40) is how many last lines of a
check command's output the prompt shows. A name that is no key of `CHECKS` is refused.

`roles.<r>.inputs` lists the input blocks the role is told at its start, after the description of the work, each as `## <name>` and its text: keys of the registry `INPUTS` (`vataga/engine/inputs.py`), in list order; an unknown name stops loading with the key path. Shipped: `[]`, except the `orchestrator` with `["open_cards", "finding_overlap", "similar_tasks", "epic_labels"]`: `open_cards` is the open cards of the epic of the task it is about, `#<number> <title> (<status>)`, or `(the task is in no epic)`; the other three are about a finding and add nothing to the prompt of a task: `finding_overlap` says whether the finding's lines are among the lines the origin task's epic branch changes (`git diff -U0`, both numberings), `similar_tasks` lists up to five open tasks of the queue that name the finding's file or share three of its longer words, `epic_labels` names the labels of the origin task's epic. They are facts for the role, no condition reads them. The blocks are read once per role start; when a read fails the role is not started and the step is tried again.

`[walk]` is the table of the check `walk` (shipped values below; every layer may set any key, and `repositories.<r>.walk.<key>` wins for one repository):

- `subject_tags.task` (`"@task-{number}"`), `subject_tags.epic` (`"@epic-{number}"`): the tag of the subject's scenarios; the
  key is the workflow's `works_on`. A workflow that works on neither reads no feature file.
- `live_tag` (`"@live"`): a scenario of a feature file is walked when its tags hold both this and the subject's tag.
- `feature_paths` (`["product/**/*.feature"]`): globs relative to the role's worktree; a path that leaves it is an error.
- `preview_url` (`""`): a template with `{pr}`, `{branch}`, `{head}`. Empty, or a field with no value yet: "no preview".

The `{qa}` part holds the scenarios (every one under `## QA` in the task's or epic's text, and the tagged ones of the
feature files) as Gherkin, the last checks result of the head (for a command check also its command and the last `tail_lines` lines
of its output), the preview address and the shape of the verdict's `data`: the result of every `Then` step with its
evidence, and a finding for each one that is `fail` or `not run`. When there is no scenario, or any source cannot be read or parsed, the role is not
started and its step ends `no scenario`, with the reasons in `data.errors`.

The answer of a listed role is checked against the scenarios it was started with, whatever its verdict but `failed`: a run
that failed keeps that result and its reason. Its step ends
`invalid verdict`, with the reasons in `data.problems`, unless every scenario name appears once, every `Then` step has a
result and non-empty evidence, each `fail` or `not run` one has a finding, and a `pass` has no `fail` or `not run` step.

## `cards`: how the cards a role proposes are filed

`repositories.<r>.cards` (also a table of `repository_defaults`):

- `confirm` (shipped `owner`): `owner` means the owner confirms the cards a role proposes before they are filed; `none` means they are filed
  without asking. Any other value stops the load, naming the key. A scheme reads it as `setting('cards.confirm')`.

### The role `architect` in the scheme `task`

A worker's `split` is a proposal. The node `architect` (role `architect`, shipped `roles.architect`: instruction `roles/architect.md`, verdicts
`split`, `refuse` and the check's `invalid result`, `rounds = 3`, `inputs = ["open_cards"]`, `check = "cards"`) decides it:

- `split` carries `data.tasks`, at least two parts `{title, body, result, needs}` (`needs`: 0-based indices of the parts it waits for, no self, no cycle).
  With `cards.confirm = "owner"` the owner is asked at `worker: split` and sees one line `- <title> — <result>` per part; with `none` the step `split task` runs
  at once. Each part's body starts with the line `Result: <result>`. While the split is pending (and until the owner says `no`) the interrupts `setup`,
  `retarget`, `redo` and the conflict ones start nothing on the task.
- `refuse` carries `data.reason` and returns to the worker, which names the reason in the PR `summary`.
- An answer that does not keep to the shape (the check `cards`, `vataga/engine/cards_check`) is `invalid result`: the architect runs again; over
  `roles.architect.rounds` the owner is asked (`architect: round limit`).

## The workflow `remainder`: leftover work becomes a card

A role's answer may carry `remainder` in its `data`: a text for work left over outside the task (the orchestrator's rule: "that is a different piece of
work"). The answer reaches the asker at once whatever happens to the remainder; the engine enters the text once (`vataga/engine/remainders.py`), as the
journal `remainder-<marker>` (the marker is the sha256 of the task and the text, spacing ignored: a retry enters none), with the epic of the task read when
it is entered. With no enabled workflow that `works_on = "remainder"` the task's journal holds one note, `a remainder of <role> was not entered: <reason>`,
and nothing else changes. `[workflows.remainder]` is shipped but not in `repository_defaults.workflows`: list `remainder` to enable it.

- `architect` reads the remainder (and `open_cards`, which also lists the remainders still waiting in the same epic) and answers `remainder` with the cards in
  `data.tasks` (no `needs`), or `refuse` with a `reason`.
- With `cards.confirm = "owner"` the owner sees the cards (`owner yes on cards`; `no` ends the remainder `refused`); with `none` they are made at once.
- `add tasks` (`parent = "epic"`, `blocked_by = "source"`) makes each card in the epic of the source task, blocked by it; a source with no epic, or a closed one,
  gives a standalone card. `roles.architect.verdicts` and `passes` hold `remainder`.

## `findings`: how the findings of a repository are found and decided

`repositories.<r>.findings` (also a table of `repository_defaults`):

- `sources` (shipped `["command"]`): where findings come from, keys of the registry `SOURCES` that yield `finding`. An unknown
  source, or one that yields something else (`mentions` yields `mention`), stops the load; the error names the path, the key and
  the repository.
- `label` (shipped `finding`): the source `tracker label` takes every open issue of the repository's tracker that carries this label and holds a
  finding: body lines `Location: file:line`, `Seen: ...`, `Why it looks wrong: ...` (the title stands for a missing `Location`). It is entered once, by the
  marker of its record, with the issue's number in its journal entry; an issue that holds no finding is passed over, a closed one is never listed. The workflow
  that takes them has `starts_from = "tracker label"`. The tracker needs `open_labelled(label)`, `comment(number, text)` and `close(number, reason)`
  (GitHub and Forgejo have them; a `process:<name>` adapter or a tracker plugin without `open_labelled` makes the source an error).
- `file` (shipped empty): the Markdown list the source `file` reads, relative to the repository's `path` when not absolute. Each
  item (`- file:line | what was seen | why it looks wrong`) is entered once, by the marker of its record; a re-read enters nothing
  again. Text that is no item, and items that are no finding, are passed over. The workflow that takes them has `starts_from = "file"`.
- `role` (shipped `orchestrator`): informational: the role the first node of `[workflows.finding]` names.
- `outcomes.allowed` (shipped `["standalone", "standalone after epic", "attach to epic", "comment on task", "ask owner"]`): the outcomes a confirmed
  finding may end in. The orchestrator names one; `[workflows.finding]` refuses any other (`outcome refused`: nothing is made, the owner is asked).
- `outcomes.needs_owner` (shipped `["attach to epic"]`): the allowed outcomes that wait for the owner's yes (`owner yes on outcome`; `no` ends the
  finding). One that is not in `allowed` stops the load.
- `queue_at_once` is gone: a repository that sets it is refused at load, naming `cards.confirm` (the one setting for every "ask before filing cards" case).

The shipped workflow `finding` (not enabled: list it in `workflows`; one workflow takes the findings of one source, so a copy with
`starts_from = "file"` or `"tracker label"` takes those) runs a finding through the role `orchestrator`, which answers `investigate` (with `outcome`
and `reason`), `drop` (with `reason`: a duplicate of an open task or a known limit, or no defect) or `escalate`. `investigate` runs the role `triage`:
`confirmed` files the tasks of its `tasks` by `add tasks` as the outcome says and closes the finding with a link, `disproved` closes it with its reason,
`escalate` asks the owner. With `cards.confirm = "owner"` the tasks to be filed wait for the owner's yes first (`owner yes on tasks`: one line `- <title>` per task; `no` ends the finding); with `none` they are filed at once and the owner gets a notice (`owner notice: filed`, answered `noted`; its words are `option.noted` in the strings of the web page, `en` and `ru`). A place the owner chose (`owner decides place`) is not asked twice and gets no notice. The outcomes are carried out as data, by the args of `add tasks` (`field = "tasks"`, `placed_by` = the orchestrator, whose
`outcome` and `reason` end the text of each new task):

| outcome | made by |
| --- | --- |
| `standalone` | `parent = "none"` |
| `standalone after epic` | `parent = "none"`, `blocked_by = "epic"` |
| `attach to epic` | `parent = "epic"` |
| `comment on task` | the action `comment on task`: the open task `data.task` of the orchestrator gets the finding and triage's cause, reproduction and test; no task is made |
| `ask owner` | an owner item (`owner decides place`: `file standalone` or `stop`) |

The epic of a finding is the epic of the task it was seen in (`origin`); a finding entered by the command, the file or a label has no origin, and `attach to
epic` or `standalone after epic` for it is an owner item. A closed finding that came as a tracker issue gets a comment with the reason and the tasks and is closed
(`close finding`); for any other source the journal holds them. A refactoring epic (by its labels) takes no behaviour fix: the instruction of the orchestrator says so.

## `questions`: who answers the questions of a task

`repositories.<r>.questions` (also a table of `repository_defaults`) says who answers a question raised inside the work of a
`task`: a role's `ask_owner` or `escalate`, or a round limit.

- `answered_by` (shipped `owner`): `owner` keeps every question the owner's (the inbox and the notifications show it).
  The name of a role of `roles.*` (say `orchestrator`; any other name stops the load) sends the question of the worker, the question of the reviewer and the reviewer's round limit to the
  role first (shipped `roles.orchestrator`, instruction `roles/orchestrator.md`; the node `orchestrator` runs the role the setting names, which needs the verdicts `answer` and `escalate`). Nothing changes until it is switched.
- `always_owner` (shipped `["money", "keys", "infrastructure", "product"]`): the kinds a role marks on its question (`data.kind`)
  that go to the owner whatever `answered_by` says.

The routes are edges of `[workflows.task]` that read the setting through the facts `role_answers(node)`, `limit_reached(node)` and
`came_from(node, previous)`; the node `orchestrator` is a role node. Its `answer` goes back to the step that asked, which reads the
answer's `data` ("Recorded since you last ran"): at the reviewer's round limit `data.option` is `one more round` (the default),
`accept` or `stop`. Its `escalate` asks the owner with its analysis as the question; the owner's answer reaches the orchestrator,
which passes it on. After `roles.orchestrator.rounds` answers the owner is asked. Its results are journalled with
`source` set to the role's name; the report counts its `answer`s as `orchestrator_answers`. The worker's round limit and the base
conflict's limit stay the owner's, as the workflow `task local`.

### The role `qa` in the schemes `task` and `task local`

`[roles.qa]` is shipped (`writes_code = false`, verdicts `pass` and `fail`, `passes = ["pass"]`, `rounds = 3`; its prompt is
`roles/qa.md`). A task labelled `qa` is walked once the review and the checks passed: in `task` after `open PR` (also
when the pull request exists already), in `task local` after `checks`; the node `qa gate` sends any other task straight to
`owner yes on merge`. `qa` and `qa again` count for the head (`per = ["head"]`): a new head is walked again.

- `fail` goes back to the `worker` (the findings are in the journal's entry of the step).
- `no scenario` asks (`qa: no scenario`): one more round, accept (the owner's yes follows) or stop.
- `invalid verdict` runs the node `qa again` once; a second one asks (`qa: invalid verdict`).
- The third visit of `qa` asks (`qa: round limit`): one more round, accept or stop. Accepting goes to `owner yes on merge` with the
  failures kept in the journal.

### The workflow `epic close`

For an epic whose tasks merge one by one into the target (no epic branch). It is not enabled: list `epic close` in the repository's
`workflows` (instead of `epic` / `epic local`; one epic workflow per repository). It waits at `members gate` until the epic has a task and
none is open (`members_open == 0 && members != ''`). `qa gate` then sends an epic whose text has a `## QA` section (condition
`'QA' in sections`, an edge setting) to `checkout target`, then `qa`; any other epic goes straight to `epic status: done` and `close task`.

- `checkout target` makes a detached worktree at the head of the target and journals it; `qa` walks that head. There is no epic branch,
  so `{branch}` has no value here and a `walk.preview_url` naming it gives `no preview`; `{head}` is the target head. The worktree is removed at the end by `cleanup`.
- `checks` (the repository's `check` command on that checkout) is off. Set `disabled = false` on the node `checks` and the edges
  `checkout target: checks` and `checks: not passed` to turn it on; a check that did not pass is what `qa` is told, not a stop.
- `checkout target`, `checks`, `qa`, `qa again`, `epic status: done` and every ask count for the member set (`per = ["members"]`: each
  member's number and state, read when the node starts). A task added, removed or reopened since sends the run back to `members gate`
  while a task is open, then to `checkout target`, so `qa` walks the new head. A target that moved by other work alone does not.
  An answer is refused when the set changed since the question.
- `fail` asks (`qa: fail`): `create tasks` (node `add tasks`: one queued sub-task per finding; the epic stays open, waits until they are
  closed and is walked again), `close anyway` (closes the epic; the failure stays in the journal for that member set) or `stop` (the
  epic stays open). To skip the question set the edge: `[workflows."epic close".edges."qa: fail"]` `to = "add tasks"`.
- The args of `add tasks`: `from` (the role), `status` (the event, default `queue`), `body_fields` (the fields of a finding that make the body, default
  `["body"]`; the shipped nodes list `scenario` and `step` too), `field` (the key of the verdict's data that holds the list, default `findings`), `parent` (`subject`, default: the task is a sub-task of the epic and holds its gate;
  `none`: it stands alone; `epic`: the epic of the origin task, standalone when it has none or it is closed; a reference with no task needs `epic` or `none`), `blocked_by` (`none`, default; `source`: the origin task blocks each new card; `epic`: the origin task's epic does; no origin aborts), `placed_by` (a role whose `outcome` and `reason` end the text of each new task, default none) and `labels` (names put on each new task, default none; Forgejo takes only labels that exist among the repository's labels, not the organisation's).
- `add tasks` with no finding asks (`add tasks: none`: `retry qa`, `close anyway`, `stop`); a write that failed for some findings
  (`partial`) is a question for the owner, whose retry writes the rest.
- The third failed visit of `qa` asks (`qa: round limit`: one more round, close anyway, stop), as do `no scenario` (`qa: no scenario`)
  and a second `invalid verdict` (`qa: invalid verdict`, after `qa again` ran once).
- Known limit: the tracker has no conditional write, so a task added between the last read and the close is not covered by the walk.

## `repository_defaults.languages`: the language each kind of writing is in

`repository_defaults.languages` (also a table of `repositories.<r>`) says the language each kind of writing the engine does
is in. Each key is `""` or a tag of the shipped list `vataga/shipped/language_names.toml` (`en`, `ru`, `de`, `fr`, `es`,
`it`, `pt`, `uk`, `pl`, `nl`, `tr`, `zh`, `ja`, `ko`); any other value stops the load, naming the key. Read it with
`loaded.repository_value(repository, "languages.<key>")`.

- `code`: the language the code the worker writes is in — its comments and docstrings.
- `commits`: the language of the commit messages.
- `tracker`: the language of the text the engine writes on the tracker — task and issue bodies and comments.
- `pull_requests`: the language of the pull requests the engine writes — title and body.
- `owner`: the language of the messages the engine sends the owner.

`""` drops the clause: a role is told nothing about that kind of writing, and every key `""` gives no line at all. The
shipped value of each key is `en`; a repository overrides one or more keys under `[repositories.<r>.languages]`, and the
others keep the default.

## `live_check`: instructions and environment for the roles that make the live check

`repositories.<r>.live_check` (machine layer; also a table of `repository_defaults`) says what the roles get for the project's
live check:

- `instructions` (shipped `""`): a file, absolute or relative to the settings repository, else to the machine folder. A path
  that resolves outside both is refused. Its text is the `{live_check}` of the prompt of each role in `roles`.
- `env.<NAME>`: only `{file:PATH}`. A literal or `{env:X}` is refused: `400` from `PUT /api/settings` naming the key, a
  settings error naming the key in `engine.toml`. The settings view shows the reference, never the file's text.
- `roles` (shipped `[]`): the roles that get the instructions and the variables. A role not listed (the reviewer
  unless named), the steps `setup` and `checks`, chat and process adapters get neither.

The files named by `env` are read when the role starts: one trailing newline is stripped; a value that still holds a newline,
or a file that cannot be read, fails the step with a reason naming the key, and the role is not started. The values go into the
environment of the agent process only (`Agent.start(..., env)`); the prompt, the journal and `agent.json` never hold them. An
adapter that cannot add variables raises `AgentError("env not supported")` and the step fails. The public listener shows these
keys and does not write them.

A process adapter starts a run that has such values under the output capture (`python -m vataga.engine.capture`, vataga/engine/capture.py):
the values reach it over an inherited pipe, never the environment or a file, and the agent gets them in its environment. The
capture writes `out.jsonl` and `err.txt` line by line, each complete line with the values (raw and JSON-escaped) replaced by
`[redacted]` before it is written and flushed (a partial line waits in memory), and writes `exit`; it is the leader of the run,
under its token, so launch, ownership, Stop and recovery are those of any run. Such a run is finished when its leader is gone and
`exit` exists, or no process of its token is left. A capture gone without `exit` while processes of the run remain: they get
SIGTERM, SIGKILL after `daemon.stop_grace`; nothing is recorded and nothing is retried or cleaned up until none is left (the
daemon's start does the same on its first look), then the step fails with "the output capture ended before the agent".

## `stands` and `live_check.surfaces`: what the live check runs against

All keys here are machine-layer keys and the machine's own: a settings-repository file that holds one is refused.

- `stands.<s>`: `up` and `down` (commands, may be empty), `outputs.<name>` (fixed outputs; `<name>` matches `[a-z][a-z0-9_]*`),
  `slots` (shipped `[stand_defaults] slots = 1`) and `timeout` (seconds one `up` or `down` may take, shipped
  `[stand_defaults] timeout = 900`). No stand is shipped.
- `repositories.<r>.live_check.surfaces.<f>` (also of `repository_defaults`): `stand` (empty or a key of `stands`; checked on the
  merge, the error names `surfaces.<f>.stand` and `stands`), `when` (a condition over live facts only, single quotes, e.g.
  `touched('web/**') || 'web' in scenario_tags`; an unknown name, a wrong number of arguments or a journal fact is refused, naming
  the key and the name; unset: always), `tools` (keys of `tools.TOOLS`, shipped `[]`), `instructions` (`worktree:<relative path>`
  without `..`, or a path in the settings repository or the machine folder, as `live_check.instructions`) and `env.<NAME>` (only
  `{file:PATH}`, as `live_check.env`).
- `roles.<r>.tools` (shipped `[]`): keys of `tools.TOOLS`. `agents.<a>.tools.<t>` (`args`, `check`, `install`) says how an adapter
  starts and checks a tool; `tools.check_ttl` (shipped `600`) and `tools.check_timeout` (shipped `60`) bound the readiness check.

## Stopping a task: what the engine can see

A Stop finds the processes of a run by a token, `VATAGA_RUN=<run_token>`, that every launch puts in its environment and
every descendant inherits (also one that called `setsid`); a process is the run's when its `/proc/<pid>/environ` holds the
token, and is signalled through a pidfd, never by number or group. Limits: a descendant that replaces its whole
environment drops the token, which the engine cannot see without OS isolation; a process of the user whose environment
cannot be read leaves the ownership `unknown` (nothing is signalled, the task shows «can't confirm the process stopped»).

A run started before this version has no token. It is not signalled: the Stop waits for its leader to end, then keeps it
`unknown` until the service cgroup (`/sys/fs/cgroup/<ControlGroup>/cgroup.procs`, the daemon runs as a systemd user service
with `KillMode=process`) holds only the daemon, the orphan watcher (marked `VATAGA_WATCHER`) and processes carrying a token. Without a readable service cgroup (not under
systemd) such a run stays `unknown` until the owner restarts the machine or stops its processes by hand.

## A daemon stopped for good leaves nothing running

`daemon.orphan_grace` (seconds, shipped 600): the unit runs with `KillMode=process`, so a restart finds its agents and checks and
recovers them. When no daemon is back after the grace, the runs (found by their run token) get SIGTERM, SIGKILL after
`daemon.stop_grace`, and each journal gets the entry a Stop writes with `source = "engine"` and the reason `daemon gone`. Two things
do it: a small watcher process (`vataga/engine/orphans.py`) the daemon starts in a session of its own, so that stopping the unit
leaves it running; it reads the daemon's heartbeat (`daemon/alive` in the state folder, written every tick and at the end) while no
daemon holds the lock, and only signals; and the next daemon start, which finds the heartbeat older than the grace and writes the
`stopping` and stop entries of every unfinished run. A restart within the grace changes nothing. With `0` the runs are stopped as
soon as the daemon is gone, so a restart (`Restart=on-failure`, an update) stops them too.

## `provider_groups` and `model_rules`: edit a role's models by a condition

Shipped: no groups, no rules, so every choice is as without them. Both are refused at load, naming the path and the key.

- `provider_groups.<name>`: a list of providers; every member is a key of `providers`.
- `model_rules.<name>`: `when` (a condition, default `"true"`), `roles` (role names or `["*"]`, default every role), `action` (required: `replace`, `prepend`, `append` or `remove`), `models` (required: `provider:model` entries) and `order` (default `0`; rules apply in `order`, ties by name).

`when` is the engine's CEL (single-quoted strings) over the `choice` scope and must be bool; a workflow fact such as `checks` is refused. The facts read only recorded readings, never a reader: `role`, `hour`, `weekday` (UTC), `has_reading(p)`, `used(p, w)`, `used_min(g, w)`, `used_avg(g, w)`, `used_max(g, w)`, `open(p)`, `on_credits(p)`, `credits_allowed(p)`; `p` is a provider, `g` a group, `w` is `'five_hour'` or `'week'`. `used*` is null when no member has a reading: `<`, `>`, `<=`, `>=` and `== n` are then false, so guard with `has_reading('p') && ...` when that matters.

```toml
[provider_groups]
team = ["claude-personal", "codex"]

[model_rules.spare-codex]
when = "used_max('team', 'week') > 80"
action = "remove"
models = ["codex:terra"]
```

## Check by hand

A second daemon on a temporary machine folder, free ports and `telegram.via = "none"` (no repositories) answers the
whole screen: `GET /api/settings` and its `?section=` reads, a `PUT` of `queue.parallel`, a new provider of kind `local` whose `url` answers
`GET <url>/models`, `models.banned` and `roles.worker.models`; `vataga --config <folder>/machine.toml engine
providers --role worker` probes that provider and prints its pick without storing the check, while `?section=roles`
runs no probe and shows the `local` one as `not read yet`. On the public listener a session from
`initData` signed with the test bot token in that folder writes `roles.worker.rounds` (200) and is refused
`api.port` (403).

## Fleet

A machine joins a hub by setting `hub.url` in its own `engine.toml`. The URL is HTTPS, or HTTP on `localhost` or `127.0.0.1` with a port. An empty URL keeps the standalone settings layers. `machine.name` is a lowercase name of at most 32 letters, digits or hyphens, starting with a letter or digit; empty uses the local host name. `hub.port = 0` disables the hub listener. `hub.token_file` is relative to the machine folder unless absolute; `~` is expanded.

The runner loads shipped defaults, then the hub's `fleet/<repository>.toml`, then the hub's `fleet.toml`, then its own `engine.toml`. Missing hub files are empty until received. Its own settings repository is ignored. Machine-specific keys belong in its own file; fleet keys belong in the hub files. The loader rejects a misplaced key and identifies its file and key. A standalone machine keeps the existing settings repository layers.

`hub.poll_wait` and `hub.retry_wait` set runner polling and retry delays in seconds; `hub.request_timeout` limits a runner’s network wait and must exceed the hub’s `hub.poll_wait` plus network latency; `hub.lease_ttl` sets the lease lifetime. `hub.on_lost` is `ask` or `wait`; `hub.fallback` is `own`, `none` or `all`; `hub.follow` controls following a hub. `hub.join_code_ttl` sets the join-code lifetime, `hub.update_requires_checks` requires checks for updates, and `hub.result_keep` sets retained results. `hub.replica_batch` limits journal bytes per poll (minimum 4096); one longer line is sent alone. Their shipped values are in `defaults.toml`.

A repository can set `machines`, `prefer`, and `on`; a repository workflow or role can set `machines`. These are lists of machine names, including names that have yet to join. When repository `machines` or `on` is unset, the hub machine is the default. `providers.<name>.account` identifies an account; when unset it is the provider name.

### Joining and revoking

`hub.port` is not 0: the daemon also listens on `127.0.0.1:<hub.port>` for runners (put a tunnel or proxy in front of it). That listener serves only `/api/hub/*`; the owner's local and public listeners answer 404 to `/api/hub/*` (except `POST /api/hub/promote` on the local one). At start the hub creates its own row, with a token in `hub.token_file` (mode 0600) when the file is missing; only the token's sha256 is stored. A runner's requests carry `Authorization: Machine <token>`.

The owner makes a code with `POST /api/machines/join-code` (local listener only; the answer holds the command to run). It is valid `hub.join_code_ttl` seconds and works once. On the machine that joins, `vataga machine join <hub_url> <code> [--name N]` asks the hub for a token, writes it (mode 0600) to `hub.token_file`, and sets `hub.url` and `machine.name` in `engine.toml`, leaving the rest of the file as it is. It refuses before asking when `hub.token_file` already holds a token, or when `hub.url` is already set. A name that is taken is refused with 409 (the code is spent).

`GET /api/machines` (or `vataga machine list` on the hub) lists the hub's own row and every joined machine. `DELETE /api/machines/{name}` revokes a machine: its token stops working at once; the hub's own row cannot be deleted (409).
