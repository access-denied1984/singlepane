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
import hashlib
import json
import logging
import os
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from . import tools
from .agent import FAILED, FINISHED, RESULT_FILE, RUNNING, UNKNOWN, AgentError, AgentResult

SELF_CGROUP, CGROUP_ROOT = Path("/proc/self/cgroup"), Path("/sys/fs/cgroup")
LOG = logging.getLogger("vataga.processes")
STATE = Path.home() / ".local" / "state" / "vataga" / "agents"
WATCHER_ENV = "VATAGA_WATCHER"  # marks the orphan watcher: a process of the service cgroup that is neither the daemon nor a run
TOKEN_ENV = "VATAGA_RUN"        # the environment key that marks every process of one launch (`run_token`)
LAUNCH_WAIT, LAUNCH_GRACE, STOP_GRACE = 30, 5, 10      # shipped `daemon.launch_wait`, `daemon.launch_grace` and `daemon.stop_grace`
VALUES_MAX = 60000                  # bytes of live-check values the capture's pipe takes before it is read (a pipe holds 64 KiB)
LOST_CAPTURE = "the output capture ended before the agent"
SCAN_TRIES, SCAN_PAUSE = 6, 0.02     # reads of an unreadable environ before a process is called unreadable
NOT_STARTED = 125                   # the exit code of a wrapper that saw no `go` file: the command never ran


def waiting(directory, launch_wait):
    """The script that waits for `$<directory>/go` (the engine creates it once pid and token are recorded), at most `launch_wait`
    seconds, then exits 125 without running anything."""
    return (f't=$(($(date +%s)+{int(launch_wait)})); until [ -e "${directory}/go" ]; do '
            f'[ "$(date +%s)" -lt "$t" ] || exit {NOT_STARTED}; sleep 0.05; done; ')


def wrapper(directory, command, launch_wait=LAUNCH_WAIT):
    """The script of a wrapper: it waits as `waiting` says; else it runs `command` and writes its exit code to `exit`."""
    return (waiting(directory, launch_wait) + f'rc=0; {command} || rc=$?; printf %s "$rc" > "${directory}/exit.tmp" && '
            f'mv "${directory}/exit.tmp" "${directory}/exit"')


def command_for(launch_wait):
    return wrapper("AGENT_DIR", '"$@"', launch_wait)


def capture_command_for(launch_wait):
    """The wrapper of a run under the output capture: after `go` the capture takes the place of the shell (same pid and start time), so
    it is the leader, and it writes `exit` itself: a leader gone without `exit` is a capture that died."""
    return waiting("AGENT_DIR", launch_wait) + 'exec "$@"'


WRAPPER = command_for(LAUNCH_WAIT)


def write_json(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        json.dump(value, out)
    os.replace(out.name, path)


HIDDEN_FILE = "hidden.json"


def _digest(salt, value):
    return hashlib.sha256((salt + value).encode()).hexdigest()


def write_hidden(home, env):
    """`<home>/hidden.json` (mode 0600): for each name of `env` a salt and sha256(salt + value), so a later reader can tell that a value
    is the one the role was given without the file holding it."""
    found = {}
    for name, value in env.items():
        salt = secrets.token_hex(16)
        found[name] = {"salt": salt, "sha256": _digest(salt, value)}
    path = Path(home) / HIDDEN_FILE
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as out:
        json.dump(found, out)


def hidden_unchanged(home, env):
    """Whether `env` (name -> value now) still holds, for every name `<home>/hidden.json` lists, the value the role was given. No file:
    nothing was given, so nothing changed; a file that cannot be read counts as changed."""
    path = Path(home) / HIDDEN_FILE
    if not path.exists():
        return True
    try:
        given = json.loads(path.read_text())
        return all(name in env and _digest(entry["salt"], env[name]) == entry["sha256"] for name, entry in given.items())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def hidden_covered(home, values):
    """Whether every name `<home>/hidden.json` lists has one of `values` as its value."""
    try:
        given = json.loads((Path(home) / HIDDEN_FILE).read_text())
        return all(any(_digest(entry["salt"], value) == entry["sha256"] for value in values) for entry in given.values())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def unscrubbed(state):
    """The handles under `state` whose folder holds a `hidden.json` and no `scrubbed`."""
    try:
        return sorted(p.name for p in Path(state).iterdir() if (p / HIDDEN_FILE).exists() and not (p / "scrubbed").exists())
    except OSError:
        return []


def scrub_file(path, values):
    """`path` rewritten atomically with `values` masked (a JSON file as data, any other as text); deleted when `values` is None or the
    file cannot be redacted. A missing file stays missing."""
    from .settings_view import redact_all
    if not path.exists():
        return
    try:
        if values is None:
            raise ValueError
        text = path.read_text(errors="replace")
        if path.suffix == ".json":
            text = json.dumps(redact_all(json.loads(text), values))
        else:
            text = redact_all(text, values)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
            out.write(text)
        os.chmod(out.name, path.stat().st_mode & 0o777)
        os.replace(out.name, path)
    except (OSError, ValueError):
        path.unlink(missing_ok=True)


def process_start(pid):
    """The start time of a process in clock ticks, or None when it is gone or a zombie."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = stat[stat.rindex(")") + 2:].split()    # after the command name, which may hold spaces
    return None if fields[0] == "Z" else int(fields[19])


def boot_ticks(epoch):
    """The clock ticks since boot at the wall-clock time `epoch` (start times in /proc are counted from boot)."""
    booted = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime"))
    return int((epoch - booted) * os.sysconf("SC_CLK_TCK"))


def launch_start(info):
    """When a run's processes began, in boot ticks: its leader's start, else (no pid recorded) the time its run dir was made, less a second."""
    if info.get("started") is not None:
        return info["started"]
    return boot_ticks(info["created"]) - os.sysconf("SC_CLK_TCK") if info.get("created") else None


def new_launch(wait, grace, clock=time.time):
    """The launch record every run keeps in its json: the token that marks its processes and the time the run dir was made."""
    return {"run_token": uuid.uuid4().hex, "created": clock(), "launch_wait": wait, "launch_grace": grace}


def launching(info, now):
    """Whether the run's wrapper may still come to be recorded: no pid yet, and less than `launch_wait` + `launch_grace` seconds since
    the run dir was made (the wrapper exits 125 by then on its own, having seen no `go`)."""
    return info.get("pid") is None and now - info.get("created", 0) < info.get("launch_wait", 0) + info.get("launch_grace", 0)


def alive(info):
    """Whether the leader of a run (pid and start time as recorded) is still running."""
    return info.get("started") is not None and process_start(info.get("pid")) == info["started"]


def record_started(home, info, process, name):
    """Write the pid, pgid and start time of the wrapper, then let it go: `go` is created only after the record exists."""
    write_json(home / name, {**info, "pid": process.pid, "pgid": process.pid, "started": process_start(process.pid)})
    (home / "go").touch()


def environ_of(pid):
    """The environment a process started with, as bytes (OSError when it is gone or cannot be read)."""
    return Path(f"/proc/{pid}/environ").read_bytes()


def has_token(environ, token=None, name=TOKEN_ENV):
    """Whether an environ holds `<name>=<token>` (any token when `token` is None)."""
    key = f"{name}=".encode()
    return any(item == key + token.encode() if token else item.startswith(key) for item in environ.split(b"\0"))


class Owned:
    """The pidfds of the processes of a launch, and whether the scan could tell every process of the user's apart."""

    def __init__(self):
        self.fds, self.certain = [], True

    def close(self):
        for fd in self.fds:
            os.close(fd)
        self.fds = []


def owned(token, since=None, name=TOKEN_ENV):
    """The processes of the user whose environ holds `token`, as pidfds (the pidfd refers to that very process, whatever happens to
    its number). A pid that cannot be opened is gone; one whose environ cannot be read (after a few tries) makes the scan uncertain, unless it
    started before `since` (the leader's start time): no descendant is older than its ancestor, so `ssh-agent` or `systemd --user`
    (whose environ no process may read) are not in doubt."""
    found, uid = Owned(), os.getuid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        pid = int(entry)
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            fd = os.pidfd_open(pid)
        except OSError:
            continue
        keep = False
        try:
            for attempt in range(SCAN_TRIES):
                try:
                    keep = has_token(environ_of(pid), token, name)
                    break
                except OSError:
                    started = process_start(pid)
                    if started is None or (since is not None and started < since):      # gone, a zombie, or older than the launch
                        break
                    if attempt == SCAN_TRIES - 1:
                        found.certain = False
                    else:
                        time.sleep(SCAN_PAUSE)      # a process in the middle of exec has no readable environ for a moment
        finally:
            if keep:
                found.fds.append(fd)
            else:
                os.close(fd)
    return found


def owned_left(info):
    """Whether a process of the run may remain (one is found, or the scan could not tell)."""
    found = owned(info["run_token"], launch_start(info), info.get("token_env", TOKEN_ENV))
    try:
        return bool(found.fds) or not found.certain
    finally:
        found.close()


def service_procs():
    """The pids of the daemon's systemd service cgroup, or None when it is not a service or its `cgroup.procs` cannot be read."""
    try:
        line = next(l for l in SELF_CGROUP.read_text().splitlines() if l.startswith("0::"))
        path = line[3:]
        if not path.endswith(".service"):
            return None
        return [int(pid) for pid in (CGROUP_ROOT / path.lstrip("/") / "cgroup.procs").read_text().split()]
    except (OSError, StopIteration, ValueError):
        return None


def old_processes_alive():
    """Whether a process started before run tokens may still run: the service cgroup holds one that is neither the daemon nor
    marked with a token. None when the cgroup cannot be read."""
    procs = service_procs()
    if procs is None:
        return None
    for pid in procs:
        if pid == os.getpid() or process_start(pid) is None:
            continue
        try:
            environ = environ_of(pid)
            if has_token(environ) or has_token(environ, "1", WATCHER_ENV):
                continue
        except OSError:
            if process_start(pid) is None:
                continue
        return True
    return False


def stop_old(info):
    """A handle made before run tokens: nothing is signalled; `gone` once its leader and every process the service ever started are gone."""
    if info.get("pid") is None:
        return "gone"
    if alive(info):
        return "signalled"          # drained: the stop stays open until the leader ends
    if old_processes_alive() is False:
        return "gone"
    LOG.warning("stop: processes of handle (pid %s) started before the update may still run; none is signalled", info["pid"])
    return "unknown"


def stop_run(info, force, now):
    """`Stopped` of one run: `gone` when no owned process lives; else every owned pid gets SIGTERM (SIGKILL with `force`), through its
    pidfd, never the group, and `signalled`; `unknown` (nothing signalled) when ownership cannot be told."""
    token = info.get("run_token")
    if token is None:
        return stop_old(info)
    if launching(info, now):
        return "signalled"          # the wrapper runs nothing without `go` and ends by itself: the stop waits it out
    found = owned(token, launch_start(info), info.get("token_env", TOKEN_ENV))
    try:
        if not found.certain:
            LOG.warning("stop: cannot read the environment of every process: ownership of run %s (pid %s) is unknown", token, info.get("pid"))
            return "unknown"
        if not found.fds:
            return "gone"
        for fd in found.fds:
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL if force else signal.SIGTERM)
            except ProcessLookupError:
                pass
        return "signalled"
    finally:
        found.close()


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


def command_words(command, words, args="", tool_args=()):
    """The argv of `command` (one argument per word) with `words` replaced in each; the argument `{sandbox_args}` is `args`, split,
    and `{tool_args}` is `tool_args` (each word with `{folder}`, `{run_dir}`, `{secrets_file}` replaced as plain text, never formatted)."""
    argv = []
    for word in shlex.split(command):
        if word == "{sandbox_args}":
            argv.extend(shlex.split(args))
        elif word == "{tool_args}":
            argv.extend(tool_args)
        else:
            argv.append(word.format(**words, permission_mode=args, sandbox_args=args))
    return argv


SECRETS_FILE = "browser.secrets"       # `{secrets_file}`: NAME=value lines of the run's `env`, in its home, deleted by `scrub`


def replaced(word, words):
    """`word` with each key of `words` replaced by its value as plain text (the word may hold JSON braces)."""
    for key, value in words.items():
        word = word.replace(key, value)
    return word


def write_secrets(path, env):
    """`path` (mode 0600) with a `NAME=value` line for each of `env`."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as out:
        out.write("".join(f"{name}={value}\n" for name, value in env.items()))


def task_tmpdir(folder):
    """`{"TMPDIR": <folder>/.vataga/tmp}`, the folder made: a task's temporary files live in its worktree and go with it."""
    tmp = Path(folder).resolve() / ".vataga" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    return {"TMPDIR": str(tmp)}


class ProcessAgent:
    def __init__(self, command, session_of, usage_of=lambda lines: None, state=None, models=None, env=None, write_args="", read_args="",
                 writes_code=lambda role: False, context=lambda provider: {}, launch_wait=LAUNCH_WAIT, launch_grace=LAUNCH_GRACE,
                 clock=time.time, stop_grace=STOP_GRACE, tool_args=None):
        """`command`: the command line as settings data. `session_of(lines)`: the session id of the agent's output lines, or
        None. `usage_of(lines)`: the token usage of those lines (the five counts), or None. `models`: the settings' model name -> the CLI's name. `env`: variables (templates) added to the environment.
        `writes_code(role)` picks `write_args` or `read_args`; `context(provider)`: the words the provider's settings add.
        `tool_args(tools)`: the unreplaced argument words of those tools for `{tool_args}` of `command` (None: tools are not supported)."""
        self.tool_args = tool_args
        self.command, self.session_of, self.usage_of = command, session_of, usage_of
        self.models, self.env = models or {}, env or {}
        self.write_args, self.read_args = write_args, read_args
        self.writes_code, self.context = writes_code, context
        self.state = Path(state) if state else STATE
        self.launch_wait, self.launch_grace, self.clock, self.stop_grace = launch_wait, launch_grace, clock, stop_grace
        self.children = {}      # the processes this engine started: reaped on poll, so a finished one is no zombie

    def start(self, role, model, folder, prompt, effort="medium", handle=None, env=None, tools=()):
        provider, _, name = model.partition(":")
        folder = str(Path(folder).resolve())
        words = {"provider": provider, "model": self.models.get(name, name), "folder": folder, "prompt": prompt,
                 "role": role, "effort": effort, **self.context(provider)}
        args = self.write_args if self.writes_code(role) else self.read_args
        handle = handle or uuid.uuid4().hex
        home = self.state / handle
        tools = list(tools)
        if tools and (self.tool_args is None or "{tool_args}" not in shlex.split(self.command)):
            raise AgentError("tools not supported")
        tool_words = [replaced(word, {"{folder}": folder, "{run_dir}": str(home), "{secrets_file}": str(home / SECRETS_FILE)})
                      for word in (self.tool_args(tools) if tools else [])]
        argv = command_words(self.command, words, args, tool_words)
        added = {key: value.format(**words) for key, value in self.env.items()}
        (Path(folder) / RESULT_FILE).unlink(missing_ok=True)    # an old file is no answer to this run
        home.mkdir(parents=True)               # FileExistsError: the handle is used
        if env:
            write_hidden(home, env)            # what the role was given, as hashes: its result is checked against them
        if any(str(home / SECRETS_FILE) in word for word in tool_words):
            write_secrets(home / SECRETS_FILE, env or {})      # before the process; `scrub` deletes it
        info = {"pid": None, "started": None, "folder": folder, "role": role, "model": model,
                **new_launch(self.launch_wait, self.launch_grace, self.clock)}
        write_json(home / "agent.json", info)     # before the process: a start cut off here is a lost agent, not a second one
        if env:
            info["capture"] = True        # recorded with the pid
            process = self.start_captured(home, folder, argv, {**task_tmpdir(folder), **{k: v for k, v in added.items() if v}}, env, info)
        else:
            with (home / "out.jsonl").open("wb") as out, (home / "err.txt").open("wb") as err:
                process = subprocess.Popen(["sh", "-c", command_for(self.launch_wait), "sh", *argv], cwd=folder, stdin=subprocess.DEVNULL,
                                           stdout=out, stderr=err, start_new_session=True,
                                           env={**os.environ, **task_tmpdir(folder), **{k: v for k, v in added.items() if v}, **(env or {}), "AGENT_DIR": str(home),
                                                TOKEN_ENV: info["run_token"]})
        record_started(home, info, process, "agent.json")
        self.children[handle] = process
        return handle

    def start_captured(self, home, folder, argv, added, values, info):
        """The run of an agent with live-check `values`, under the output capture: the values reach it over a pipe it inherits, the
        agent's environment only; the capture is the leader of the run and writes its `exit`."""
        payload = json.dumps({"values": values, "pythonpath": os.environ.get("PYTHONPATH")}).encode()
        if len(payload) > VALUES_MAX:
            raise AgentError("the live check values are too large")
        for name in ("out.jsonl", "err.txt"):
            (home / name).touch()
        read, write = os.pipe()
        try:
            root = str(Path(__file__).resolve().parents[2])       # the capture is found whatever the folder the agent works in
            path = os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH")]))
            command = [sys.executable, "-m", "vataga.engine.capture", "--dir", str(home), "--values-fd", str(read), "--", *argv]
            process = subprocess.Popen(["sh", "-c", capture_command_for(self.launch_wait), "sh", *command], cwd=folder,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       start_new_session=True, pass_fds=[read],
                                       env={**os.environ, **added, "PYTHONPATH": path, "AGENT_DIR": str(home), TOKEN_ENV: info["run_token"]})
            os.write(write, payload)
        finally:
            os.close(read)
            os.close(write)
        return process

    def poll(self, handle):
        home = self.state / handle
        if (home / "result.json").exists() or (home / "exit").exists():
            return FINISHED
        if not (home / "agent.json").exists():
            return UNKNOWN
        info = json.loads((home / "agent.json").read_text())
        child = self.children.get(handle)
        if child is not None:
            child.poll()
        if info.get("pid") is None:        # the engine was cut off between the process and its record: see `launching`
            return RUNNING if launching(info, self.clock()) else FINISHED
        if alive(info):
            return RUNNING
        return self.capture_lost(home, info) if info.get("capture") else FINISHED

    def capture_lost(self, home, info):
        """A capture that ended without `exit` while processes of the run remain: they get SIGTERM, SIGKILL after `daemon.stop_grace` from
        the first, nothing is recorded and the run is running until none is left (then `result` fails it)."""
        found = owned(info["run_token"], launch_start(info))
        try:
            if not found.certain:
                LOG.warning("capture: cannot read the environment of every process: run %s (pid %s) may still run", info["run_token"], info.get("pid"))
                return RUNNING
            if not found.fds:
                return FINISHED
            now, marker = self.clock(), home / "capture_lost"
            if not marker.exists():
                write_json(marker, {"at": now})
            sent = signal.SIGKILL if now - json.loads(marker.read_text())["at"] > self.stop_grace else signal.SIGTERM
            for fd in found.fds:
                try:
                    signal.pidfd_send_signal(fd, sent)
                except ProcessLookupError:
                    pass
            return RUNNING
        finally:
            found.close()

    @staticmethod
    def hide(done, hidden):
        from .settings_view import redact_all
        if not hidden:
            return done
        data = redact_all(done["data"], hidden)
        return {**done, "data": data, "session": redact_all(done["session"], hidden) if isinstance(done.get("session"), str) else done.get("session")}

    SCRUBBED = "scrubbed"

    def pending_scrubs(self):
        """The handles whose folder holds a `hidden.json` and no `scrubbed`."""
        return unscrubbed(self.state)

    def scrub(self, handle, hidden=None):
        """Once no process of the run is left: every file that may hold a live-check value (`out.jsonl`, `err.txt`, `result.json`, the worktree's
        result file) is rewritten with the `hidden` values masked, or deleted when they cannot be verified against `hidden.json` (`hidden`
        None, or no value for a name it lists, or a file that cannot be redacted); then `scrubbed` is written. True when `scrubbed` exists."""
        home = self.state / handle
        if not (home / HIDDEN_FILE).exists():
            return True             # idempotent: the engine scrubs before it reads the result and again after
        try:
            info = json.loads((home / "agent.json").read_text())
        except (OSError, ValueError):
            return False
        if self.poll(handle) == RUNNING:
            return False
        if info.get("pid") is not None and info.get("run_token") and owned_left(info):
            return False
        values = [text for text in (hidden or []) if text]
        verified = bool(values) and hidden_covered(home, values)
        for path in (home / "out.jsonl", home / "err.txt", home / "result.json", Path(info["folder"]) / RESULT_FILE):
            scrub_file(path, values if verified else None)
        (home / SECRETS_FILE).unlink(missing_ok=True)
        (home / self.SCRUBBED).touch()
        return True

    def stop(self, handle, force=False):
        """`gone`, `signalled` or `unknown` (the port, vataga/engine/agent.py); a handle never started has nothing to stop."""
        try:
            info = json.loads((self.state / handle / "agent.json").read_text())
        except (OSError, ValueError):
            return "gone"
        return stop_run(info, force, self.clock())

    def result(self, handle, hidden=()) -> AgentResult:
        """The result; `data` and `session` have every form of every `hidden` value masked before `result.json` is written (and
        again when it is read)."""
        hidden = [text for text in hidden if text]
        home = self.state / handle
        stored = home / "result.json"
        if stored.exists():
            return self.hide(json.loads(stored.read_text()), hidden)
        if self.poll(handle) != FINISHED:
            raise RuntimeError(f"agent {handle} is still running")
        info = json.loads((home / "agent.json").read_text())
        output = (home / "out.jsonl").read_text(errors="replace").splitlines()
        session, usage = self.session_of(output), self.usage_of(output)
        verdict, data = read_verdict(Path(info["folder"]) / RESULT_FILE)
        code = (home / "exit").read_text().strip() if (home / "exit").exists() else None
        if code != "0":
            tail = (home / "err.txt").read_text(errors="replace")[-200:].strip()
            reason = (LOST_CAPTURE if info.get("capture") else "agent was killed or lost") if code is None else f"agent exited with code {code}"
            verdict, data = FAILED, {"reason": reason + (f": {tail}" if tail else "")}
        done = self.hide({"verdict": verdict, "data": data, "session": session, "usage": usage}, hidden)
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
                        context=provider_words, launch_wait=loaded.value("daemon.launch_wait", LAUNCH_WAIT),
                        launch_grace=loaded.value("daemon.launch_grace", LAUNCH_GRACE),
                        stop_grace=loaded.value("daemon.stop_grace", STOP_GRACE),
                        tool_args=lambda wanted: tools.args(loaded, name, wanted))
