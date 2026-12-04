"""`queue adopt colleague-reviews`: the one-time move of a machine from the cron job `pr-review-colleagues` to the queue.

While the cron job and the `colleague_review` entries both run, a PR is reviewed twice. The order that keeps one of them
off at every moment:

    1. the job is paused and read back as `paused` (a pause that did not take stops the command, nothing is changed);
    2. `colleague_review` is added to `[queue] sources` in the machine file and read back through a fresh load;
    3. the job is removed and read back as gone.

A crash before step 1's read-back leaves the source off; a crash after step 2 leaves the job paused and the source on,
and the next run finishes it. A machine whose job is gone and whose projects all name the kind is adopted: the run says
so and changes nothing. The pending drafts (`colleague_reviews.DRAFTS`) are never read or written here.

The review role text is the job's prompt while `[colleague_review] role` is empty; removing the job would take it away,
so a project with an empty `role` stops the command before anything is changed.
"""
import re
import tomllib
from pathlib import Path

from . import controls_migration, owner_stop, queue_rule

KIND = "colleague_review"
SOURCES = re.compile(r"^\s*sources\s*=")


class AdoptError(Exception):
    pass


def names_the_kind(machine):
    """The projects of `machine` whose `[queue] sources` do not name the kind, and whether the machine's defaults do."""
    return [name for name, project in machine.projects.items() if KIND not in project.workflow.queue.sources]


def with_kind(sources):
    return [kind for kind in queue_rule.KIND_NAMES if kind in set(sources) | {KIND}]


def sources_text(text, machine):
    """`text` with the kind in every `[queue]` table of the machine file that sets `sources` itself, and in the
    machine's defaults table (made when missing); every other line stays."""
    data = tomllib.loads(text)
    tables = {owner_stop.DEFAULTS_QUEUE: with_kind(machine.workflow.queue.sources)}
    for name in data.get("projects", {}):
        own = data["projects"][name].get("workflow", {}).get("queue", {})
        if "sources" in own:
            tables[f'projects.{controls_migration.key_of(name)}.workflow.queue'] = with_kind(own["sources"])
    lines, table, done = text.splitlines(keepends=True), None, set()
    for at, line in enumerate(lines):
        header = owner_stop.HEADER.match(line.rstrip("\n"))
        if header:
            table = re.sub(r"\s+", "", header.group(1))
        elif table in tables and SOURCES.match(line):
            lines[at] = f"sources = {controls_migration.toml_value(tables[table])}\n"
            done.add(table)
    text = "".join(lines)
    if owner_stop.DEFAULTS_QUEUE not in done:
        text = controls_migration.set_key(text, owner_stop.DEFAULTS_QUEUE, "sources", tables[owner_stop.DEFAULTS_QUEUE])
    return text


def enable_source(machine_path):
    """Names the kind in the sources of the machine file and reads it back through a fresh load; a read that differs
    puts the old text back and raises AdoptError. Returns the projects whose effective sources still lack the kind
    (their own settings in the config repository win over the machine file)."""
    from ..settings import config
    path = Path(machine_path).expanduser()
    before = path.read_bytes()
    controls_migration.replace(path, sources_text(before.decode(), config.load(path)).encode())
    try:
        machine = config.load(path)
        if KIND not in machine.workflow.queue.sources:
            raise AdoptError(f"the machine's sources are {sorted(machine.workflow.queue.sources)} after the write")
        return names_the_kind(machine)
    except Exception:
        controls_migration.replace(path, before)
        raise


def adopt(machine_path, *, job, cron_state, pause, remove, say):
    """Runs the cutover; the exit code. `cron_state()` is `absent`, `paused`, `scheduled` or `unreadable`, `pause()` and
    `remove()` switch the job and return whether the command took (the state is read again either way)."""
    from ..settings import config
    machine = config.load(Path(machine_path).expanduser())
    state = cron_state()
    if state == "unreadable":
        say(f"the cron job {job} cannot be read: nothing is changed")
        return 1
    if state == "absent" and not names_the_kind(machine):
        say(f"already adopted: the cron job {job} is gone and every project's sources name {KIND}; nothing is changed")
        return 0
    bare = [name for name, project in machine.projects.items() if not project.workflow.colleague_review.role]
    if state != "absent" and bare:
        say(f"{', '.join(bare)}: `[colleague_review] role` is empty, so the review role text is the prompt of the cron job "
            f"{job}, which this command removes; name a role file first. Nothing is changed")
        return 1
    if state == "scheduled":
        pause()
        state = cron_state()
    if state not in ("paused", "absent"):
        say(f"the cron job {job} is {state} after the pause, not paused: nothing is changed")
        return 1
    try:
        lacking = enable_source(machine_path)
    except Exception as error:
        say(f"{KIND} is not enabled ({type(error).__name__}: {error}); the cron job {job} stays {state}")
        return 1
    if lacking:
        say(f"{', '.join(lacking)}: its own settings do not name {KIND} in `[queue] sources`; the cron job {job} stays {state}")
        return 1
    if state == "paused":
        remove()
        if cron_state() != "absent":
            say(f"the cron job {job} is not removed; {KIND} is enabled and the job is paused, run the command again")
            return 1
    say(f"adopted: {KIND} is in `[queue] sources`, the cron job {job} is removed; pending drafts are kept")
    return 0
