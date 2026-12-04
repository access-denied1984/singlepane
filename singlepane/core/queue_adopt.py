"""`queue adopt colleague-reviews`: the one-time move of a machine from the cron job `pr-review-colleagues` to the queue.

While the cron job and the `colleague_review` entries both run, a PR is reviewed twice. The order that keeps one of them
off at every moment:

    0. every project's review role text is read (a file that cannot be read, or an empty `role` with no job prompt to
       fall back on, stops the command before anything is changed);
    1. the job is paused and read back as `paused` (a pause that did not take stops the command, nothing is changed);
    2. the machine file is written and read back through a fresh load: `colleague_review` in every `[queue] sources`
       (a project that sets its own sources in the config repository gets a machine override with its own sources plus
       the kind) and, where the role is empty, the job's prompt saved as a role file beside the machine file and named
       as `role` (the prompt is the role text only while `role` is empty, and the removal takes it away);
    3. the job is removed and read back as gone.

A crash before step 1's read-back leaves the source off; a crash after step 2 leaves the job paused and the source on,
and the next run finishes it. A machine whose job is gone and whose projects all name the kind is adopted: the run says
so and changes nothing. The pending drafts (`colleague_reviews.DRAFTS`) are never read or written here.
"""
import re
import tomllib
from pathlib import Path

from . import controls_migration, owner_stop, queue_rule

KIND = "colleague_review"
ROLE_FILE = "colleague-review-role.md"     # beside the machine file: the job's prompt, kept as the role text
DEFAULTS_ROLE = "defaults.workflow.colleague_review"


class AdoptError(Exception):
    pass


def lacking_source(machine):
    """The projects of `machine` whose effective `[queue] sources` do not name the kind."""
    return [name for name, project in machine.projects.items() if KIND not in project.workflow.queue.sources]


def bare_role(machine):
    """The projects whose effective `[colleague_review] role` is empty (their role text is the job's prompt)."""
    return [name for name, project in machine.projects.items() if not project.workflow.colleague_review.role]


def with_kind(sources):
    return [kind for kind in queue_rule.KIND_NAMES if kind in set(sources) | {KIND}]


def value_end(lines, at):
    """The index after the TOML value that starts on `lines[at]` (after its `=`): a multi-line array or string goes on
    until the text parses."""
    value = lines[at].split("=", 1)[1]
    for end in range(at + 1, len(lines) + 1):
        try:
            tomllib.loads("v = " + value)
            return end
        except tomllib.TOMLDecodeError:
            value += lines[end] if end < len(lines) else ""
    return at + 1


def put(text, table, key, value):
    """`text` with `key = value` in `[table]`: the key's whole value replaced where the table already sets it (a
    multi-line array included), else added below the header (the table made when missing). Other lines stay."""
    lines, here = text.splitlines(keepends=True), None
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for at, line in enumerate(lines):
        header = owner_stop.HEADER.match(line.rstrip("\n"))
        if header:
            here = re.sub(r"\s+", "", header.group(1))
        elif here == table and pattern.match(line):
            lines[at:value_end(lines, at)] = [f"{key} = {controls_migration.toml_value(value)}\n"]
            return "".join(lines)
    return controls_migration.set_key(text, table, key, value)


def project_table(name, *path):
    return ".".join(["projects", controls_migration.key_of(name), "workflow", *path])


def machine_sources_text(text, machine):
    """Pass 1: the kind in the machine's defaults and in every machine override of `sources`; the role file in the
    defaults when some project's role is empty."""
    data = tomllib.loads(text)
    text = put(text, owner_stop.DEFAULTS_QUEUE, "sources", with_kind(machine.workflow.queue.sources))
    for name, spec in data.get("projects", {}).items():
        own = spec.get("workflow", {}).get("queue", {})
        if "sources" in own:
            text = put(text, project_table(name, "queue"), "sources", with_kind(own["sources"]))
    return text


def project_overrides_text(text, machine, role_path):
    """Pass 2: what the config repository's own project settings still win with, written as the machine's overrides of
    those projects (their other sources stay)."""
    for name, project in machine.projects.items():
        if KIND not in project.workflow.queue.sources:
            text = put(text, project_table(name, "queue"), "sources", with_kind(project.workflow.queue.sources))
        if role_path and not project.workflow.colleague_review.role:
            text = put(text, project_table(name, "colleague_review"), "role", role_path)
    return text


def enable_source(machine_path, *, role_of, role_file=None):
    """Names the kind in the sources of the machine file (and the role file in the empty roles) and reads it back
    through a fresh load; a read that differs puts the old text back and raises AdoptError. Returns the projects whose
    effective sources still lack the kind or whose role text cannot be read."""
    from ..settings import config
    path = Path(machine_path).expanduser()
    before = path.read_bytes()
    machine = config.load(path)
    role_path = None
    if bare_role(machine):
        role_path = str(path.with_name(ROLE_FILE))
        keep_role(path.with_name(ROLE_FILE), role_of(""))
    try:
        text = machine_sources_text(before.decode(), machine)
        if role_path:
            text = put(text, DEFAULTS_ROLE, "role", role_path)
        controls_migration.replace(path, text.encode())
        text = project_overrides_text(text, config.load(path), role_path)
        controls_migration.replace(path, text.encode())
        machine = config.load(path)
        if KIND not in machine.workflow.queue.sources:
            raise AdoptError(f"the machine's sources are {sorted(machine.workflow.queue.sources)} after the write")
        return lacking_source(machine) + [f"{name} (role)" for name in unreadable_roles(machine, role_of)]
    except Exception:
        controls_migration.replace(path, before)
        raise


def keep_role(path, prompt):
    """The job's prompt saved as the role file; a file already there with other text is not overwritten."""
    if path.exists():
        if path.read_text() != prompt:
            raise AdoptError(f"{path} exists with other text: move it away or name a role file in `[colleague_review] role`")
        return
    path.write_text(prompt)
    path.chmod(0o600)


def unreadable_roles(machine, role_of):
    out = []
    for name, project in machine.projects.items():
        try:
            role_of(project.workflow.colleague_review.role)
        except Exception:
            out.append(name)
    return out


def adopt(machine_path, *, job, cron_state, pause, remove, say, role_of):
    """Runs the cutover; the exit code. `cron_state()` is `absent`, `paused`, `scheduled` or `unreadable`, `pause()` and
    `remove()` switch the job and return whether the command took (the state is read again either way); `role_of(setting)`
    is the review role text of a `role` setting (the file it names, else the job's prompt) or raises."""
    from ..settings import config
    machine = config.load(Path(machine_path).expanduser())
    state = cron_state()
    if state == "unreadable":
        say(f"the cron job {job} cannot be read: nothing is changed")
        return 1
    if state == "absent" and not lacking_source(machine):
        say(f"already adopted: the cron job {job} is gone and every project's sources name {KIND}; nothing is changed")
        return 0
    for name, project in machine.projects.items():
        try:
            role_of(project.workflow.colleague_review.role)
        except Exception as error:
            say(f"{name}: the review role text cannot be read ({type(error).__name__}: {error}); nothing is changed")
            return 1
    if state == "scheduled":
        pause()
        state = cron_state()
    if state not in ("paused", "absent"):
        say(f"the cron job {job} is {state} after the pause, not paused: nothing is changed")
        return 1
    try:
        lacking = enable_source(machine_path, role_of=role_of)
    except Exception as error:
        say(f"{KIND} is not enabled ({type(error).__name__}: {error}); the cron job {job} stays {state}")
        return 1
    if lacking:
        say(f"{', '.join(lacking)}: not settled by the machine file; the cron job {job} stays {state}")
        return 1
    if state == "paused":
        remove()
        if cron_state() != "absent":
            say(f"the cron job {job} is not removed; {KIND} is enabled and the job is paused, run the command again")
            return 1
    say(f"adopted: {KIND} is in `[queue] sources`, the cron job {job} is removed; pending drafts are kept")
    return 0
