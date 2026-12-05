"""The repository's check command, run apart from the engine like an agent: one `sh -c <command>` process per run.

State of a run, in `<state>/<handle>/`: `run.json` (pid, start time of the process, folder, command), `out.txt` (stdout and
stderr together) and `exit` (written by the wrapper when the command ends: its exit code). The engine keeps nothing in
memory, so a new engine reads a run an old one started, and a run that is still going is not started again.
"""
import json
import os
import subprocess
import tempfile
from pathlib import Path

from .hermes_agent import process_start

FINISHED, RUNNING, UNKNOWN = "finished", "running", "unknown"
STATE = Path.home() / ".local" / "state" / "singlepane" / "checks"
WRAPPER = 'rc=0; sh -c "$1" || rc=$?; printf %s "$rc" > "$RUN_DIR/exit.tmp" && mv "$RUN_DIR/exit.tmp" "$RUN_DIR/exit"'
HEAD, TAIL = 500, 3000         # characters of the output a result keeps: the start (of a long output), and the end


class CommandCheck:
    def __init__(self, state=None):
        self.state = Path(state) if state else STATE
        self.children = {}      # the processes this engine started: reaped on poll, so a finished one is no zombie

    def start(self, handle, folder, command):
        home = self.state / handle
        home.mkdir(parents=True)                # FileExistsError: the handle is used
        info = {"pid": None, "started": None, "folder": str(folder), "command": command}
        write_json(home / "run.json", info)
        with (home / "out.txt").open("wb") as out:
            process = subprocess.Popen(["sh", "-c", WRAPPER, "sh", command], cwd=folder, stdin=subprocess.DEVNULL,
                                       stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                                       env={**os.environ, "RUN_DIR": str(home)})
        write_json(home / "run.json", {**info, "pid": process.pid, "started": process_start(process.pid)})
        self.children[handle] = process
        return handle

    def poll(self, handle):
        home = self.state / handle
        if (home / "exit").exists():
            return FINISHED
        if not (home / "run.json").exists():
            return UNKNOWN
        info = json.loads((home / "run.json").read_text())
        child = self.children.get(handle)
        if child is not None:
            child.poll()
        alive = info["started"] is not None and process_start(info["pid"]) == info["started"]
        return RUNNING if alive else FINISHED

    def result(self, handle):
        """`{exit, head, tail}` of a finished run: `exit` is None when the process was lost before it wrote its code."""
        home = self.state / handle
        code = (home / "exit").read_text().strip() if (home / "exit").exists() else None
        text = (home / "out.txt").read_text(errors="replace") if (home / "out.txt").exists() else ""
        return {"exit": int(code) if code and code.lstrip("-").isdigit() else None,
                "head": text[:HEAD] if len(text) > TAIL else "", "tail": text[-TAIL:]}


def write_json(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        json.dump(value, out)
    os.replace(out.name, path)
