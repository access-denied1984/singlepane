# Tracker plugins for the engine

The engine reads and moves tasks through the `Tracker` port (`singlepane/engine/ports.py`). GitHub's adapter ships in the
core; any other tracker plugs in from its own package, without a change to the core.

## Register

The package declares an entry point in the group `singlepane.engine.trackers`:

    [project.entry-points."singlepane.engine.trackers"]
    mytracker = "my_package.engine:connect"

The entry-point name is the kind of tracker. A repository selects it by the `tracker` setting, the part before the colon:

    [repositories.myproject]
    tracker = "mytracker:anything-the-plugin-reads"

The core finds the plugin by that name (`singlepane/engine/trackers.py`). A name that is not registered, a plugin that
does not import, two plugins with one name, or an object without the port's methods stops the command with a message
naming the problem and the registered names. Without a colon-prefixed kind the tracker is GitHub's.

## The factory

`connect(settings, repository)` returns the tracker of one repository. `settings` is the engine's loaded settings
(`singlepane/engine/settings.py`): read the plugin's own keys through `settings.value("repositories.<name>.<key>")`
and the statuses through `repositories.<name>.statuses.<event>`. Every rule of how work flows stays in the settings; the
plugin holds none. The code host stays GitHub's, resolved from the repository's `path`.

## The port

The returned object has these methods (`ports.Task` is the value they exchange):

- `task(number) -> Task`: one task read now; `state` is `open` or `closed`, `status` the tracker status of an open task
  (None when it has none).
- `queue_candidates() -> list[Task]`: the open tasks in the status the settings map the event `queue` to.
- `blockers(number) -> list[int]`: the numbers of the tasks that still block this one; raise when the answer is
  incomplete rather than return a partial list.
- `set_status(number, event) -> bool`: set the status the settings map `event` to; False when it is already there.
  Look before writing.

- `close(number, reason) -> bool`: close the task, `reason` being the setting `close_reason` (shipped `completed`); False when
  it is already closed. Look before writing.
- `closing_reference(number) -> str`: the words the engine adds to a PR body so that the tracker itself closes the task when the
  PR merges (GitHub: `Closes #<number>`); `""` when the tracker has no such words.

- `epic_tasks(number) -> list[int]`: the numbers of the tasks an epic groups (GitHub: its sub-issues), open or closed; `[]` for a task
  that is not an epic. The engine queues an epic as its open tasks in the order `blockers` gives.
- `split(number, tasks) -> list[int]`: create `tasks` (`{title, body}`) as sub-tasks of `number` and return their numbers; a sub-task
  with the same title is not made again. Look before writing.

Checks need no plugin: step `checks` reads the code host's checks (`checks_from = "codehost"`, shipped), or runs the repository's
own command, `[repositories.<name>] check` (machine layer), in the task's worktree as a process of its own
(`checks_from = "command"`; `"both"`: the host first, then the command). The result, the head and the tail of the output are
journalled; `checks: failed` goes to the worker with that tail.

The PR body is the setting `pr_body` (`[repository_defaults]`, a repository may override) filled from the journal of the current
head: `{summary}` (the last worker's `data.summary`), `{checks}` (command, exit and the last `pr_body_check_lines` lines of the
tail), `{review}` (the reviewer's verdict and its findings that are not `must`), `{task_url}`, `{closing}`, `{title}`; a field
with nothing behind it reads `none`. The code host port's `edit_pr(pr, body)` writes it again when the text changed (a new head,
checks or review); the journal entry `{pr_body: <digest>}` remembers the last text written. The write passes the forbidden-words guard.

A task whose blocker has an open PR is stacked on it (setting `stack_on_blockers`, shipped true): the engine reads the blocker's
branch from the code host, so the plugin holds nothing for it. A task whose open blocker has no PR yet waits (`wait blocked by #N`; setting
`wait_for_blockers`, shipped true); `blockers` raises when a blocker is not readable or is in another repository, and the task then
waits with that reason.

A failure is raised as a subclass of `singlepane.ports.tracker.TrackerError`, so the commands report it instead of
failing with a traceback.

## Check a plugin without writing

    singlepane engine tracker <repository>#<task>

prints the task list, the task and its blockers. The probe wraps the tracker so that `set_status` is refused before it
reaches the plugin.
