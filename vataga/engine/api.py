"""The engine's HTTP API: two listeners on 127.0.0.1 (the local one for the owner's machine, the public one behind a
tunnel for the Telegram Mini App), served by the daemon.

`route` is the whole request logic and takes no socket, so it is tested directly; `Server` only carries requests to it.
A handler of `ROUTES[(method, path)]` is `handler(server, query, headers, body) -> (status, json-able)`; later tasks fill
the table. Local requests need `Authorization: Bearer <token>` (or `?auth=<token>`) except `/health` and the static page;
the public listener refuses every bearer token and takes a session instead: `POST /api/session` trades the Mini App's
signed initData (telegram_auth.py) for one, and every other public request carries it. CORS is answered there for `web.origin` only.
"""
from .. import shipped
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import threading
import logging
import time
import tomllib
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from . import api_json, chat, events, inbox, journal, look as look_files, machine_file, notify, providers, refs, report, run, settings, settings_view, take, telegram_auth, webhooks
from .adapters import github
from .fleet import store
from .journal import Journal

LOCAL, PUBLIC, HUB = "local", "public", "hub"
WEB = Path(__file__).resolve().parent.parent / "web"
ROUTES = {}             # (method, path) -> handler(server, query, headers, body) -> (status, json-able)
HOST = "127.0.0.1"
ACTIVE = None           # the running Server, set by Server.start and cleared by Server.stop
CREATED = ".created"    # `<machine folder>/roles/.created`: one line `<file name> <sha256>` per copy of an instruction this feature wrote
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


class Sessions:
    """The public listener's sessions, in memory only: a daemon restart ends them and the page posts its initData again."""

    def __init__(self, clock=time.time):
        self.clock, self.found, self.lock = clock, {}, threading.Lock()

    def open(self, user, ttl):
        """A new session of `user`: (its id, when it expires in epoch seconds)."""
        now = self.clock()
        session, expires = secrets.token_urlsafe(32), now + ttl
        with self.lock:
            self.found = {key: value for key, value in self.found.items() if value[1] > now}
            self.found[session] = (user, expires)
        return session, expires

    def user(self, session):
        """The user of a live session, else None."""
        with self.lock:
            user, expires = self.found.get(session, (None, 0))
        return user if expires > self.clock() else None


class Stream:
    """What a handler returns instead of a json-able when the response is an open stream of bytes (Server-Sent Events)."""

    def __init__(self, chunks):
        self.chunks = chunks


def reply(status, body, headers=None):
    return status, {"Content-Type": "application/json", **(headers or {})}, json.dumps(body).encode()


def version():
    try:
        return metadata.version("vataga")
    except metadata.PackageNotFoundError:
        return "unknown"


def health(server):
    loaded = server.loaded
    telegram = notify.status(loaded)
    return reply(200, {"ok": True, "version": version(), "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                       "telegram": telegram, "github": (getattr(server.daemon, "stats", None) or github.STATS).report(), "list_refresh": loaded.value("api.list_refresh")})


class UnknownRepository(LookupError):
    pass


def locate(server, text):
    """`(engine, Ref)` of a reference as sent (URL-encoded or not), read with the settings of its repository's engine;
    ValueError when it is no reference, `UnknownRepository` when no served repository has it."""
    text = text if "#" in text else unquote(text)
    repository = text.rpartition("#")[0]
    if not repository:
        raise ValueError(f"{text!r} is not <repository>#<reference>")
    engine = server.daemon.engines().get(repository)
    if engine is None:
        raise UnknownRepository(f"unknown repository {repository!r}")
    return engine, api_json.parse_ref(engine.loaded, text)


def get_tasks(server, query, headers, body):
    """`GET /api/tasks`; `?view=page`: the rows as the page lists them, a long last output cut to `web.row_output_chars`."""
    found = [api_json.task(row) for row in listed_rows(server)]
    if query.get("view") == "page":
        limit = server.loaded.value("web.row_output_chars")
        for row in found:
            if len(row["last_output"] or "") > limit:
                row["last_output"] = row["last_output"][:limit - 1] + "…"
    return 200, found


def listed_rows(server):
    """The rows of the Tasks screen: the tasks in work and queued, then those delivered this week, each with its epic and place in it."""
    from . import daemon
    daemon_ = server.daemon
    facts = daemon_.facts()
    rows = daemon.task_rows(server.loaded, daemon_.engines(), daemon_.state, facts)
    shown = {row.reference for row in rows}
    rows += [row for row in daemon.done_rows(server.loaded, daemon_.state, facts, daemon.week_start()) if row.reference not in shown]
    return daemon.placed(rows, getattr(daemon_, "epics", {}), daemon_.epics_stored() if hasattr(daemon_, "epics_stored") else {})


def get_task(server, query, headers, body):
    from . import daemon
    try:
        engine, ref = locate(server, query.get("ref", ""))
    except UnknownRepository as error:
        return 404, {"error": str(error)}
    except ValueError as error:
        return 400, {"error": str(error)}
    entries = inbox.journal_of(engine, ref).read()
    facts = run.read(engine, ref, entries)
    step = pr = None
    if not facts.closed:
        step = daemon.step_of(engine, ref, entries, facts)
        branch = run.works_on_of(engine, ref).branch(engine, facts)
        pull = run.pr_of(engine, ref, branch)
        pr = pull.url if pull else None
    row = next((one for one in listed_rows(server) if one.reference == ref.text()), None)
    differs, actions = inbox.task_actions(engine, ref, entries)
    return 200, {**api_json.detail(engine, ref, entries, step, pr, facts), "row": api_json.task(row) if row is not None else None,
                 "pin": {"differs": differs}, "actions": actions}


def get_inbox(server, query, headers, body):
    """`GET /api/inbox`: each item with its `epic` and `position` (as its task row has them), so the page reads no task for them."""
    from . import daemon
    daemon_ = server.daemon
    found = api_json.items(daemon_.state, daemon_.engines().get, daemon_.facts().get)
    groups, snapshots = getattr(daemon_, "epics", {}), daemon_.epics_stored() if hasattr(daemon_, "epics_stored") else {}
    for item in found:
        item["epic"], item["position"] = daemon.place_of(item["ref"], item["number"], groups, snapshots)
    return 200, found


def get_queue(server, query, headers, body):
    """`GET /api/queue`; `?view=page`: without `tasks`, which the page has from `GET /api/tasks`."""
    from . import daemon
    rows = daemon.task_rows(server.loaded, server.daemon.engines(), server.daemon.state, server.daemon.facts())
    engines = server.daemon.engines()
    found = api_json.queue(server.loaded, rows, take.report(server.loaded, engines, getattr(server.daemon, "trees", {})))
    if query.get("view") == "page":
        del found["tasks"]
    return 200, found


def post_answer(server, query, headers, body):
    """`POST /api/answer {qid, option, text?}`: an option of the question (the settings', or an action); `{qid, choice: {option?, text?}}`:
    the choice of an option of a role's structured question, or the owner's own text. Exactly one of `option` and `choice`.
    409 with the reason when it is refused (`already answered`, a bad option, stale)."""
    try:
        given = json.loads(body or b"{}")
        qid, text = given["qid"], given.get("text")
        if ("choice" in given) == ("option" in given):
            raise TypeError
        if "choice" in given:
            choice = given["choice"]
            option, text = choice.get("option"), choice.get("text")
            if not isinstance(choice, dict) or set(choice) - {"option", "text"} or "text" in given:
                raise TypeError
        else:
            choice, option = None, given["option"]
        if not (isinstance(qid, str) and (isinstance(option, str) or choice is not None and option is None)
                and (text is None or isinstance(text, str))):
            raise TypeError
        repository = inbox.parse_qid(qid)[0]       # not `locate`: journal 0 (notices) is no reference
        engine = server.daemon.engines().get(repository)
        if engine is None:
            raise UnknownRepository(f"unknown repository {repository!r}")
    except UnknownRepository as error:
        return 404, {"error": str(error)}
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"error": "expected {qid, option, text?} or {qid, choice: {option?, text?}}"}
    try:
        if choice is not None:
            inbox.record_choice(engine, qid, option, text)
        else:
            inbox.answer_qid(engine, qid, option, text)
    except inbox.BadOption as error:
        return 409, {"error": str(error), "options": error.options}
    except inbox.AnswerError as error:
        return 409, {"error": str(error)}
    return 200, {"ok": True}


def post_stop(server, query, headers, body):
    """`POST /api/task/stop {ref}`: the owner stops the task's running processes (`inbox.stop_task`); 409 when its round has ended or a
    stop is already recorded."""
    try:
        given = json.loads(body or b"{}")
        if not isinstance(given["ref"], str):
            raise TypeError
        engine, ref = locate(server, given["ref"])
    except UnknownRepository as error:
        return 404, {"error": str(error)}
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"error": "expected {ref}"}
    try:
        inbox.stop_task(engine, ref)
    except inbox.AnswerError as error:
        return 409, {"error": str(error)}
    server.daemon.kick.set()
    return 200, {"ok": True}


def post_restart(server, query, headers, body):
    """`POST /api/task/restart {ref}`: the owner starts a stopped task again (`inbox.restart_task`); 409 unless its last round ended by their stop."""
    try:
        given = json.loads(body or b"{}")
        if not isinstance(given["ref"], str):
            raise TypeError
        engine, ref = locate(server, given["ref"])
    except UnknownRepository as error:
        return 404, {"error": str(error)}
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"error": "expected {ref}"}
    try:
        inbox.restart_task(engine, ref)
    except inbox.AnswerError as error:
        return 409, {"error": str(error)}
    server.daemon.kick.set()
    return 200, {"ok": True}


def post_repin(server, query, headers, body):
    """`POST /api/repin {reference}`: `repin.repin` as the CLI calls it; its `{hash, differs}`, or 422 with the reason when it is refused."""
    from . import repin
    try:
        given = json.loads(body or b"{}")
        if not isinstance(given["reference"], str):
            raise TypeError
        engine, ref = locate(server, given["reference"])
    except UnknownRepository as error:
        return 404, {"error": str(error)}
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"error": "expected {reference}"}
    try:
        found = repin.repin(engine, ref)
    except inbox.AnswerError as error:
        return 422, {"error": str(error)}
    return 200, found


def post_answer_tap(server, query, headers, body):
    """`POST /api/answer-tap {short, g?, k, user, v?, chat?, message?}` (local listener only): a tap on a button of the Hermes bot, forwarded by
    the plugin in the Hermes gateway (`v` 1: `sp:<short>:<k>`, the default; `v` 2: `sp2:<short>:<g>:<k>`; `chat` and `message` are the tapped
    message). Answers `{text}` for the callback: what the own bot says to the same tap (`BotNotify.tap`)."""
    try:
        given = json.loads(body or b"{}")
        short, k, user, v = given["short"], given["k"], given["user"], given.get("v", 1)
        g, chat, message = given.get("g"), given.get("chat"), given.get("message")
        numbers = [k, user, v] + [one for one in (g, chat, message) if one is not None]
        if not (isinstance(short, str) and v in (1, 2) and all(isinstance(one, int) and not isinstance(one, bool) for one in numbers)
                and (v == 1 or g is not None)):
            raise TypeError
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"error": "expected {short, g?, k, user, v?, chat?, message?}"}
    if user not in server.loaded.value("telegram.owners"):
        return 200, {"text": "not allowed"}
    tap = getattr(server.daemon.notifier, "tap", None)
    if tap is None:
        return 200, {"text": "already answered"}
    try:
        return 200, {"text": tap(short, g, k, v, user, chat, message)}
    except Exception as error:       # a refused answer (bad option, busy, stale): said to the owner, never replayed
        return 200, {"text": str(error)[:150] or "failed"}


def post_chat(server, query, headers, body):
    """`POST /api/chat {ref, text}`: the owner's message to the task's agent. 200 with the reply, 202 while it is queued behind a
    running role step; 409 when there is no agent session and no role about to record one."""
    try:
        given = json.loads(body or b"{}")
        reference, text = given["ref"], given["text"]
        if not (isinstance(reference, str) and isinstance(text, str) and text.strip()):
            raise TypeError
        engine, ref = locate(server, reference)
    except UnknownRepository as error:
        return 404, {"error": str(error)}
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"error": "expected {ref, text}"}
    try:
        found = chat.send(engine, ref, text)
    except chat.NoSessionYet as error:
        return 409, {"error": str(error)}
    except inbox.AnswerError as error:
        return 409, {"error": str(error)}
    return (202 if found["state"] in ("queued", "sent") else 200), found


def get_chat(server, query, headers, body):
    """`GET /api/chat?ref=&id=`: one message and its state."""
    try:
        engine, ref = locate(server, query.get("ref", ""))
    except UnknownRepository as error:
        return 404, {"error": str(error)}
    except ValueError as error:
        return 400, {"error": str(error)}
    try:
        return 200, chat.get(engine, ref, query.get("id", ""))
    except KeyError:
        return 404, {"error": "no such message"}


def day_of(text, tz):
    """`YYYY-MM-DD` as local midnight in `tz`; ValueError when it is none."""
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=tz)
    except (ValueError, TypeError):
        raise ValueError(f"{text!r} is not a date (YYYY-MM-DD)") from None


def weekly(loaded, state, facts, week=None, since=None, until=None, epics=None, tasks=None):
    """`(status, ReportJson)` of `[since, until)` (`YYYY-MM-DD`, local days; `until` exclusive) or of ISO week `week` (default: this one)
    from the journals under `state`; the PR of a merge that did not journal its URL, and a title, are the ones in `facts`
    (`{reference: store.Entry}`), never asked of the code host. `epics` and `tasks`: the store's snapshots and listed tasks."""
    tz = datetime.now().astimezone().tzinfo
    by_ref = {f"{repository}#{name}": Journal(repository, name, state).read() for repository, name in Journal.all(state)}

    def entry_of(reference):
        return facts.get(reference)

    def pr_of(reference):
        """The URL of the task's PR as the daemon last read it; None when it has none or was not read."""
        entry = entry_of(reference)
        return entry.pr.url if entry is not None and entry.pr is not None and entry.pr.url else None

    def title_of(reference):
        entry = entry_of(reference)
        title = getattr(entry.facts, "title", "") if entry is not None and entry.facts is not None else ""
        return title or reference.rpartition("#")[2]

    def tags_of(reference):
        """The node -> tags function of the flow of `reference`; no tags for a journal of no workflow of the settings."""
        try:
            found = refs.parse(loaded, reference)
            return run.flow_of_settings(loaded, found.workflow, found.repository).tags
        except ValueError:
            return lambda node: frozenset()

    try:
        if since or until:
            if not (since and until):
                raise ValueError("`from` and `to` come together")
            start, end = day_of(since, tz), day_of(until, tz)
        else:
            year, number = report.parse_week(week or report.week_of(datetime.now(tz)))
            start = datetime.fromisocalendar(year, number, 1).replace(tzinfo=tz)
            end = (datetime.fromisocalendar(year, number, 1) + timedelta(days=7)).replace(tzinfo=tz)
        if end <= start:
            raise ValueError("`to` must be after `from`")
        return 200, report.period(by_ref, start, end, tz, pr_of, roles=list(loaded.names("roles")), loaded=loaded, titles=title_of,
                                  epics=epics, tasks=tasks, readings=providers.readings(state), tags_of=tags_of)
    except ValueError as error:
        return 400, {"error": str(error)}


def get_report(server, query, headers, body):
    """`GET /api/report?from=YYYY-MM-DD&to=YYYY-MM-DD` (`to` exclusive) or `?week=YYYY-Www`: the period's merges, ends, rounds and
    owner answers, what was done, what the limits took and where work got stuck, from the journals (default: this week)."""
    daemon = server.daemon
    return weekly(server.loaded, daemon.state, daemon.facts(), query.get("week"), query.get("from"), query.get("to"),
                  daemon.epics_stored() if hasattr(daemon, "epics_stored") else {}, daemon.listed() if hasattr(daemon, "listed") else {})


class LocalRefused(OSError):
    """The daemon answered 409 to a POST: it refused, with its reason as the message."""


def ask_local(loaded, path, body=None):
    """The JSON the running daemon's local listener answers to `GET path` (the bearer token of this machine); OSError when it does not.
    With `body` (a dict) it is `POST path` of that JSON; a 409 raises `LocalRefused` with the daemon's reason."""
    import urllib.error
    import urllib.request
    headers = {"Authorization": f"Bearer {token(loaded)}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"http://{HOST}:{loaded.value('api.port')}{path}", headers=headers,
                                     data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            return json.loads(answer.read())
    except urllib.error.HTTPError as error:
        if error.code == 409 and body is not None:
            try:
                reason = json.loads(error.read())["error"]
            except (ValueError, KeyError, TypeError):
                reason = None
            if reason:
                raise LocalRefused(reason) from None
        raise OSError(f"the daemon answered {error.code} to {path}") from None
    except ValueError as error:
        raise OSError(f"the daemon's answer to {path} is not JSON: {error}") from None


def look(loaded, machine_folder, lang=None):
    """The `GET /api/look` answer (C2): the theme, the look settings and the strings of the language in force."""
    available = look_files.tables(machine_folder)
    language = look_files.resolve(loaded.value("look.language"), lang, available)
    return {"theme": look_files.theme(loaded.value("look.theme"), machine_folder), "appearance": loaded.value("look.appearance"),
            "font": loaded.value("look.font"), "language": language, "language_setting": loaded.value("look.language"),
            "mode": loaded.value("look.mode"), "languages": list(available), "fonts": loaded.value("look.fonts"),
            "strings": available[language]}


def get_look(server, query, headers, body):
    """`GET /api/look?lang=<client language>`."""
    loaded = server.loaded
    return 200, look(loaded, loaded.files[settings.MACHINE].parent, query.get("lang"))


def put_queue(server, query, headers, body):
    """`PUT /api/queue {order?, rows?, mode?, parallel?}`: `order` replaces `queue.order`; `rows` (instead of it: the queue's rows as the
    owner moved them) rewrites it by `take.moved`. The keys go into the machine's engine.toml (one line each, the rest of the
    file stays); the daemon's settings are read again, then `queue` is appended to the event log (C2.1)."""
    queue = settings.SPEC.keys["queue"].keys
    try:
        given = json.loads(body or b"{}")
        if not isinstance(given, dict) or not given or set(given) - {"order", "rows", "mode", "parallel"} or {"order", "rows"} <= set(given):
            raise ValueError
        if "mode" in given and given["mode"] not in queue["mode"].enum:
            return 400, {"error": f"mode is one of {', '.join(queue['mode'].enum)}"}
        if "parallel" in given and (type(given["parallel"]) is not int or given["parallel"] < queue["parallel"].minimum):
            return 400, {"error": f"parallel is a whole number of at least {queue['parallel'].minimum}"}
        for key in ("order", "rows"):
            if key in given:
                if not (isinstance(given[key], list) and all(isinstance(item, str) and item for item in given[key])):
                    raise ValueError
                for item in given[key]:
                    api_json.parse_ref(server.loaded, item)
    except ValueError:
        return 400, {"error": "expected {order?: [ref] or rows?: [ref], mode?: str, parallel?: int} with at least one key"}
    if "rows" in given:
        server.daemon.reload()      # the names are rewritten from the order as the file has it now
        given["order"] = take.moved(server.loaded, server.daemon.engines(), getattr(server.daemon, "trees", {}), given.pop("rows"))
    try:
        machine_file.set_values(settings.engine_file(server.daemon.machine_file), given, server.loaded.value("api.edit_retries"))
    except machine_file.Busy:
        return 409, {"error": "settings file busy"}
    except machine_file.Unsupported as error:
        return 409, {"error": str(error)}
    server.daemon.reload(force=True)
    status, found = get_queue(server, {}, headers, b"")
    server.events.append("queue", {"queue": found})       # after the write is committed (fsync + replace)
    return status, found


def get_settings(server, query, headers, body):
    """`GET /api/settings` (C4): the list of sections. `?section=` one of them with its layers and tables; `?repository=` alone,
    all of the repository's. The provider and role state comes from the stored readings; no secret in it. The listener the
    request came in by is `headers[":listener"]`, set by `route`."""
    hidden = settings_view.secrets([server.loaded])
    repository, section = query.get("repository") or None, query.get("section") or None
    try:
        if repository is None and section is None:
            found = settings_view.index(server.daemon.machine_file)
        else:
            found = settings_view.view(server.daemon.machine_file, repository, headers.get(":listener", LOCAL), section=section,
                                       state=getattr(server.daemon, "state", None))
    except (settings_view.UnknownRepository, settings_view.UnknownSection) as error:
        return 404, {"error": str(error)}
    except settings.SettingsError as error:
        return 400, settings_view.redact({"path": error.path, "error": str(error), "repository": error.repository}, hidden)
    except Exception as error:      # nothing of it is echoed: its text may quote a value
        logging.getLogger(__name__).error("settings: %s: %s", type(error).__name__, settings_view.redact(str(error), hidden))
        return 500, {"error": "internal error"}
    return 200, found


def get_providers(server, query, headers, body):
    """`GET /api/providers`: each provider's verdict as `GET /api/settings` gives it, with its latest reading (`stale` when older than
    twice `report.reading_interval`; null before the first)."""
    status, found = get_settings(server, {"section": "providers"}, {":listener": LOCAL}, b"")
    if status != 200:
        return status, found
    latest = providers.latest_readings(server.daemon.state)
    stale_after = timedelta(seconds=2 * server.loaded.value("report.reading_interval"))
    answer = []
    for one in found["providers"]:
        line = latest.get(one["name"])
        if line is not None:
            line = {key: line[key] for key in ("at", "five_hour", "week", "five_hour_resets", "week_resets")}
            line["stale"] = providers.now() - datetime.fromisoformat(line["at"]) > stale_after
        answer.append({key: one[key] for key in ("name", "kind", "state", "reason", "reopens")} | {"reading": line})
    return 200, answer


def hidden_of(server, submitted=()):
    """Every string of a secret key in the merges the machine's settings give (without a repository and for each one they list),
    and the strings `submitted` gives for a secret key: what no answer of the settings endpoints may quote."""
    machine = server.daemon.machine_file
    try:
        text = machine_file.read(settings.engine_file(machine))[0]
        base = settings.load(None, machine, text, shipped=shipped.DIR)
        merges = [base, *(settings.load(name, machine, text, shipped=shipped.DIR) for name in base.names("repositories"))]
    except settings.SettingsError:      # a file that does not load: the daemon's own merge is what is left
        merges = [server.loaded]
    return settings_view.secrets(merges, submitted)


def refusal(error, version_of):
    """`(status, body)` of an error a settings write raises, or None for one that is not of this kind."""
    if isinstance(error, settings_view.Refused):
        return error.status, {"path": error.path, "error": str(error)}
    if isinstance(error, settings_view.UnknownRepository):
        return 404, {"error": str(error)}
    if isinstance(error, machine_file.Stale):
        return 409, {"error": "settings changed", "version": version_of(error.current)}
    if isinstance(error, machine_file.Unsupported):
        return 409, {"error": str(error), "path": error.key}
    if isinstance(error, settings.SettingsError):
        return 400, {"path": error.key or error.path, "error": str(error), "repository": error.repository}
    return None


def guarded(server, submitted, work, version_of=lambda current: current):
    """`work()` as `(status, body)`; every error of a settings write becomes its answer, none of which quotes a secret. An error
    nobody expected is `500 {"error": "internal error"}` and the log gets its type and redacted text."""
    try:
        return work()
    except Exception as error:
        hidden = hidden_of(server, submitted)
        found = refusal(error, version_of)
        if found is not None:
            return found[0], settings_view.redact(found[1], hidden)
        logging.getLogger(__name__).error("settings: %s: %s", type(error).__name__, settings_view.redact(str(error), hidden))
        return 500, {"error": "internal error"}


def asked(body, shape):
    """The JSON object of a request body, 400 (`Refused`) when it is none."""
    try:
        given = json.loads(body or b"{}")
    except ValueError:
        given = None
    if not isinstance(given, dict):
        raise settings_view.Refused(400, None, f"expected {shape}")
    return given


def check_repository(server, repository):
    """404 (`LookupError` as `settings_view.UnknownRepository`) when the machine's settings list no such repository."""
    if repository is not None:
        machine = server.daemon.machine_file
        text = machine_file.read(settings.engine_file(machine))[0]
        if repository not in settings.load(None, machine, text, shipped=shipped.DIR).names("repositories"):
            raise settings_view.UnknownRepository(f"unknown repository {repository!r}")


def commit(server, headers, expected, set_, reset, build, after=None):
    """The write both settings routes make: `check_edit` for the listener, then `build(text) -> text` inside the transaction on
    engine.toml, then the daemon reads its settings again and the `settings` event is appended. The new sha256 of the file."""
    machine = server.daemon.machine_file
    path = settings.engine_file(machine)
    context = settings_view.Context(headers.get(":listener", LOCAL), settings.load(None, machine, machine_file.read(path)[0], shipped=shipped.DIR))
    settings_view.check_edit(context, set_, reset)
    new = machine_file.transaction(path, expected, build, after)
    server.daemon.reload(force=True)
    server.events.append("settings", {"version": new})
    return new


def apply_changes(text, changes):
    try:
        return machine_file.apply(text, changes)
    except (TypeError, ValueError) as error:       # a value no TOML text can hold
        raise settings.SettingsError(str(error)) from None


def put_settings(server, query, headers, body):
    """`PUT /api/settings {version, repository?, set?, reset?}` (C5): the keys go into the machine's engine.toml when the edited
    layer passes every check `settings.load` runs; the answer is the whole view, every section."""
    submitted = {}

    def work():
        given = asked(body, "{version, repository?, set?: {key: value}, reset?: [key]}")
        version, repository = given.get("version"), given.get("repository")
        set_, reset = given.get("set") or {}, given.get("reset") or []
        if not (isinstance(version, str) and (repository is None or isinstance(repository, str)) and isinstance(set_, dict)
                and isinstance(reset, list) and all(isinstance(key, str) for key in [*set_, *reset])):
            raise settings_view.Refused(400, None, "expected {version, repository?, set?: {key: value}, reset?: [key]}")
        submitted.update(set_)
        check_repository(server, repository)

        def build(text):
            changes = [machine_file.Change(settings.parse_key(key), value) for key, value in set_.items()]
            changes += [machine_file.Change(settings.parse_key(key), remove=True) for key in reset]
            new = apply_changes(text, changes)
            settings.validate(server.daemon.machine_file, new)
            return new
        commit(server, headers, version, set_, reset, build)
        return 200, settings_view.view(server.daemon.machine_file, repository, headers.get(":listener", LOCAL),
                                       state=getattr(server.daemon, "state", None))
    return guarded(server, submitted, work)


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def roles_folder(machine):
    return Path(machine).parent / "roles"


def instruction_of(machine, loaded, name):
    """`(instruction, layer, bytes)` of a role: the `instruction` setting, the layer that set it and the file's bytes (None when the
    file is absent or lies outside the shipped roles folder, the settings repository and `<machine folder>/roles/`)."""
    path = f"roles.{name}.instruction"
    if path not in loaded.values:
        return None, None, None
    instruction, layer = loaded.values[path]
    file = settings.instruction_path(instruction, loaded.repo, shipped=loaded.shipped).resolve()
    roots = [loaded.shipped / "roles", loaded.repo, roles_folder(machine)]
    try:
        inside = any(root is not None and file.is_relative_to(Path(root).resolve()) for root in roots)
        return instruction, layer, file.read_bytes() if inside and file.is_file() else None
    except OSError:
        return instruction, layer, None


def read_instruction(server, name, repository, strict=True):
    """The `GET /api/roles/<name>/instruction` answer for the files as they are now; a role with no `instruction` is an unknown
    role, unless `strict` is off (the answer to a delete that left the role none)."""
    machine = server.daemon.machine_file
    text, engine = machine_file.read(settings.engine_file(machine))
    check_repository(server, repository)
    instruction, layer, data = instruction_of(machine, settings.load(repository, machine, text, shipped=shipped.DIR), name)
    if instruction is None and strict:
        raise settings_view.UnknownRepository(f"unknown role {name!r}")
    return {"role": name, "instruction": instruction, "layer": layer, "text": None if data is None else data.decode(errors="replace"),
            "version": f"{engine}.{sha(data or b'')}"}


def get_instruction(server, query, headers, body):
    name, repository = headers[":name"], query.get("repository") or None

    def work():
        found = read_instruction(server, name, repository)
        return 200, settings_view.redact(found, hidden_of(server))
    return guarded(server, (), work)


def place_copy(folder, stem, text):
    """`(file, created)`: the copy of `text` named by its hash. An existing file with other bytes (edited by hand) is never touched:
    the next free `-2`, `-3`, … name is used. A new file is recorded in `.created` before it is returned."""
    data = text.encode()
    folder.mkdir(parents=True, exist_ok=True)
    base, number = f"{stem}-{sha(data)[:12]}", 1
    while True:
        file = folder / (f"{base}.md" if number == 1 else f"{base}-{number}.md")
        if not file.exists():
            break
        if file.read_bytes() == data:
            return file, False
        number += 1
    with open(file, "xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        with open(folder / CREATED, "a") as handle:
            handle.write(f"{file.name} {sha(data)}\n")
    except BaseException:
        file.unlink(missing_ok=True)
        raise
    return file, True


def forget(folder, name):
    """Delete the copy `name` this request created and its line of `.created`."""
    (folder / name).unlink(missing_ok=True)
    listing = folder / CREATED
    kept = [line for line in listing.read_text().splitlines() if line.partition(" ")[0] != name] if listing.is_file() else []
    listing.write_text("".join(f"{line}\n" for line in kept))


def referenced(machine, text):
    """The absolute instruction paths the committed machine layer `text` and every settings-repository file of a served repository
    name."""
    found = set()

    def collect(table):
        for role in (table.get("roles") or {}).values():
            value = role.get("instruction") if isinstance(role, dict) else None
            if isinstance(value, str) and Path(value).expanduser().is_absolute():
                found.add(Path(value).expanduser().resolve())
    collect(tomllib.loads(text))
    repo = settings.settings_repo(machine)
    if repo is not None:
        for name in settings.load(None, machine, text, shipped=shipped.DIR).names("repositories"):
            file = repo / settings.REPOSITORY_FOLDER / f"{name}.toml"
            if file.is_file():
                collect(tomllib.loads(file.read_text()))
    return found


def clean_copies(machine, text):
    """After a committed write: remove the copies of `.created` nothing names any more and that still hold the bytes written;
    a copy the owner edited leaves the list and stays."""
    folder = roles_folder(machine)
    listing = folder / CREATED
    if not listing.is_file():
        return
    named = referenced(machine, text)
    kept = []
    for line in listing.read_text().splitlines():
        name, _, recorded = line.partition(" ")
        file = folder / name
        if not file.is_file() or sha(file.read_bytes()) != recorded:
            continue
        if file.resolve() in named:
            kept.append(line)
        else:
            file.unlink()
    listing.write_text("".join(f"{line}\n" for line in kept))


def write_instruction(server, query, headers, body, remove):
    """`PUT` (a new copy of the text, its path as `roles.<name>.instruction`) or `DELETE` (the key reset) of a role's instruction,
    inside one transaction on engine.toml; the answer is the `GET` one with the new version."""
    name, machine = headers[":name"], server.daemon.machine_file

    def work():
        if remove:
            given, text = {"version": query.get("version"), "repository": query.get("repository") or None}, None
        else:
            given = asked(body, "{version, text, repository?}")
            text = given.get("text")
        version, repository = given.get("version"), given.get("repository")
        engine, _, current_file = version.partition(".") if isinstance(version, str) else ("", "", "")
        if not (engine and current_file and (repository is None or isinstance(repository, str)) and (remove or isinstance(text, str))):
            raise settings_view.Refused(400, None, "expected {version, text, repository?}" if not remove else "expected ?version=")
        check_repository(server, repository)
        key = ("roles", name, "instruction")
        shown = settings.toml_key(key)

        def build(current):
            loaded = settings.load(repository, machine, current, shipped=shipped.DIR)
            if sha(instruction_of(machine, loaded, name)[2] or b"") != current_file:
                raise machine_file.Stale(sha(current))
            created = None
            try:
                if remove:
                    change = machine_file.Change(key, remove=True)
                else:
                    file, new = place_copy(roles_folder(machine), re.sub(r"[^A-Za-z0-9_-]", "-", name), text)
                    created = file.name if new else None
                    change = machine_file.Change(key, str(file.absolute()))
                new_text = apply_changes(current, [change])
                settings.validate(machine, new_text)
                return new_text
            except BaseException:
                if created is not None:
                    forget(roles_folder(machine), created)
                raise
        commit(server, headers, engine, {} if remove else {shown: str(roles_folder(machine) / "x.md")}, [shown] if remove else [],
               build, lambda new_text: clean_copies(machine, new_text))
        return 200, settings_view.redact(read_instruction(server, name, repository, strict=False), hidden_of(server))

    def version_of(current):
        try:
            return read_instruction(server, name, given_repository(query, body))["version"]
        except Exception:
            return current
    return guarded(server, (), work, version_of)


def given_repository(query, body):
    try:
        return query.get("repository") or json.loads(body or b"{}").get("repository")
    except (ValueError, AttributeError):
        return None


def put_instruction(server, query, headers, body):
    return write_instruction(server, query, headers, body, remove=False)


def delete_instruction(server, query, headers, body):
    return write_instruction(server, query, headers, body, remove=True)


ROUTES.update({("GET", "/api/roles/{name}/instruction"): get_instruction, ("PUT", "/api/roles/{name}/instruction"): put_instruction,
               ("DELETE", "/api/roles/{name}/instruction"): delete_instruction})


ROUTES.update({("POST", "/api/task/stop"): post_stop, ("POST", "/api/task/restart"): post_restart, ("POST", "/api/repin"): post_repin, ("GET", "/api/providers"): get_providers, ("GET", "/api/settings"): get_settings, ("PUT", "/api/settings"): put_settings, ("POST", "/api/answer-tap"): post_answer_tap, ("GET", "/api/report"): get_report, ("POST", "/api/chat"): post_chat, ("GET", "/api/chat"): get_chat, ("PUT", "/api/queue"): put_queue, ("POST", "/api/answer"): post_answer, ("GET", "/api/tasks"): get_tasks, ("GET", "/api/task"): get_task, ("GET", "/api/inbox"): get_inbox,
               ("GET", "/api/queue"): get_queue, ("GET", "/api/look"): get_look})


def queue_task(server, query, headers, body):
    """`POST /api/queue/tasks {ref}`: the task (or epic) goes to the tracker's `queue` status; the daemon finds it on its next poll."""
    try:
        given = json.loads(body or b"{}")
        _, ref = locate(server, given["ref"])
    except UnknownRepository as error:
        return 404, {"error": str(error)}
    except (ValueError, KeyError, TypeError, AttributeError):
        return 400, {"error": "expected {ref: <repository>#<reference>}"}
    return set_queue_status(server, query, headers, ref, "queue")


def unqueue_task(server, query, headers, body):
    """`DELETE /api/queue/tasks?ref=`: the task goes back to the tracker's `backlog` status."""
    try:
        _, ref = locate(server, query.get("ref", ""))
    except UnknownRepository as error:
        return 404, {"error": str(error)}
    except ValueError as error:
        return 400, {"error": str(error)}
    return set_queue_status(server, query, headers, ref, "backlog")


def set_queue_status(server, query, headers, ref, event):
    engine = server.daemon.engines().get(ref.repository)
    if engine is None:
        return 404, {"error": f"unknown repository {ref.repository!r}"}
    try:
        if engine.loaded.workflow_value(ref.repository, ref.workflow, "works_on") == "epic":      # the reference names an epic by its id
            engine.tracker.set_epic_status(ref.id, event)
        else:
            engine.tracker.set_status(inbox.task_number(ref), event)
    except Exception as error:
        if getattr(error, "reason", None) == "invalid":      # no status for the event: the message names the setting
            return 409, {"error": str(error)}
        raise
    kick = getattr(server.daemon, "kick", None)
    if kick is not None:
        kick.set()
    status, found = get_queue(server, {}, headers, b"")
    server.events.append("queue", {"queue": found})
    return status, found


ROUTES.update({("POST", "/api/queue/tasks"): queue_task, ("DELETE", "/api/queue/tasks"): unqueue_task})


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
    headers = {**headers, ":listener": listener}        # whatever a client sent under this name is overwritten
    if listener == HUB:
        return hub_route(server, method, path, headers, body)
    if path.startswith("/api/hub/") and (listener, method, path) != (LOCAL, "POST", "/api/hub/promote"):
        return reply(404, {"error": "not found"})       # the runner channel is on its own listener
    if listener == LOCAL:
        port = server.local_port
        if headers.get("host") not in (f"{HOST}:{port}", f"localhost:{port}"):
            return reply(421, {"error": "misdirected request"})
        origin = headers.get("origin")
        if origin is not None and origin not in (f"http://{HOST}:{port}", f"http://localhost:{port}"):
            return reply(403, {"error": "forbidden"})
    if listener == PUBLIC:
        return cors(server, method, headers, *public(server, method, path, query, headers, body))
    if method == "GET" and path == "/health":
        return health(server)
    if method == "GET" and not path.startswith("/api/"):
        return static(path)
    given = bearer(headers, query)
    if given is None:
        return reply(401, {"error": "unauthorized"})
    if not hmac.compare_digest(given.encode(), server.token.encode()):
        return reply(401, {"error": "unauthorized"})
    return dispatch(server, method, path, query, headers, body)


def hub_route(server, method, path, headers, body):
    """One request of the runner listener: only `HUB_ROUTES`; every one but join carries `Authorization: Machine <token>` of a joined machine."""
    handler = _fleet_routes.HUB_ROUTES.get((method, path))
    if handler is None:
        return reply(404, {"error": "not found"})
    if (method, path) != ("POST", "/api/hub/join"):
        value = headers.get("authorization", "")
        found = store.by_token(server.state, value[len("Machine "):].strip()) if value.startswith("Machine ") else None
        if found is None:
            return reply(401, {"error": "refused"})
        headers = {**headers, ":machine": found.name}
    return reply(*handler(server, {}, headers, body))


NAMED_ROUTES = [(re.compile(r"/api/roles/([^/]+)/instruction"), "/api/roles/{name}/instruction")]   # the routes with a name in the path: (path, the key ROUTES holds it under)


def dispatch(server, method, path, query, headers, body):
    handler = ROUTES.get((method, path))
    if handler is None and method in ("PUT", "GET", "DELETE"):
        for pattern, template in NAMED_ROUTES:
            named = pattern.fullmatch(path)
            if named and (found := ROUTES.get((method, template))):
                handler, headers = found, {**headers, ":name": unquote(named.group(1))}
                break
    if handler is None:
        return reply(404, {"error": "not found"})
    status, found = handler(server, query, headers, body)
    if isinstance(found, Stream):
        return status, {"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"}, found.chunks
    return reply(status, found)


HOOKS = "/api/hooks/"


def public(server, method, path, query, headers, body):
    """One request of the public listener: no bearer token, a session of an owner whose initData checked out."""
    loaded = server.loaded
    if method == "OPTIONS":
        return (204, {}, b"") if headers.get("origin") == loaded.value("web.origin") else reply(403, {"error": "forbidden"})
    if method == "GET" and path == "/health":
        return health(server)
    if method == "POST" and path == "/api/session":
        return open_session(server, headers)
    if method == "POST" and path.startswith(HOOKS):
        return hook(server, path[len(HOOKS):], headers, body) if path[len(HOOKS):] in webhooks.PROVIDERS else reply(404, {"error": "not found"})
    if not path.startswith("/api/") or path == "/api/answer-tap":      # the tap forwarder is local only
        return reply(404, {"error": "not found"})
    authorization = headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        return reply(403, {"error": "forbidden"})
    given = authorization[len("Session "):].strip() if authorization.startswith("Session ") else query.get("auth")
    if not given:
        return reply(401, {"error": "unauthorized"})
    if hmac.compare_digest(given.encode(), server.token.encode()):
        return reply(403, {"error": "forbidden"})       # the local token is no session
    if server.sessions.user(given) is None:
        return reply(401, {"error": "unauthorized"})
    return dispatch(server, method, path, query, headers, body)


def hook(server, provider, headers, body):
    """`POST /api/hooks/<provider>`: a delivery of that code host. No session: the provider's signature header of the body under `webhooks.secret_file`
    decides (401 and nothing done otherwise). Answered 204 at once; the daemon handles it at its next pass."""
    found = webhooks.PROVIDERS[provider]
    if not found.valid(webhooks.secret(server.loaded), body, headers.get(found.signature_header)):
        return reply(401, {"error": "unauthorized"})
    event = headers.get(found.event_header, "")
    if event in found.quiet:
        return 204, {}, b""
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if not event or not isinstance(payload, dict):
        return reply(400, {"error": f"expected a {provider} delivery: {found.event_header} and a JSON object"})
    server.daemon.receive(event, headers.get(found.delivery_header), payload, provider)
    return 204, {}, b""


def open_session(server, headers):
    """`POST /api/session`: initData in, `{session, expires}` out. Missing: 401; refused (wrong, too old, not an owner): 403."""
    init_data = headers.get("x-telegram-init-data")
    if not init_data:
        return reply(401, {"error": "unauthorized"})
    loaded = server.loaded
    bot = telegram_auth.token_of(loaded)
    if bot is None:
        return reply(403, {"error": "forbidden"})
    try:
        user = telegram_auth.check(init_data, bot, loaded.value("telegram.owners"), loaded.value("telegram.max_age"),
                                   server.clock())
    except telegram_auth.Refused:
        return reply(403, {"error": "forbidden"})
    session, expires = server.sessions.open(user, loaded.value("api.session_ttl"))
    return reply(200, {"session": session, "expires": expires})


def cors(server, method, headers, status, out, content):
    """The CORS headers of a public response: only for the request whose Origin is `web.origin`."""
    allowed = server.loaded.value("web.origin")
    if headers.get("origin") != allowed:
        return status, out, content
    added = {"Access-Control-Allow-Origin": allowed, "Vary": "Origin"}
    if method == "OPTIONS":
        added.update({"Access-Control-Allow-Methods": "GET, POST, PUT, DELETE",
                      "Access-Control-Allow-Headers": "Authorization, X-Telegram-Init-Data, Content-Type",
                      "Access-Control-Max-Age": "600"})
    return status, {**out, **added}, content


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
        self.clock = time.time
        self.sessions = Sessions(lambda: self.clock())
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

    @property
    def state(self):
        return getattr(self.daemon, "state", None) or journal.state_root()

    @property
    def hub_port(self):
        """The runner listener's port; None when `hub.port` is 0 (no listener)."""
        return self.listeners[HUB].server_address[1] if HUB in self.listeners else None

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
            wanted = list(zip((LOCAL, PUBLIC), self.ports))
            if self.loaded.value("hub.port"):
                wanted.append((HUB, self.loaded.value("hub.port")))
            for listener, port in wanted:
                found = ThreadingHTTPServer((HOST, port), self.handler(listener))
                found.daemon_threads = True
                self.listeners[listener] = found
        except OSError:
            for found in self.listeners.values():
                found.server_close()
            self.listeners = {}
            raise
        if HUB in self.listeners:
            _fleet_routes.ensure_self(self.loaded, self.state)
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


from .fleet import routes as _fleet_routes  # registers the fleet routes
