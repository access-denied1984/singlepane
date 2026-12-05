"""The engine's HTTP API: two listeners on 127.0.0.1 (the local one for the owner's machine, the public one behind a
tunnel for the Telegram Mini App), served by the daemon.

`route` is the whole request logic and takes no socket, so it is tested directly; `Server` only carries requests to it.
A handler of `ROUTES[(method, path)]` is `handler(server, query, headers, body) -> (status, json-able)`; later tasks fill
the table. Local requests need `Authorization: Bearer <token>` (or `?auth=<token>`) except `/health` and the static page;
the public listener refuses every bearer token (its session auth comes with the Mini App task).
"""
import hmac
import json
import mimetypes
import os
import secrets
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from . import api_json, events, inbox, machine_file, settings
from .journal import Journal

LOCAL, PUBLIC = "local", "public"
WEB = Path(__file__).resolve().parent.parent / "web"
ROUTES = {}             # (method, path) -> handler(server, query, headers, body) -> (status, json-able)
HOST = "127.0.0.1"
ACTIVE = None           # the running Server, set by Server.start and cleared by Server.stop
METHODS = ("GET", "POST", "PUT", "DELETE", "OPTIONS")


def token(loaded):
    """The local bearer token; the file is created (mode 0600) the first time."""
    file = Path(loaded.value("api.token_file")).expanduser()
    file.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return file.read_text().strip()
    with os.fdopen(descriptor, "w") as handle:
        handle.write(secrets.token_urlsafe(32) + "\n")
    return file.read_text().strip()


class Stream:
    """What a handler returns instead of a json-able when the response is an open stream of bytes (Server-Sent Events)."""

    def __init__(self, chunks):
        self.chunks = chunks


def reply(status, body, headers=None):
    return status, {"Content-Type": "application/json", **(headers or {})}, json.dumps(body).encode()


def version():
    try:
        return metadata.version("singlepane")
    except metadata.PackageNotFoundError:
        return "unknown"


def health(server):
    loaded = server.loaded
    telegram = "ok" if loaded.value("telegram.via") in ("bot", "hermes") else "not set up (telegram.via)"
    return reply(200, {"ok": True, "version": version(), "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                       "telegram": telegram})


def get_tasks(server, query, headers, body):
    from . import daemon        # the daemon imports this module
    daemon_ = server.daemon
    rows = daemon.task_rows(server.loaded, daemon_.engines(), daemon_.state)
    return 200, [api_json.task(row) for row in rows]


def get_task(server, query, headers, body):
    from . import daemon
    try:
        repository, number = api_json.parse_ref(query.get("ref", ""))
    except ValueError as error:
        return 400, {"error": str(error)}
    engine = server.daemon.engines().get(repository)
    if engine is None:
        return 404, {"error": f"unknown repository {repository!r}"}
    entries = Journal(repository, number, engine.state).read()
    found = engine.tracker.task(number)
    step = pr = None
    if found.state != "closed":
        step = daemon.step_of(engine, number, entries)
        pull = engine.host.pr_for_branch(engine.git.branch(found))
        pr = pull.url if pull else None
    return 200, api_json.detail(engine, number, entries, step, pr)


def get_inbox(server, query, headers, body):
    state = server.daemon.state
    engines = server.daemon.engines()
    out = []
    for found in inbox.listing(state, engines.get):
        number = found.number
        if number == 0:     # the daemon's own notice: no task to answer
            continue
        repository = found.reference.rpartition("#")[0]
        qid = inbox.qid_of(found.reference, Journal(repository, number, state).read())
        if qid:
            out.append(api_json.item(found, qid))
    return 200, out


def get_queue(server, query, headers, body):
    from . import daemon
    rows = daemon.task_rows(server.loaded, server.daemon.engines(), server.daemon.state)
    return 200, api_json.queue(server.loaded, rows)


def post_answer(server, query, headers, body):
    """`POST /api/answer {qid, option, text?}`: the owner's answer through `inbox.answer_qid` (C5)."""
    try:
        given = json.loads(body or b"{}")
        qid, option, text = given["qid"], given["option"], given.get("text")
        if not (isinstance(qid, str) and isinstance(option, str) and (text is None or isinstance(text, str))):
            raise TypeError
        repository, _ = api_json.parse_ref(qid.rpartition("@")[0])
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"error": "expected {qid, option, text?}"}
    engine = server.daemon.engines().get(repository)
    if engine is None:
        return 404, {"error": f"unknown repository {repository!r}"}
    try:
        inbox.answer_qid(engine, qid, option, text)
    except inbox.BadOption as error:
        return 409, {"error": str(error), "options": error.options}
    except inbox.AnswerError as error:
        return 409, {"error": str(error)}
    return 200, {"ok": True}


def put_queue(server, query, headers, body):
    """`PUT /api/queue {order?, mode?, parallel?}`: the keys go into the machine's engine.toml (one line each, the rest of the
    file stays); the daemon's settings are read again, then `queue` is appended to the event log (C2.1)."""
    queue = settings.SPEC.keys["queue"].keys
    try:
        given = json.loads(body or b"{}")
        if not isinstance(given, dict) or not given or set(given) - {"order", "mode", "parallel"}:
            raise ValueError
        if "mode" in given and given["mode"] not in queue["mode"].enum:
            return 400, {"error": f"mode is one of {', '.join(queue['mode'].enum)}"}
        if "parallel" in given and (type(given["parallel"]) is not int or given["parallel"] < queue["parallel"].minimum):
            return 400, {"error": f"parallel is a whole number of at least {queue['parallel'].minimum}"}
        if "order" in given:
            if not (isinstance(given["order"], list) and all(isinstance(item, str) and item for item in given["order"])):
                raise ValueError
            for item in given["order"]:
                api_json.parse_ref(item)
    except ValueError:
        return 400, {"error": "expected {order?: [ref], mode?: str, parallel?: int} with at least one key"}
    try:
        machine_file.set_values(settings.engine_file(server.daemon.machine_file), given, server.loaded.value("api.edit_retries"))
    except machine_file.Busy:
        return 409, {"error": "settings file busy"}
    server.daemon.reload(force=True)
    status, found = get_queue(server, query, headers, b"")
    server.events.append("queue", {"queue": found})       # after the write is committed (fsync + replace)
    return status, found


ROUTES.update({("PUT", "/api/queue"): put_queue, ("POST", "/api/answer"): post_answer, ("GET", "/api/tasks"): get_tasks, ("GET", "/api/task"): get_task, ("GET", "/api/inbox"): get_inbox,
               ("GET", "/api/queue"): get_queue})


def static(path):
    name = "index.html" if path == "/" else path.lstrip("/")
    file = (WEB / name).resolve()
    if not file.is_relative_to(WEB.resolve()) or not file.is_file():
        return reply(404, {"error": "not found"})
    kind = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
    return 200, {"Content-Type": f"{kind}; charset=utf-8" if kind.startswith("text/") else kind}, file.read_bytes()


def bearer(headers, query):
    """The token the request carries: the Bearer header, else `auth=`; None when it has none."""
    value = headers.get("authorization", "")
    if value.startswith("Bearer "):
        return value[len("Bearer "):].strip()
    return query.get("auth")


def route(listener, method, path, query, headers, body):
    """One request -> (status, headers, body). `headers` have lower-case names. Served by the running `Server`."""
    server = ACTIVE
    if server is None:
        return reply(503, {"error": "api server not running"})
    if listener == LOCAL:
        port = server.local_port
        if headers.get("host") not in (f"{HOST}:{port}", f"localhost:{port}"):
            return reply(421, {"error": "misdirected request"})
        origin = headers.get("origin")
        if origin is not None and origin not in (f"http://{HOST}:{port}", f"http://localhost:{port}"):
            return reply(403, {"error": "forbidden"})
    if method == "GET" and path == "/health":
        return health(server)
    if listener == PUBLIC:
        return reply(403, {"error": "forbidden"})
    if method == "GET" and not path.startswith("/api/"):
        return static(path)
    given = bearer(headers, query)
    if given is None:
        return reply(401, {"error": "unauthorized"})
    if not hmac.compare_digest(given.encode(), server.token.encode()):
        return reply(401, {"error": "unauthorized"})
    handler = ROUTES.get((method, path))
    if handler is None:
        return reply(404, {"error": "not found"})
    status, found = handler(server, query, headers, body)
    if isinstance(found, Stream):
        return status, {"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"}, found.chunks
    return reply(status, found)


def events_stream(server, query, headers, body):
    """`GET /api/events`: the event log as Server-Sent Events, from `Last-Event-ID` on (C2.1)."""
    given = headers.get("last-event-id")
    if given is None:
        last = None
    else:
        try:
            last = int(given)
        except ValueError:
            last = -1               # not an id of ours: the page starts over
    chunks = events.stream(server.events, last, keepalive=server.loaded.value("api.keepalive"),
                           interval=server.loaded.value("api.watch_interval"), clock=time.monotonic,
                           closing=server.closing.is_set)
    return 200, Stream(chunks)


ROUTES[("GET", "/api/events")] = events_stream


class Server:
    def __init__(self, daemon, loaded, *, ports=None, log=None):
        self.daemon, self.start_loaded = daemon, loaded
        self.events = log or events.Log(getattr(daemon, "state", None), loaded.value("api.events_keep"))
        self.closing = threading.Event()        # set by stop: open event streams end
        self.ports = ports if ports is not None else (loaded.value("api.port"), loaded.value("api.public_port"))
        self.token = None
        self.listeners = {}
        self.threads = []

    @property
    def loaded(self):
        """The daemon's current settings (they change when a file does); the ones given at construction without a daemon."""
        return getattr(self.daemon, "loaded", self.start_loaded)

    @property
    def local_port(self):
        return self.listeners[LOCAL].server_address[1]

    @property
    def public_port(self):
        return self.listeners[PUBLIC].server_address[1]

    def handler(self, listener):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                parts = urlsplit(self.path)
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(size) if size else b""
                headers = {name.lower(): value for name, value in self.headers.items()}
                try:
                    status, out, content = route(listener, self.command, parts.path, dict(parse_qsl(parts.query)), headers, body)
                except Exception as error:      # a failing handler must not drop the connection
                    status, out, content = reply(500, {"error": f"internal error: {error}"})
                self.send_response(status)
                streaming = not isinstance(content, bytes)
                for name, value in (out if streaming else {**out, "Content-Length": str(len(content))}).items():
                    self.send_header(name, value)
                self.end_headers()
                if not streaming:
                    self.wfile.write(content)
                    return
                self.close_connection = True
                try:
                    for chunk in content:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except OSError:             # the page went away
                    pass
                finally:
                    content.close()

            do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = handle_request

            def log_message(self, *args):
                pass

        return Handler

    def start(self):
        global ACTIVE
        self.token = token(self.loaded)
        try:
            for listener, port in zip((LOCAL, PUBLIC), self.ports):
                found = ThreadingHTTPServer((HOST, port), self.handler(listener))
                found.daemon_threads = True
                self.listeners[listener] = found
        except OSError:
            for found in self.listeners.values():
                found.server_close()
            self.listeners = {}
            raise
        for found in self.listeners.values():
            thread = threading.Thread(target=found.serve_forever, daemon=True, name="api")
            thread.start()
            self.threads.append(thread)
        ACTIVE = self

    def stop(self):
        global ACTIVE
        self.closing.set()
        if ACTIVE is self:
            ACTIVE = None
        for found in self.listeners.values():
            found.shutdown()
            found.server_close()
        for thread in self.threads:
            thread.join()
        self.listeners, self.threads = {}, []
