"""The one-time move of the owner's controls into the work queue and the workflow settings (`controls migrate`).

What has a place today moves:

    `queue`               -> the queue store's intents (`queue.json`), in the owner's order
    `skip`                -> ignored entries of the store
    `policy.priority`     -> `[queue] kinds` (the machine's value in `[defaults.workflow.queue]`, a project's own in
                             `[projects.<name>.workflow.queue]` of the machine file)
    `approvals.merge`     -> `[merge] mode`, placed the same way

`controls.json` is never written: the jobs, the other approvals, `policy.on_comment`, `max_active` and the per-project
overrides of them have no key in the workflow document yet and are read from it as before (`report["left"]`). A setting
a layer already holds is kept, not overwritten (`report["kept"]`).

The run saves `controls.json`, `machine.toml` and `queue.json` into a folder beside them first, writes, reads the result
back (the settings through the loaded machine, the store entries, the unchanged controls file) and on any difference puts
the saved files back and reports it. A finished run leaves `MARKER`; a later run finds it and changes nothing.
"""
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from . import controls, queue_intents, queue_rule, queue_store

MARKER = "controls-migrated.json"
BACKUP = "controls-backup-"
LEFT = (("jobs", "jobs"), ("approvals", "post_review, publish_fixes, open_pr, tracker_move"), ("policy", "on_comment"),
        ("max_active", "max_active"))
BARE = re.compile(r"[A-Za-z0-9_-]+")


def key_of(name):
    return name if BARE.fullmatch(name) else json.dumps(name)


def toml_value(value):
    return json.dumps(list(value) if isinstance(value, (list, tuple)) else value)


def set_key(text, table, key, value):
    """The machine file's text with `key = value` in `[table]`: below its header when the table is there, else in a new
    table at the end. Comments and every other line stay."""
    line = f"{key} = {toml_value(value)}"
    lines = text.splitlines(keepends=True)
    header = re.compile(rf"^\s*\[{re.escape(table)}\]\s*(#.*)?$")
    for at, existing in enumerate(lines):
        if header.match(existing.rstrip("\n")):
            if not existing.endswith("\n"):
                lines[at] += "\n"
            lines.insert(at + 1, line + "\n")
            return "".join(lines)
    gap = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
    return f"{text}{gap}[{table}]\n{line}\n"


def write_settings(text, settings):
    """`settings`: `[(table, key, value)]`."""
    for table, key, value in settings:
        text = set_key(text, table, key, value)
    return text


def replace(path, data, like=None):
    """Writes `data` over `path` atomically, with the mode of `like` (or of the old file)."""
    path = Path(path)
    mode = (Path(like) if like else path).stat().st_mode & 0o777 if (like or path.exists()) else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read(path):
    try:
        return json.loads(Path(path).read_text())
    except ValueError as error:
        raise controls.ControlsError(f"{path} is not valid JSON: {error}") from None


def valid_priority(value):
    return isinstance(value, list) and sorted(value) == sorted(controls.WORKS)


def plan_settings(stored, machine):
    """`(settings, kept)`: the `(table, key, value)` to write and the settings a layer already holds."""
    settings, kept = [], []
    wishes = [(None, stored)] + [(name, own) for name, own in (stored.get("per_project") or {}).items()
                                 if isinstance(own, dict) and name in machine.projects]
    for name, source in wishes:
        document = machine.workflow if name is None else machine.projects[name].workflow
        base = "defaults.workflow" if name is None else f"projects.{key_of(name)}.workflow"
        policy, approvals = source.get("policy") or {}, source.get("approvals") or {}
        for path, value in (("queue.kinds", queue_rule.legacy_kinds(policy["priority"]) if valid_priority(policy.get("priority")) else None),
                            ("merge.mode", approvals.get("merge") if approvals.get("merge") in controls.CHOICES else None)):
            if value is None:
                continue
            layer = document.layer(path)
            if name is None and not layer.startswith("preset") or name is not None and layer == f"project {name}":
                kept.append(f"{path} ({layer})")
            else:
                settings.append((f"{base}.{path.split('.')[0]}", path.split(".")[1], value))
    return settings, kept


def checked(path, machine, settings):
    """What differs between `settings` and what the loaded `machine` holds."""
    problems = []
    for table, key, value in settings:
        parts = table.split(".")
        name = None if parts[0] == "defaults" else parts[1].strip('"')
        document = machine.workflow if name is None else machine.projects[name].workflow
        got = document.values[f"{parts[-1]}.{key}"]
        if list(got) != list(value) if isinstance(value, (list, tuple)) else got != value:
            problems.append(f"{parts[-1]}.{key} of {name or 'the machine'} is {got!r}, not {value!r}")
    return problems


def migrate(machine_path, *, now):
    """Runs the migration beside `machine_path`; the report: `status` (`migrated`, `already`, `nothing`, `failed`),
    and for a run `backup`, `queue`, `ignored`, `settings`, `kept`, `left`, `problems`."""
    from ..settings import config
    machine_path = Path(machine_path).expanduser()
    where = machine_path.parent
    controls_file, queue_file, marker = where / "controls.json", queue_store.path_of(machine_path), where / MARKER
    if marker.exists():
        return {"status": "already", "marker": str(marker)}
    if not controls_file.exists():
        return {"status": "nothing", "reason": f"no {controls_file}"}
    stored = read(controls_file)
    if not isinstance(stored, dict):
        raise controls.ControlsError("controls.json is not an object")
    entries = list(controls.check_queue(stored.get("queue") or []))
    skipped = controls.check_skip(stored.get("skip") or [])
    wanted = [(queue_intents.STORED[e["kind"]], e["project"], queue_intents.ref_of(e)) for e in entries]
    ignored = [("card", e["project"], e["number"]) for e in skipped]
    machine = config.load(machine_path)
    settings, kept = plan_settings(stored, machine)
    left = [f"{group} ({what})" if group != what else group for group, what in LEFT
            if (stored.get(group) or any(isinstance(own, dict) and own.get(group) for own in (stored.get("per_project") or {}).values()))]

    saved = {p.name: p for p in (controls_file, machine_path, queue_file) if p.exists()}
    backup = Path(tempfile.mkdtemp(dir=where, prefix=BACKUP))      # a failed run keeps its folder; a new run takes a new one
    for name, path in saved.items():
        shutil.copy2(path, backup / name)
    machine_before, controls_before = machine_path.read_bytes(), controls_file.read_bytes()
    store = queue_store.Store(queue_file)
    report = {"status": "migrated", "backup": str(backup), "queue": [f"{k}:{p}:{r}" for k, p, r in wanted],
              "ignored": [f"{k}:{p}:{r}" for k, p, r in ignored],
              "settings": [f"[{table}] {key} = {toml_value(value)}" for table, key, value in settings], "kept": kept,
              "left": left, "problems": []}
    with store.locked():
        before_queue = queue_file.read_bytes() if queue_file.exists() else None
    try:
        if settings:
            replace(machine_path, write_settings(machine_before.decode(), settings).encode())
        store.adopt(wanted, ignored, now=now)
        report["problems"] = verify(machine_path, store, wanted, ignored, settings, controls_file, controls_before)
    except Exception as error:      # a half-written result is put back, whatever stopped it
        report["problems"] = [f"{type(error).__name__}: {error}"]
    if report["problems"]:
        replace(machine_path, machine_before)
        replace(controls_file, controls_before)
        with store.locked():
            if before_queue is None:
                queue_file.unlink(missing_ok=True)
            else:
                replace(queue_file, before_queue)
        report["status"] = "failed"
        return report
    done = {key: report[key] for key in ("backup", "queue", "ignored", "settings", "kept", "left")}
    done["intents"] = done["queue"]      # already intents of the store: `upgrade` has nothing to turn
    replace(marker, json.dumps(done, ensure_ascii=False, indent=2).encode())
    return report


def upgrade(where, store, *, now):
    """A queue migrated before the owner's intents moved into the store sits there as startable `card`/`epic` entries,
    which the plan sweeps. The first reader after the switch turns the marker's queue into intents (only while the store
    holds none, so a later change of the owner stands) and notes it in the marker, which makes the step happen once."""
    marker = Path(where) / MARKER
    if not marker.exists():
        return
    try:
        done = json.loads(marker.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(done, dict) or "intents" in done:
        return
    wanted, legacy = [], set()
    for entry_id in done.get("queue") or []:
        kind, project, ref = str(entry_id).split(":", 2)
        legacy.add(entry_id)
        wanted.append((queue_intents.STORED[kind], project, int(ref) if kind == "card" else ref))
    store.import_intents(wanted, legacy, now=now)
    replace(marker, json.dumps(dict(done, intents=[f"{k}:{p}:{r}" for k, p, r in wanted]), ensure_ascii=False,
                               indent=2).encode())


def verify(machine_path, store, wanted, ignored, settings, controls_file, controls_before):
    """The read-back: the settings through a fresh load of the machine, the entries as the store holds them now, the
    controls file as it was."""
    from ..settings import config
    problems = checked(machine_path, config.load(machine_path), settings)
    held = {e["id"]: e for e in store.entries()}
    ids = [f"{k}:{p}:{r}" for k, p, r in wanted]
    for entry_id in ids + [f"{k}:{p}:{r}" for k, p, r in ignored]:
        if entry_id not in held:
            problems.append(f"queue entry {entry_id} is missing")
    present = [i for i in [e["id"] for e in store.entries()] if i in set(ids)]
    if present != [i for i in ids if i in held]:
        problems.append(f"queue order is {present}, not {ids}")
    for kind, project, ref in ignored:
        entry = held.get(f"{kind}:{project}:{ref}")
        if entry and entry["state"] not in ("ignored", "running", "done"):
            problems.append(f"queue entry {entry['id']} is {entry['state']}, not ignored")
    if controls_file.read_bytes() != controls_before:
        problems.append("controls.json changed")
    return problems
