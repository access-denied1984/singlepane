"""The `Agent` port on Hermes: one `hermes chat` process per role, apart from the engine.

State of an agent, in `<state>/<handle>/`: `agent.json` (pid, start time of the process, folder), `out.jsonl` (its
stream-json output), `err.txt`, `exit` (written by the wrapper when the command ends: its exit code) and, once
read, `result.json`. The engine keeps nothing in memory, so a new engine reads an agent an old one started.
"""
import json
import os
import shlex
import subprocess
import tempfile
import tomllib
import uuid
from pathlib import Path

from ..agent import FAILED, FINISHED, RESULT_FILE, RUNNING, UNKNOWN, AgentResult

DEFAULTS = Path(__file__).resolve().parents[1] / "defaults.toml"
STATE = Path.home() / ".local" / "state" / "singlepane" / "agents"
WRAPPER = 'rc=0; "$@" || rc=$?; printf %s "$rc" > "$AGENT_DIR/exit.tmp" && mv "$AGENT_DIR/exit.tmp" "$AGENT_DIR/exit"'


def default_command():
    with DEFAULTS.open("rb") as handle:
        return tomllib.load(handle)["agent"]["command"]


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


class HermesAgent:
    def __init__(self, profile_of=lambda provider: provider, command=None, state=None):
        """`profile_of(provider)` is the Hermes profile of a provider's settings; `command` is the command line as
        settings data (default: `engine/defaults.toml`)."""
        self.profile_of = profile_of
        self.command = command or default_command()
        self.state = Path(state) if state else STATE
        self.children = {}      # the processes this engine started: reaped on poll, so a finished one is no zombie

    def start(self, role, model, folder, prompt, effort="medium", handle=None):
        provider = model.partition(":")[0]
        folder = str(Path(folder).resolve())
        words = {"profile": self.profile_of(provider), "provider": provider, "model": model.partition(":")[2],
                 "folder": folder, "prompt": prompt, "role": role, "effort": effort}
        argv = [word.format(**words) for word in shlex.split(self.command)]
        (Path(folder) / RESULT_FILE).unlink(missing_ok=True)    # an old file is no answer to this run
        handle = handle or uuid.uuid4().hex
        home = self.state / handle
        home.mkdir(parents=True)               # FileExistsError: the handle is used
        info = {"pid": None, "started": None, "folder": folder, "role": role, "model": model}
        write_json(home / "agent.json", info)     # before the process: a start cut off here is a lost agent, not a second one
        with (home / "out.jsonl").open("wb") as out, (home / "err.txt").open("wb") as err:
            process = subprocess.Popen(["sh", "-c", WRAPPER, "sh", *argv], cwd=folder, stdin=subprocess.DEVNULL,
                                       stdout=out, stderr=err, start_new_session=True,
                                       env={**os.environ, "AGENT_DIR": str(home)})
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
        session = read_session(home / "out.jsonl")
        verdict, data = read_verdict(Path(info["folder"]) / RESULT_FILE)
        code = (home / "exit").read_text().strip() if (home / "exit").exists() else None
        if code != "0":
            tail = (home / "err.txt").read_text(errors="replace")[-200:].strip()
            reason = "agent was killed or lost" if code is None else f"agent exited with code {code}"
            verdict, data = FAILED, {"reason": reason + (f": {tail}" if tail else "")}
        done = {"verdict": verdict, "data": data, "session": session}
        with tempfile.NamedTemporaryFile("w", dir=home, delete=False) as handle_out:
            json.dump(done, handle_out)
        os.replace(handle_out.name, stored)
        return done


def read_session(output):
    """The session id of the stream: the last event that names one (the `init` event may carry it empty)."""
    session = None
    for line in Path(output).read_text(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("session_id"), str) and event["session_id"]:
            session = event["session_id"]
    return session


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
