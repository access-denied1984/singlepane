"""What the agent adapters that start a command share: the state folder of an agent, the process it runs as, and the port
on top of them (`ProcessAgent`: one command per role, apart from the engine).

State of an agent, in `<STATE>/<handle>/`: `agent.json` (pid, start time of the process, folder), `out.jsonl` (its output),
`err.txt`, `exit` (written by the wrapper when the command ends: its exit code) and, once read, `result.json`. The engine
keeps nothing in memory, so a new engine reads an agent an old one started.

An adapter is a command line as settings data, plus a parser of its output for the session id. The words `{model}` (the
CLI's name of it), `{effort}` `{folder}` `{prompt}` `{role}` `{provider}` and the ones the adapter adds (`{profile}`,
`{config_dir}`) are replaced in each argument, so a prompt needs no quoting; `{permission_mode}` is the role's `write_args`
or `read_args` as one word, and the argument `{sandbox_args}` is replaced by those arguments, one word each.
"""
import json
import os
import shlex
import subprocess
import tempfile
import uuid
from pathlib import Path

from .agent import FAILED, FINISHED, RESULT_FILE, RUNNING, UNKNOWN, AgentResult

STATE = Path.home() / ".local" / "state" / "singlepane" / "agents"
WRAPPER = 'rc=0; "$@" || rc=$?; printf %s "$rc" > "$AGENT_DIR/exit.tmp" && mv "$AGENT_DIR/exit.tmp" "$AGENT_DIR/exit"'


def write_json(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        json.dump(value, out)
    os.replace(out.name, path)


def process_start(pid):
    """The start time of a process in clock ticks, or None when it is gone or a zombie."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = stat[stat.rindex(")") + 2:].split()    # after the command name, which may hold spaces
    return None if fields[0] == "Z" else int(fields[19])


def json_events(lines):
    """The JSON objects among the lines of an agent's output (the others are skipped)."""
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def count(value):
    """A token count of a field: the integer, or 0 when the field is missing or not a number."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def read_verdict(path):
    try:
        raw = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return FAILED, {"reason": f"the role left no {RESULT_FILE}"}
    except (OSError, ValueError) as error:
        return FAILED, {"reason": f"{RESULT_FILE} is not valid JSON: {error}"}
    if not isinstance(raw, dict) or not isinstance(raw.get("verdict"), str) or not raw["verdict"]:
        return FAILED, {"reason": f"{RESULT_FILE} has no verdict"}
    data = raw.get("data", {})
    if not isinstance(data, dict):
        return FAILED, {"reason": f"{RESULT_FILE}: data is not an object"}
    return raw["verdict"], data


def command_words(command, words, args=""):
    """The argv of `command` (one argument per word) with `words` replaced in each; the argument `{sandbox_args}` is `args`, split."""
    argv = []
    for word in shlex.split(command):
        if word == "{sandbox_args}":
            argv.extend(shlex.split(args))
        else:
            argv.append(word.format(**words, permission_mode=args, sandbox_args=args))
    return argv


class ProcessAgent:
    def __init__(self, command, session_of, usage_of=lambda lines: None, state=None, models=None, env=None, write_args="", read_args="",
                 writes_code=lambda role: False, context=lambda provider: {}):
        """`command`: the command line as settings data. `session_of(lines)`: the session id of the agent's output lines, or
        None. `usage_of(lines)`: the token usage of those lines (the five counts), or None. `models`: the settings' model name -> the CLI's name. `env`: variables (templates) added to the environment.
        `writes_code(role)` picks `write_args` or `read_args`; `context(provider)`: the words the provider's settings add."""
        self.command, self.session_of, self.usage_of = command, session_of, usage_of
        self.models, self.env = models or {}, env or {}
        self.write_args, self.read_args = write_args, read_args
        self.writes_code, self.context = writes_code, context
        self.state = Path(state) if state else STATE
        self.children = {}      # the processes this engine started: reaped on poll, so a finished one is no zombie

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        provider, _, name = model.partition(":")
        folder = str(Path(folder).resolve())
        words = {"provider": provider, "model": self.models.get(name, name), "folder": folder, "prompt": prompt,
                 "role": role, "effort": effort, **self.context(provider)}
        args = self.write_args if self.writes_code(role) else self.read_args
        argv = command_words(self.command, words, args)
        env = {key: value.format(**words) for key, value in self.env.items()}
        (Path(folder) / RESULT_FILE).unlink(missing_ok=True)    # an old file is no answer to this run
        handle = handle or uuid.uuid4().hex
        home = self.state / handle
        home.mkdir(parents=True)               # FileExistsError: the handle is used
        info = {"pid": None, "started": None, "folder": folder, "role": role, "model": model}
        write_json(home / "agent.json", info)     # before the process: a start cut off here is a lost agent, not a second one
        with (home / "out.jsonl").open("wb") as out, (home / "err.txt").open("wb") as err:
            process = subprocess.Popen(["sh", "-c", WRAPPER, "sh", *argv], cwd=folder, stdin=subprocess.DEVNULL,
                                       stdout=out, stderr=err, start_new_session=True,
                                       env={**os.environ, **{k: v for k, v in env.items() if v}, "AGENT_DIR": str(home)})
        write_json(home / "agent.json", {**info, "pid": process.pid, "started": process_start(process.pid)})
        self.children[handle] = process
        return handle

    def poll(self, handle):
        home = self.state / handle
        if (home / "exit").exists() or (home / "result.json").exists():
            return FINISHED
        if not (home / "agent.json").exists():
            return UNKNOWN
        info = json.loads((home / "agent.json").read_text())
        child = self.children.get(handle)
        if child is not None:
            child.poll()
        alive = process_start(info["pid"]) == info["started"] and info["started"] is not None
        return RUNNING if alive else FINISHED

    def result(self, handle) -> AgentResult:
        home = self.state / handle
        stored = home / "result.json"
        if stored.exists():
            return json.loads(stored.read_text())
        if self.poll(handle) != FINISHED:
            raise RuntimeError(f"agent {handle} is still running")
        info = json.loads((home / "agent.json").read_text())
        output = (home / "out.jsonl").read_text(errors="replace").splitlines()
        session, usage = self.session_of(output), self.usage_of(output)
        verdict, data = read_verdict(Path(info["folder"]) / RESULT_FILE)
        code = (home / "exit").read_text().strip() if (home / "exit").exists() else None
        if code != "0":
            tail = (home / "err.txt").read_text(errors="replace")[-200:].strip()
            reason = "agent was killed or lost" if code is None else f"agent exited with code {code}"
            verdict, data = FAILED, {"reason": reason + (f": {tail}" if tail else "")}
        done = {"verdict": verdict, "data": data, "session": session, "usage": usage}
        with tempfile.NamedTemporaryFile("w", dir=home, delete=False) as handle_out:
            json.dump(done, handle_out)
        os.replace(handle_out.name, stored)
        return done


def from_settings(loaded, name, session_of, usage_of=lambda lines: None, state=None, context=None):
    """The `ProcessAgent` of the adapter `name`, from its table `[agents.<name>]` of the settings. `context(provider)` adds
    words to the provider's own (`config_dir`, expanded)."""
    base = f"agents.{name}"

    def provider_words(provider):
        config_dir = loaded.value(f"providers.{provider}.config_dir")
        return {"config_dir": str(Path(config_dir).expanduser()) if config_dir else "", **(context(provider) if context else {})}

    return ProcessAgent(loaded.value(f"{base}.command"), session_of, usage_of, state=state, models=loaded.table(f"{base}.models"),
                        env=loaded.table(f"{base}.env"), write_args=loaded.value(f"{base}.write_args", ""),
                        read_args=loaded.value(f"{base}.read_args", ""),
                        writes_code=lambda role: bool(loaded.value(f"roles.{role}.writes_code", False)),
                        context=provider_words)
