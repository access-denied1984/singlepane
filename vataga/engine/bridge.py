"""Adapters in any language: a program the engine starts (`[adapters.<name>]`) and speaks JSON lines with (docs/adapters/protocol.md).

One `Process` per (adapter, repository): the engine writes `{"jsonrpc": "2.0", "id": n, "method": "<port>.<method>", "params": {...}}` and
reads the line with the same id back. Calls are serialized by a lock. Anything but that line (not JSON, longer than `max_line`, another id,
the end of its output, no answer within `timeout`) kills the process and fails the call as `transient`; the next call starts a new one
after `restart_wait`. What the process writes to stderr goes to the log, redacted and cut. Every answer is checked against
`docs/adapters/schema/methods.json` before it becomes a port value; each port raises the exceptions its callers catch (`RAISES`).
"""
import json
import os
import queue
import subprocess
import threading
import time
from functools import lru_cache
from pathlib import Path

from ..ports.tracker import TrackerError
from . import agents, guard, settings
from .ports import (Comment, Epic, IncompleteRead, Mention, NotifyError, Pr, PushRefused, QueueEntry, RemoteMoved, StaleHead, Task, Thread,
                    host_methods)
from .settings_view import redact, secrets

LOG = print                     # where the process's stderr lines and the bridge's notes go (the daemon sets its own)
PROTOCOL = 1
KINDS = ("not_found", "incomplete", "stale_head", "remote_moved", "refused", "unsupported", "transient", "other")
SCHEMA_DIR = Path(__file__).resolve().parents[2] / "docs" / "adapters" / "schema"
EVENTS = ("changed", "tap")     # the methods a process may send without an id (C4)
MASK = "***"


class AdapterError(Exception):
    """What an adapter (or the bridge speaking to it) failed with: `kind` is one of `KINDS`, `adapter` its name."""

    def __init__(self, message, kind="other", adapter=""):
        super().__init__(message)
        self.kind, self.adapter = kind, adapter


class HostError(Exception):
    """A code host adapter failed in a way no other exception of the port names."""


RAISES = {      # port -> kind -> the exception its callers catch
    "tracker": {**{kind: TrackerError for kind in KINDS}, "incomplete": IncompleteRead},
    "host": {**{kind: HostError for kind in KINDS}, "stale_head": StaleHead, "remote_moved": RemoteMoved, "refused": PushRefused,
             "incomplete": IncompleteRead},
    "notify": {kind: NotifyError for kind in KINDS},
}


# ---- the contracts

@lru_cache(maxsize=None)
def contracts():
    """`(values, methods)`: the value schemas and the methods of the three ports, from `docs/adapters/schema`."""
    return (json.loads((SCHEMA_DIR / "values.json").read_text()), json.loads((SCHEMA_DIR / "methods.json").read_text()))


TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _is(kind, value):
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, TYPES[kind])


def validate(schema, value, path="result"):
    """Why `value` does not fit `schema` (naming its path), or None. The subset used: `type`, `required`, `properties`, `items`, `enum`,
    `nullable`, `additionalProperties`, and `$ref` to `values.json#/<Name>`."""
    if "$ref" in schema:
        schema = {**contracts()[0][schema["$ref"].rpartition("/")[2]], **{k: v for k, v in schema.items() if k != "$ref"}}
    if value is None and schema.get("nullable"):
        return None
    kind = schema.get("type")
    if kind and not _is(kind, value):
        return f"{path}: expected {kind}, got {json.dumps(value)[:40]}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: {json.dumps(value)[:40]} is not one of {', '.join(map(str, schema['enum']))}"
    if isinstance(value, dict):
        for name in schema.get("required", ()):
            if name not in value:
                return f"{path}.{name}: missing"
        for name, item in value.items():
            if name in schema.get("properties", {}):
                found = validate(schema["properties"][name], item, f"{path}.{name}")
                if found:
                    return found
            elif schema.get("additionalProperties") is False:
                return f"{path}.{name}: not expected"
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            found = validate(schema["items"], item, f"{path}[{index}]")
            if found:
                return found
    return None


# ---- the settings of an adapter

def command_of(loaded, name):
    """`adapters.<name>.command`; a word that starts with `~` is expanded as a path."""
    return [str(Path(word).expanduser()) if word.startswith("~") else word for word in loaded.value(f"adapters.{name}.command", [])]


def config_of(loaded, name):
    """What the process is started with: its command, env references, `settings` and knobs (the shipped ones under the adapter's own)."""
    config = {key: loaded.value(f"adapters.{name}.{key}", loaded.value(f"adapter_defaults.{key}"))
              for key in ("timeout", "restart_wait", "max_line", "log_line")}
    return {**config, "command": command_of(loaded, name), "env": loaded.table(f"adapters.{name}.env"),
            "settings": loaded.value(f"adapters.{name}.settings", {})}


def ports_of(loaded, name, repository):
    """The ports the settings give to adapter `name` for `repository` (None: the machine's): `tracker` and `host` when the repository's
    `tracker` / `code_host` is `process:<name>`, `notify` when no repository is named and `telegram.via` is."""
    wanted = f"process:{name}"
    if repository is None:
        return ("notify",) if loaded.value("telegram.via") == wanted else ()
    return tuple(port for port, key in (("tracker", "tracker"), ("host", "code_host")) if loaded.repository_value(repository, key) == wanted)


def _file_secrets(table):
    """The stripped content of every file a `*_file` key of `table` (nested) names and that can be read."""
    found = set()
    for key, value in table.items():
        if isinstance(value, dict):
            found |= _file_secrets(value)
        elif key.endswith("_file") and isinstance(value, str) and value:
            try:
                found.add(Path(value).expanduser().read_text().strip())
            except (OSError, UnicodeDecodeError):
                pass
    return found


# ---- the process

class Process:
    """One adapter program for one repository (or the machine, for notifications). `call` is serialized; nothing blocks longer than `timeout`
    (and `restart_wait` once after a failure)."""

    def __init__(self, loaded, name, repository):
        self.name, self.repository, self.loaded = name, repository, loaded
        self.ports = ports_of(loaded, name, repository)
        self.config = config_of(loaded, name)
        self.folder = loaded.files[settings.MACHINE].parent
        table = settings.repository_table(loaded, repository) if repository else {}
        self.hello = {"protocol": PROTOCOL, "ports": list(self.ports), "repository": repository, "settings": self.config["settings"],
                      "repository_settings": table}
        self.hidden = {text for text in secrets([loaded]) | _file_secrets(self.config["settings"]) | _file_secrets(table) if text}
        self.methods = {}
        self.events = queue.SimpleQueue()       # `(method, params)` the process sent without an id; the daemon drains it (C4)
        self.handlers = {}                      # event method -> a function taking its params: an event it handles is not queued (a notifier's taps)
        self.event_lock = threading.Lock()
        self.lock = threading.Lock()
        self.proc, self.inbox, self.ids, self.killed = None, None, 0, None
        self.fired = False

    # what is said

    def scrub(self, text, limit=None):
        """`text` with a credential masked (`***`), and cut at `limit` characters when given."""
        text = redact(str(text), self.hidden)
        return text if limit is None else text[:limit]

    def note(self, text, where="stderr"):
        LOG(f"adapter {self.name} {where}: {self.scrub(text, self.config['log_line'])}")

    def error(self, port, error):
        """The exception `port` raises for `error` (an `AdapterError`): its class from `RAISES`, the kind and adapter set."""
        raised = RAISES[port][error.kind if error.kind in KINDS else "other"](self.scrub(error))
        raised.kind, raised.adapter = error.kind, self.name
        return raised

    # the program

    def pid(self):
        return self.proc.pid if self.proc is not None and self.proc.poll() is None else None

    def _env(self):
        found = {}
        for key, value in self.config["env"].items():
            kind = agents.EXTERNAL.fullmatch(value)
            if kind is None:
                found[key] = value
                continue
            where, source = kind.groups()
            path = f"adapters.{self.name}.env.{key}"
            try:
                if where == "env":
                    if source not in os.environ:
                        raise AdapterError(f"{path}: the environment variable {source} is not set", "other", self.name)
                    found[key] = os.environ[source]
                else:
                    found[key] = Path(source).expanduser().read_text().strip()
            except (OSError, UnicodeDecodeError) as error:
                raise AdapterError(f"{path}: cannot read {source}: {error.__class__.__name__}", "other", self.name) from None
            if found[key]:
                self.hidden.add(found[key])
        return found

    def _start(self):
        if self.killed is not None and (wait := self.killed + self.config["restart_wait"] - time.monotonic()) > 0:
            time.sleep(wait)
        env = os.environ | self._env()
        command = self.config["command"]
        try:
            proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                    cwd=self.folder if self.folder.is_dir() else None)
        except OSError as error:
            self.killed = time.monotonic()
            raise AdapterError(f"cannot start {command[0] if command else 'the adapter'}: {error.strerror or error.__class__.__name__}",
                               "transient", self.name) from None
        self.proc, self.inbox, self.fired = proc, queue.Queue(), False
        for target in (self._read_out, self._read_err):
            threading.Thread(target=target, args=(proc, self.inbox), daemon=True).start()

    def _read_out(self, proc, inbox):
        limit = self.config["max_line"]
        while True:
            raw = proc.stdout.readline(limit + 1)
            if not raw:
                inbox.put(("eof", None))
                return
            if not raw.endswith(b"\n") and len(raw) > limit:
                inbox.put(("big", raw[:limit].decode("utf-8", "replace")))
                return
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except ValueError:
                message = None
            if isinstance(message, dict) and "id" not in message and message.get("method") in EVENTS:
                self.event(message["method"], message.get("params") or {})
            elif isinstance(message, dict) and "id" in message:
                inbox.put(("line", message))
            else:
                inbox.put(("bad", text))

    def event(self, method, params):
        """An event of the process: given to the handler of its method when there is one, else kept for the daemon."""
        with self.event_lock:
            handler = self.handlers.get(method)
            if handler is None:
                self.events.put((method, params))
                return
        try:
            handler(params)
        except Exception as error:      # an event must not end the reader of the process
            self.note(f"the {method} event failed: {error.__class__.__name__}: {error}", "event")

    def handle(self, method, handler):
        """Give `method` events to `handler` from now on, those kept so far included."""
        with self.event_lock:
            self.handlers[method] = handler
            kept = []
            while not self.events.empty():
                kept.append(self.events.get())
        for found, params in kept:
            if found == method:
                self.event(found, params)
            else:
                self.events.put((found, params))

    def take(self, method):
        """The params of the kept events of `method`, oldest first."""
        found, rest = [], []
        with self.event_lock:
            while not self.events.empty():
                (found if (item := self.events.get())[0] == method else rest).append(item)
            for item in rest:
                self.events.put(item)
        return [params for _, params in found]

    def _read_err(self, proc, inbox):
        for raw in proc.stderr:
            text = raw.decode("utf-8", "replace").rstrip("\r\n")
            if text:
                self.note(text)

    def _kill(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        self.killed = time.monotonic()
        proc.kill()
        proc.wait()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass

    def _watchdog(self, proc):
        self.fired = True
        try:
            proc.kill()
        except OSError:
            pass

    def _request(self, method, params):
        """One request and its answer's `result`; the process is killed when it does not answer as the protocol says (`transient`)."""
        proc, inbox, timeout = self.proc, self.inbox, self.config["timeout"]
        self.ids += 1
        line = json.dumps({"jsonrpc": "2.0", "id": self.ids, "method": method, "params": params}) + "\n"
        watchdog = threading.Timer(timeout, self._watchdog, (proc,))     # a write that blocks on a full pipe ends with the kill too
        watchdog.daemon = True
        watchdog.start()
        try:
            try:
                proc.stdin.write(line.encode())
                proc.stdin.flush()
            except (OSError, ValueError):
                pass        # the process is gone: its end of output says so below
            while True:
                try:
                    kind, value = inbox.get(timeout=timeout)
                except queue.Empty:
                    kind, value = "timeout", None
                if kind == "eof" and not self.fired:
                    why = "ended its output"
                elif kind in ("eof", "timeout"):
                    why = f"did not answer {method} within {timeout} s"
                elif kind == "big":
                    why = f"wrote a line longer than {self.config['max_line']} bytes: {self.scrub(value, self.config['log_line'])}"
                elif kind == "bad":
                    why = f"wrote a line that is not an answer: {self.scrub(value, self.config['log_line'])}"
                elif value.get("id") != self.ids:
                    why = f"answered with the id {json.dumps(value.get('id'))[:20]} to {self.ids}"
                else:
                    break
                if kind in ("big", "bad"):
                    self.note(value, "stdout")       # what it wrote, redacted and cut: the log is where a stray print is found
                self._kill()
                raise AdapterError(f"the adapter {self.name} {why}", "transient", self.name)
        finally:
            watchdog.cancel()
        if isinstance(value.get("error"), dict):
            error = value["error"]
            data = error.get("data") if isinstance(error.get("data"), dict) else {}
            raise AdapterError(f"{method}: {error.get('message', 'failed')}", data.get("kind") if data.get("kind") in KINDS else "other", self.name)
        if "result" not in value:
            self._kill()
            raise AdapterError(f"the adapter {self.name} answered {method} with neither result nor error", "transient", self.name)
        return value["result"]

    def _ensure(self):
        """A running process that has said `hello`; started (and asked) when there is none."""
        if self.proc is not None and self.proc.poll() is None:
            return
        self._kill()
        self._start()
        try:
            answer = self._request("hello", self.hello)
            problem = validate({"type": "object", "required": ["protocol", "methods"],
                                "properties": {"protocol": {"type": "integer"}, "methods": {"type": "object"}}}, answer, "hello")
            if problem is None and answer["protocol"] != PROTOCOL:
                problem = f"hello: the adapter speaks protocol {answer['protocol']}, the engine {PROTOCOL}"
            wanted = contracts()[1]
            for port in self.ports:
                listed = answer["methods"].get(port) if problem is None else None
                missing = [method for method in wanted[port] if method not in (listed or [])]
                if problem is None and missing and port != "host":      # a host says what it can do (`supports`); the settings check holds the rest to it
                    problem = f"hello: the adapter lacks the {port} methods {', '.join(missing)}"
            if problem:
                raise AdapterError(f"the adapter {self.name}: {problem}", "other", self.name)
        except AdapterError:
            self._kill()
            raise
        self.methods = answer["methods"]

    def start(self):
        """Start the process and say `hello` now (`AdapterError` when it fails or does not keep the contract)."""
        with self.lock:
            self._ensure()

    def call(self, port, method, params):
        """`method` of `port` with the named `params`; the answer checked against the contract. Raises what `RAISES[port]` names."""
        with self.lock:
            try:
                self._ensure()
                result = self._request(f"{port}.{method}", params)
            except AdapterError as error:
                raise self.error(port, error) from None
            problem = validate(contracts()[1][port][method]["result"], result, "result")
            if problem:
                raise self.error(port, AdapterError(f"{method}: {problem}", "other", self.name))
            return result

    def fail(self, port, message, kind="other"):
        """The exception of `port` for an answer that passed the schema and still cannot be used."""
        return self.error(port, AdapterError(message, kind, self.name))

    def stop(self):
        with self.lock:
            self._kill()


# ---- one process per (adapter, repository)

_LOCK = threading.Lock()        # guards the two dicts only; nothing slow is done holding it
_PROCESSES = {}         # (name, repository) -> (Process, what it was made from); a process whose start failed stays: it keeps the restart clock
_KEYLOCKS = {}          # (name, repository) -> the lock that serializes making and greeting that one process


def process_for(loaded, name, repository):
    """The process of adapter `name` for `repository` (None: the machine's); started and greeted when it is not running, or the settings it
    was made from changed. A start that fails is raised (`AdapterError`); the process is kept, so the next start waits `restart_wait`."""
    key = (name, repository)
    ports, config = ports_of(loaded, name, repository), config_of(loaded, name)
    made = (config, ports, settings.repository_table(loaded, repository) if repository else {})
    with _LOCK:
        keylock = _KEYLOCKS.setdefault(key, threading.Lock())
    with keylock:
        with _LOCK:
            found = _PROCESSES.get(key)
        if found is not None and found[1] != made:
            found[0].stop()
            with _LOCK:
                _PROCESSES.pop(key, None)
            found = None
        if found is None:
            process = Process(loaded, name, repository)
            with _LOCK:
                _PROCESSES[key] = (process, made)
        else:
            process = found[0]
        if process.pid() is None:
            process.start()
        return process


def take_changes():
    """`[(process, params)]` of every `changed` event the processes sent since the last call (the daemon's tick reads them)."""
    with _LOCK:
        found = [found[0] for found in _PROCESSES.values()]
    return [(process, params) for process in found for params in process.take("changed")]


def _stop(processes):
    for process in processes:
        process.stop()


def stop_changed(loaded):
    """After a settings reload: stop the processes whose `[adapters.<name>]` (or the shipped knobs) is not what they were started with."""
    with _LOCK:
        gone = [(key, found[0]) for key, found in _PROCESSES.items()
                if not loaded.value(f"adapters.{key[0]}.command") or config_of(loaded, key[0]) != found[1][0]]
        for key, _ in gone:
            del _PROCESSES[key]
    _stop(process for _, process in gone)


def stop_all():
    with _LOCK:
        gone = [found[0] for found in _PROCESSES.values()]
        _PROCESSES.clear()
    _stop(gone)


# ---- the tracker port

def _task(found):
    return Task(found["number"], found["title"], found["state"], found["status"], found.get("url", ""), found.get("body", ""), found.get("updated", ""),
                tuple(found.get("labels", ())), found.get("created", ""),
                found.get("open_blockers"), found.get("blockers_total"), found.get("subtasks"))


def _epic(found):
    return Epic(found["id"], found["title"], found["state"], found["status"], found.get("url", ""), found.get("body", ""), found.get("updated", ""),
                tuple(found.get("labels", ())))


def _entry(found):
    one = found.get("task") if found["kind"] == "task" else found.get("epic")
    if one is None:
        raise ValueError(f"a {found['kind']} entry has no {found['kind']}")
    return QueueEntry("task", task=_task(one)) if found["kind"] == "task" else QueueEntry("epic", epic=_epic(one))


class TrackerProxy:
    """The `ports.Tracker` of a repository whose `tracker` is `process:<name>`."""

    def __init__(self, process, statuses):
        self.process = process
        self.statuses = statuses        # {event: the tracker's status}; the guard reads it

    def _call(self, method, decode=None, **params):
        result = self.process.call("tracker", method, params)
        try:
            return result if decode is None else decode(result)
        except (KeyError, TypeError, ValueError) as error:
            raise self.process.fail("tracker", f"{method}: the answer cannot be used: {error}") from None

    def _status(self, event):
        if event not in self.statuses:
            raise TrackerError(f"engine: no status for the event {event!r}: set repositories.<name>.statuses.{event}")
        return self.statuses[event]

    def task(self, number):
        return self._call("task", _task, number=number)

    def queue(self):
        return self._call("queue", lambda found: [_entry(one) for one in found])

    def set_status(self, number, event):
        return self._call("set_status", number=number, event=event, status=self._status(event))

    def blockers(self, number):
        return self._call("blockers", number=number)

    def add_blocker(self, number, blocker):
        return self._call("add_blocker", number=number, blocker=blocker)

    def blocking(self, number):
        return self._call("blocking", number=number)

    def close(self, number, reason):
        return self._call("close", number=number, reason=reason)

    def closing_reference(self, number):
        return self._call("closing_reference", number=number)

    def epic(self, id):
        return self._call("epic", _epic, id=id)

    def epic_tasks(self, id):
        return self._call("epic_tasks", id=id)

    def epic_members(self, id):
        return self._call("epic_members", lambda found: [_task(one) for one in found], id=id)

    def epic_of(self, number):
        return self._call("epic_of", number=number)

    def set_epic_status(self, id, event):
        return self._call("set_epic_status", id=id, event=event, status=self._status(event))

    def close_epic(self, id, reason):
        return self._call("close_epic", id=id, reason=reason)

    def split(self, number, tasks):
        return self._call("split", number=number, tasks=[{"title": one["title"], "body": one.get("body", "")} for one in tasks])

    def create_task(self, title, body, labels=()):
        return self._call("create_task", title=title, body=body, **({"labels": list(labels)} if labels else {}))

    def attach(self, parent, child):
        return self._call("attach", parent=parent, child=child)

    def mentions(self, me, since):
        return self._call("mentions", lambda found: [Mention(**{key: one[key] for key in Mention.__dataclass_fields__}) for one in found], me=me, since=since)

    def mention(self, id):
        return self._call("mention", lambda one: None if one is None else Mention(**{key: one[key] for key in Mention.__dataclass_fields__}), id=id)

    def find_marked(self, marker):
        return self._call("find_marked", marker=marker)

    def open_labelled(self, label):
        return self._call("open_labelled", lambda found: [_task(one) for one in found], label=label)

    def comment(self, number, text):
        return self._call("comment", number=number, text=text)


def statuses_of(loaded, repository):
    """`{event: status}` of `[repositories.<name>.statuses]`."""
    prefix = f"repositories.{repository}.statuses."
    return {path[len(prefix):]: value for path, (value, _) in loaded.values.items() if path.startswith(prefix)}


def connect_tracker(loaded, name, repository):
    """The tracker of `repository` over adapter `name`."""
    return TrackerProxy(process_for(loaded, name, repository), statuses_of(loaded, repository))


# ---- the host port

def _pr(found):
    return Pr(**{key: (tuple(value) if key == "requested" else value) for key, value in found.items() if key in Pr.__dataclass_fields__})


def _thread(found):
    return Thread(found["id"], found["path"], found["line"], found["resolved"], tuple(Comment(**{key: one[key] for key in Comment.__dataclass_fields__})
                                                                                          for one in found["comments"]))


class HostProxy:
    """The `ports.CodeHost` of a repository whose `code_host` is `process:<name>`. What the adapter did not list at `hello` is not called:
    it raises `unsupported` (the step asks the owner) and `supports()` leaves it out."""

    def __init__(self, process):
        self.process = process

    def supports(self):
        return frozenset(self.process.methods.get("host", ())) & frozenset(host_methods())

    def _call(self, method, decode=None, **params):
        if method not in self.supports():
            raise self.process.fail("host", f"{method}: the adapter {self.process.name} does not support it", "unsupported")
        result = self.process.call("host", method, params)
        try:
            return result if decode is None else decode(result)
        except (KeyError, TypeError, ValueError) as error:
            raise self.process.fail("host", f"{method}: the answer cannot be used: {error}") from None

    def pr_for_branch(self, branch):
        return self._call("pr_for_branch", lambda found: None if found is None else _pr(found), branch=branch)

    def open_pr(self, branch, base, title, body):
        return self._call("open_pr", _pr, branch=branch, base=base, title=title, body=body)

    def edit_pr(self, pr, body):
        return self._call("edit_pr", pr=pr, body=body)

    def merge(self, pr, head):
        return self._call("merge", pr=pr, head=head)

    def retarget(self, pr, base):
        return self._call("retarget", pr=pr, base=base)

    def checks(self, head):
        return self._call("checks", head=head)

    def branch_head(self, branch):
        return self._call("branch_head", branch=branch)

    def default_branch(self):
        return self._call("default_branch")

    def me(self):
        return self._call("me")

    def pr(self, number):
        return self._call("pr", _pr, number=number)

    def open_prs(self):
        return self._call("open_prs", lambda found: [_pr(one) for one in found])

    def threads(self, pr):
        return self._call("threads", lambda found: [_thread(one) for one in found], pr=pr)

    def reviews_by(self, pr, me):
        return self._call("reviews_by", pr=pr, me=me)

    def post_review(self, pr, head, draft, marker):
        return self._call("post_review", pr=pr, head=head, draft=draft, marker=marker)

    def reply(self, pr, thread_id, body, marker):
        return self._call("reply", pr=pr, thread_id=thread_id, body=body, marker=marker)

    def resolve(self, pr, thread_id):
        return self._call("resolve", pr=pr, thread_id=thread_id)

    def first_parents(self, sha, count):
        return self._call("first_parents", sha=sha, count=count)


def connect_host(loaded, name, repository):
    """The code host of `repository` over adapter `name`."""
    return HostProxy(process_for(loaded, name, repository))


# ---- the notify port

class NotifyProxy:
    """The `ports.Notify` of `telegram.via = "process:<name>"`. A tap is an event of the process: `answer(qid, option, user)` gets it when `user`
    is one of `telegram.owners`. Every item is checked against the forbidden words before it leaves (an external program may publish anywhere)."""

    def __init__(self, process, answer=None, guard_=None):
        self.process, self.answer, self.guard = process, answer, guard_ or guard.Guard()
        process.handle("tap", self.tapped)

    def tapped(self, params):
        qid, option, user = params.get("qid"), params.get("option"), params.get("user")
        if not isinstance(qid, str) or not isinstance(option, str) or isinstance(user, bool) or not isinstance(user, int):
            self.process.note(f"a tap is refused: it is not {{qid, option, user}}: {json.dumps(params)[:200]}", "tap")
        elif user not in (self.process.loaded.value("telegram.owners", []) or []):
            self.process.note(f"a tap of user {user} is refused: not one of telegram.owners", "tap")
        elif self.answer is not None:
            self.answer(qid, option, user)

    def send(self, item, open_url):
        asked = item.get("question") if isinstance(item.get("question"), dict) else {}
        texts = [item.get(key) for key in ("title", "question", "text")] + list(item.get("options") or []) + [asked.get("text")] + [
            text for option in asked.get("options") or [] for text in (option.get("label"), option.get("detail"))] + [item.get("reason")] + [
            choice.get(key) for choice in item.get("choices") or [] for key in ("label", "detail", "text")]
        try:
            self.guard.check("a notification", *(text for text in texts if isinstance(text, str)))
        except guard.Forbidden as error:
            self.process.note(f"{item.get('qid', '?')} is not sent: {error}", "notify")
            return []
        return self.process.call("notify", "send", {"item": item, "open_url": open_url})

    def taps(self, timeout):
        return []       # the adapter's taps are events, answered as they come

    def close(self, qid, sent, text):
        self.process.call("notify", "close", {"qid": qid, "sent": sent, "text": text})
