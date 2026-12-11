"""A command run apart from the engine like an agent, one process per run: the repository's check command (`start`: `sh -c <command>`)
or a program and its arguments that no shell parses (`start_argv`).

State of a run, in `<state>/<handle>/`: `run.json` (pid, start time of the process, folder; the command of `start`), `out.txt` (stdout and
stderr together) and `exit` (written by the wrapper when the command ends: its exit code). The engine keeps nothing in
memory, so a new engine reads a run an old one started, and a run that is still going is not started again.
"""
import json
import os
import subprocess
import time
from pathlib import Path

from ...common import legacy
from .. import processes
from ..processes import LAUNCH_GRACE, LAUNCH_WAIT, TOKEN_ENV, alive, launching, new_launch, stop_run, wrapper, write_json

FINISHED, RUNNING, UNKNOWN = "finished", "running", "unknown"
STATE = legacy.folder(Path.home() / ".local" / "state" / "vataga") / "checks"


def command_for(launch_wait):
    return wrapper("RUN_DIR", 'sh -c "$1"', launch_wait)


SHELL_ADDS = ("PWD", "OLDPWD", "SHLVL", "_")      # variables a shell exports on its own


def argv_command_for(launch_wait, env):
    """The wrapper of `start_argv`: the words are run as they are. `nice` executes them as a program, never as a builtin of the shell
    or an assignment; `env` takes out what the shell added."""
    unset = "".join(f" -u {name}" for name in SHELL_ADDS if name not in env)
    return wrapper("RUN_DIR", f'/usr/bin/env{unset} /usr/bin/nice -n 0 -- "$@"', launch_wait)


WRAPPER = command_for(LAUNCH_WAIT)
HEAD, TAIL = 500, 3000         # characters of the output a result keeps: the start (of a long output), and the end


class CommandCheck:
    def __init__(self, state=None, launch_wait=LAUNCH_WAIT, launch_grace=LAUNCH_GRACE, clock=time.time):
        self.state = Path(state) if state else STATE
        self.launch_wait, self.launch_grace, self.clock = launch_wait, launch_grace, clock
        self.children = {}      # the processes this engine started: reaped on poll, so a finished one is no zombie

    def start_argv(self, handle, folder, argv, env, given=None):
        """As `start`, for a program and its arguments: no shell parses them and the process gets `env` and `RUN_DIR` only. `RUN_DIR`
        is also what marks its processes (`stop`, `kill`). The words and `env` may hold secrets: `run.json` keeps neither. `hidden.json`
        records `given`, the values not to be shown, before there is a run to recover (processes.write_hidden)."""
        home = self.state / handle
        home.mkdir(parents=True)
        processes.write_hidden(home, given or {})
        info = {"pid": None, "started": None, "folder": str(folder), **new_launch(self.launch_wait, self.launch_grace, self.clock),
                "run_token": str(home), "token_env": "RUN_DIR"}
        write_json(home / "run.json", info)
        with (home / "out.txt").open("wb") as out:
            process = subprocess.Popen(["sh", "-c", argv_command_for(self.launch_wait, env), "sh", *argv], cwd=folder, stdin=subprocess.DEVNULL,
                                       stdout=out, stderr=subprocess.STDOUT, start_new_session=True, env={**env, "RUN_DIR": str(home)})
        processes.record_started(home, info, process, "run.json")
        self.children[handle] = process
        return handle

    def start(self, handle, folder, command):
        home = self.state / handle
        home.mkdir(parents=True)                # FileExistsError: the handle is used
        info = {"pid": None, "started": None, "folder": str(folder), "command": command,
                **new_launch(self.launch_wait, self.launch_grace, self.clock)}
        write_json(home / "run.json", info)
        with (home / "out.txt").open("wb") as out:
            process = subprocess.Popen(["sh", "-c", command_for(self.launch_wait), "sh", command], cwd=folder, stdin=subprocess.DEVNULL,
                                       stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                                       env={**os.environ, **processes.task_tmpdir(folder), "RUN_DIR": str(home), TOKEN_ENV: info["run_token"]})
        processes.record_started(home, info, process, "run.json")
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
        if info.get("pid") is None:        # the engine was cut off between the process and its record
            return RUNNING if launching(info, self.clock()) else FINISHED
        return RUNNING if alive(info) else FINISHED

    def stop(self, handle, force=False):
        """`gone`, `signalled` or `unknown`, as `Agent.stop` (vataga/engine/agent.py)."""
        try:
            info = json.loads((self.state / handle / "run.json").read_text())
        except (OSError, ValueError):
            return "gone"
        return stop_run(info, force, self.clock())

    def age(self, handle):
        """Seconds since the run was started (0 when it is not known)."""
        try:
            return self.clock() - json.loads((self.state / handle / "run.json").read_text())["created"]
        except (OSError, ValueError, KeyError):
            return 0

    def kill(self, handle):
        """Every process of the run gets SIGKILL (the timeout of a step): the run's `timeout` file records why, so its result says so. `gone`, `signalled` or `unknown` as `stop`."""
        home = self.state / handle
        if home.is_dir():
            (home / "timeout").touch()
        return self.stop(handle, force=True)

    def result(self, handle):
        """`{exit, head, tail}` of a finished run: `exit` is None when the process was lost before it wrote its code; `timeout` is true when `kill` ended it."""
        home = self.state / handle
        code = (home / "exit").read_text().strip() if (home / "exit").exists() else None
        text = (home / "out.txt").read_text(errors="replace") if (home / "out.txt").exists() else ""
        found = {"exit": int(code) if code and code.lstrip("-").isdigit() else None,
                 "head": text[:HEAD] if len(text) > TAIL else "", "tail": text[-TAIL:]}
        return {**found, "timeout": True} if (home / "timeout").exists() else found
