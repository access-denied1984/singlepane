"""The `command` node of a scheme: a program of its `run` in the task's worktree, a process of its own (adapters/command_check.py).

The words `{folder}`, `{branch}`, `{head}`, `{ref}`, `{file:PATH}` (the file's content, a relative PATH from the worktree) and
`{env:NAME}` are replaced in each argument; the process gets the daemon's variables its `env` names and `RUN_DIR`, nothing else.
The result is `ok` (exit 0), `failed` or `timeout` with `data: {exit, tail}`. Nothing secret reaches the journal: an output that holds
a secret is `***`. A run that left no result is run again (the node has `repeat = "safe"` or a `done_when`, which is asked first).
"""
import os
import uuid
from pathlib import Path

from . import interpret, processes, settings_view
from .adapters.command_check import FINISHED, TAIL, UNKNOWN
from .per import PER, recorded_value
from .rounds import stopping_of
from .run import Done, Pending, command_check, keep_result_out_of_git, marks_token, workspace


class Unresolved(Exception):
    """A `{file:}` or `{env:}` word that gives no value; the message names it and holds none."""


def _reference(name, folder):
    """The value of `file:PATH` or `env:NAME` now."""
    kind, _, argument = name.partition(":")
    if kind == "env":
        if argument not in os.environ:
            raise Unresolved(f"the environment variable {argument} is not set")
        return os.environ[argument]
    try:
        return (Path(folder) / Path(argument).expanduser()).read_text().removesuffix("\n")
    except (OSError, UnicodeDecodeError) as error:
        raise Unresolved(f"cannot read {argument}: {error.__class__.__name__}") from None


def _given(node, folder):
    """`{name: value}` of what the process is given that must not be shown: each `{file:}` and `{env:}` of `run`, and each variable of
    `env` whose name says it is a secret."""
    found = {m[1]: _reference(m[1], folder) for word in node.run for m in settings_view.REFERENCE.finditer(word) if ":" in m[1]}
    found.update({f"env:{name}": os.environ[name] for name in node.env
                  if name in os.environ and settings_view.secret((name,), os.environ[name])})
    return found


def _settings_secrets(loaded):
    """Every secret of every layer, and the content of every file a setting points to (`*_file`, `{file:PATH}`)."""
    found = set(settings_view.secrets([loaded]))
    for path, layers in loaded.history.items():
        for _, value in layers:
            if not isinstance(value, str):
                continue
            file = value[len("{file:"):-1] if value.startswith("{file:") else value if path.endswith("_file") else ""
            if file:
                try:
                    found.add(Path(file).expanduser().read_text())
                except (OSError, UnicodeDecodeError):
                    pass
    return found


def run(ctx, node):
    if node.done_when and interpret.condition(ctx.flow.scheme, node.done_when, ctx.facts, ctx.entries, ctx.flow.live):
        return Done("ok", note="already done")
    folder = workspace(ctx)
    keep_result_out_of_git(folder)
    words = {"folder": str(folder), "branch": ctx.branch or "", "head": ctx.facts.head or "", "ref": ctx.ref.text()}
    try:
        given = _given(node, folder)
    except Unresolved as error:
        return Done("failed", {"exit": None, "tail": "", "reason": str(error)})
    values = {**words, **given}
    argv = [settings_view.REFERENCE.sub(lambda m: values[m[1]], word) for word in node.run]
    env = {name: os.environ[name] for name in node.env if name in os.environ}
    handle, runner = uuid.uuid4().hex, command_check(ctx)
    bound = {fact: recorded_value(fact, ctx.facts, ctx.round) for fact in ctx.flow.per_of(node.id)      # what its result counts for
             if fact != "head" and not PER[fact].at_end and PER[fact].applies(ctx.facts)}
    ctx.journal.append({"started": node.id, "handle": handle, "runs": "command", "folder": str(folder), "head": ctx.facts.head,
                        "branch": ctx.branch, "source": "engine", **marks_token(ctx), **({"per": bound} if bound else {})})      # known before the process exists
    try:
        runner.start_argv(handle, folder, argv, env, given)
    except (OSError, ValueError) as error:         # its text may quote a word of the command
        return Done("failed", {"exit": None, "tail": "", "reason": f"the command was not started: {error.__class__.__name__}"})
    return Pending(f"command {handle}", started=True)


def _tail(ctx, node, home, folder):
    """The end of the output of the run in `home`, `***` when the whole of it holds a secret (a cut could leave a part of one) or when
    what the process was given can no longer be told. The file on disk is scrubbed too."""
    out = home / "out.txt"
    try:
        given = _given(node, folder)
    except Unresolved:
        given = None
    if given is None or not ((home / processes.HIDDEN_FILE).exists() and processes.hidden_unchanged(home, given)):
        processes.scrub_file(out, None)
        return settings_view.MASK
    text = out.read_text(errors="replace") if out.exists() else ""
    return _mask(out, text, {*_settings_secrets(ctx.loaded), *given.values()})[-TAIL:]


def _mask(out, text, values):
    """`text` of the file `out` as it may be shown; the file is rewritten when it holds one of `values`."""
    hidden = {form for value in values for form in (value, value.strip()) if form.strip()}
    shown = settings_view.redact(text, hidden)
    if shown != text:
        processes.scrub_file(out, list(hidden))
    return shown


def scrub_stopped(loaded, home):
    """The output of a run the owner stopped, which no result reads: deleted when the process was given a secret, else masked. A folder
    without `hidden.json` is not a run of a command node."""
    if not (home / processes.HIDDEN_FILE).exists():
        return
    out = home / "out.txt"
    if not processes.hidden_unchanged(home, {}):        # it lists a value
        processes.scrub_file(out, None)
    elif out.exists():
        _mask(out, out.read_text(errors="replace"), _settings_secrets(loaded))


def recover(ctx, node, started):
    """The run a started entry names: going (waited for; killed after `node.timeout`), ended (its result), or lost (None: run again)."""
    begun = [e for e in started if e.get("handle")]
    if not begun:
        return None
    if stopping_of(ctx.entries):
        return Pending("stopping")          # the owner stopped the round: no result is recorded for a run being stopped
    info, runner = begun[-1], command_check(ctx)
    handle = info["handle"]
    state = runner.poll(handle)
    if state == UNKNOWN:
        return None             # the engine died before the process was started: nothing runs under this handle
    if state != FINISHED:
        if node.timeout is not None and runner.age(handle) > node.timeout:
            runner.kill(handle)
        return Pending(f"command {handle} is running")
    found = runner.result(handle)
    lost = found["exit"] is None
    if (lost or found.get("timeout")) and runner.stop(handle, force=True) != "gone":
        return Pending(f"command {handle} is being killed")      # no result and no second run while a process of it runs
    if lost and not found.get("timeout"):
        _tail(ctx, node, runner.state / handle, info["folder"])       # run again: nothing reads this output, so it is scrubbed now
        return None
    result = "ok" if found["exit"] == 0 else "timeout" if found.get("timeout") else "failed"
    data = {"exit": found["exit"], "tail": _tail(ctx, node, runner.state / handle, info["folder"])}
    return Done(result, data, info.get("head"))
