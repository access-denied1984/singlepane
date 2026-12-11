"""A machine that joined a hub: it asks the hub for work (C5), runs the commands it gets (C6) and holds the tasks leased to it.

The poll thread only talks to the hub and hands each answer over through a queue; everything that touches the daemon
(the term, the hub's keys, the commands and their results) happens in `tick`, in the daemon's thread, before `dispatch`.
"""
import json
import queue
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .. import providers as provider_checks, refs, settings
from ..agents import AGENTS
from ..journal import Journal
from . import clock, keys, replica, store
from .ports import Here, Hold

STATE_FILE = "runner.json"
REVOKED = "this hub refused the machine"
UNKNOWN = "unknown command"


class Revoked(Exception):
    """The hub answered 401: it no longer knows the machine's token."""


class Pending(Exception):
    """A handler's work is not finished: the command is tried again at the next tick."""


def parse(daemon, reference):
    repository = reference.rpartition("#")[0] if isinstance(reference, str) else ""
    if repository not in daemon.served():
        raise ValueError(f"{reference!r} is not a task of a repository served here")
    return refs.parse(daemon.loaded_of(repository), reference)


def handle_start(daemon, args):
    runner = daemon.fleet
    try:
        ref = parse(daemon, args.get("reference"))
    except ValueError as error:
        return "refused", {"reason": str(error)}
    sent = args.get("term")
    if runner.term is not None and isinstance(sent, list) and len(sent) == 2 and tuple(sent) < runner.term:
        return "refused", {"reason": "the term of the command is older than the hub's"}
    runner.lease(ref.text())
    daemon.add(ref, "leased")
    daemon.wake(ref.text(), "leased")
    return "ok", {}


def handle_wake(daemon, args):
    reference = args.get("reference")
    if reference not in daemon.known:
        return "unknown", {}
    daemon.wake(reference, str(args.get("why") or "hub"))
    return "ok", {}


def handle_release(daemon, args):
    """Stop what runs, and report `ok` only once every process of the task is gone (the command is tried again until then)."""
    from .. import inbox, run
    from ..rounds import last_ended
    runner, reference = daemon.fleet, args.get("reference")
    known = daemon.known.get(reference)
    if reference not in runner.leases and known is None:
        return "ok", {}
    if known is None:
        raise Pending()
    engine = daemon.engine(known.repository)
    if engine is None:
        raise Pending()
    journal = Journal(known.repository, known.ref.name(), engine.state)
    entries = journal.read()
    handles = run.running_handles(entries[last_ended(entries) + 1:])
    if handles or reference in daemon.busy or daemon.flying.get(reference):
        if handles and not run.stopping_of(entries):
            try:
                inbox.stop_task(engine, known.ref)
            except inbox.AnswerError:
                pass
        raise Pending()
    journal.append({"action": "released", "source": "engine"})
    runner.forget(reference)
    daemon.known.pop(reference, None)
    daemon.woken.pop(reference, None)
    daemon.fleet_waits.pop(reference, None)
    return "ok", {}


HANDLERS = {"start": handle_start, "wake": handle_wake, "release": handle_release}


class Runner:
    def __init__(self, loaded, state, machine_file):
        self.loaded, self.state, self.machine_file = loaded, Path(state), Path(machine_file)
        self.name = settings.machine_name(loaded)
        saved = store.read(store.folder(self.state), STATE_FILE, {})
        self.leases = set(saved.get("leases") or [])
        self.term = tuple(saved["term"]) if saved.get("term") else None
        self.keys_sha = saved.get("keys_sha")
        self.sent = None                    # elapsed() when the last successful poll was sent; None: no poll yet since the start
        self.revoked = False
        self.noticed = False
        self.waiting = {}                   # command id -> (kind, args): handled but not finished (a release)
        self.releasing = set()              # references a pending release is stopping: no step starts for them
        self.results = []                   # results not yet reported: dicts of C5 `results`
        self.snapshot = {}
        self.cut = None                     # whether the last tick found the machine cut off (a change is logged once)
        self.answers = queue.Queue()
        self.lock = threading.Lock()
        self.drained, self.fresh, self.stopping = threading.Event(), threading.Event(), threading.Event()
        self.thread = None
        self.log = print

    # the port

    def discovers(self, repository): return False
    def notifies(self): return False
    def here(self, reference): return True
    def root_of(self, reference): return None
    def send(self, daemon, reference, placement): raise AssertionError("a runner does not send tasks")

    def place(self, daemon, reference, begun):
        if reference not in self.leases:
            return Hold("no lease")
        if reference in self.releasing:
            return Hold("released")
        if self.cut_off(daemon.loaded):
            repository = reference.rpartition("#")[0]
            try:
                loaded = daemon.load(repository, daemon.machine_file)
            except Exception:
                return Hold("hub unreachable")
            if self.shared(loaded, repository):
                return Hold("hub unreachable")
        return Here()

    # the clock rule (C9)

    def cut_off(self, loaded):
        """The last successful poll was sent more than `hub.lease_ttl` ago (sleep counts), or none was yet, or the hub refused the machine."""
        if self.revoked or self.sent is None:
            return True
        return clock.elapsed() - self.sent > loaded.value("hub.lease_ttl")

    def shared(self, loaded, repository):
        """More than this machine may run the repository: the hub may move its tasks once the machine is cut off."""
        names = loaded.value(f"repositories.{repository}.machines")
        return bool(names) and bool(set(names) - {self.name})

    # what lives across restarts

    def save(self):
        root = store.folder(self.state)
        root.mkdir(parents=True, exist_ok=True)
        store.write(root, STATE_FILE, {"leases": sorted(self.leases), "term": list(self.term) if self.term else None,
                                       "keys_sha": self.keys_sha})

    def lease(self, reference):
        if reference not in self.leases:
            self.leases.add(reference)
            self.save()

    def forget(self, reference):
        self.releasing.discard(reference)
        if reference in self.leases:
            self.leases.discard(reference)
            self.save()

    # the daemon's side

    def start(self, daemon):
        self.log = daemon.log
        self.loaded = daemon.loaded
        for reference in sorted(self.leases):       # a restart: the tasks leased before it come back without a second `start`
            try:
                daemon.add(parse(daemon, reference), "leased")
            except ValueError as error:
                self.log(f"fleet: {error}")
        self.publish(daemon)
        self.thread = threading.Thread(target=self.poll_loop, args=(daemon,), daemon=True, name="hub-poll")
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.drained.set()
        self.fresh.set()

    def tick(self, daemon):
        self.loaded, self.log = daemon.loaded, daemon.log
        while True:
            try:
                kind, answer = self.answers.get_nowait()
            except queue.Empty:
                break
            if kind == "revoked":
                self.revoke(daemon)
            else:
                if isinstance(answer, tuple):
                    answer, began = answer
                    self.apply(daemon, answer)
                    self.sent = began
                else:
                    self.apply(daemon, answer)
        if self.revoked and not self.noticed:
            self.notice(daemon)
        for id, (kind, args) in list(self.waiting.items()):
            self.run_command(daemon, id, kind, args)
        cut = self.cut_off(daemon.loaded)
        if cut != self.cut:
            self.cut = cut
            self.log("fleet: cut off from the hub" if cut else "fleet: the hub answers again")
        self.publish(daemon)
        self.drained.set()

    def apply(self, daemon, answer):
        term = answer.get("term")
        if isinstance(term, list) and len(term) == 2 and tuple(term) != self.term:
            self.term = (term[0], term[1])
            self.save()
        sent, sha = answer.get("keys"), answer.get("keys_sha")
        if isinstance(sent, dict) and sha != self.keys_sha and all(isinstance(v, str) for v in sent.values()):
            changed = keys.write(self.machine_file.parent, sent)
            self.keys_sha = sha
            self.save()
            if changed:
                daemon.reload(force=True)
        for command in answer.get("commands") or []:
            id = command.get("id") if isinstance(command, dict) else None
            with self.lock:
                known = id in self.waiting or any(one["id"] == id for one in self.results)
            if isinstance(id, str) and not known:
                args = command.get("args") if isinstance(command.get("args"), dict) else {}
                self.run_command(daemon, id, str(command.get("kind")), args)

    def run_command(self, daemon, id, kind, args):
        handler = HANDLERS.get(kind)
        try:
            outcome, detail = handler(daemon, args) if handler else (UNKNOWN, {})
        except Pending:
            if kind == "release":
                self.releasing.add(args.get("reference"))
            self.waiting[id] = (kind, args)
            return
        except Exception as error:      # a command that fails is refused; the daemon goes on
            outcome, detail = "refused", {"reason": f"{type(error).__name__}: {error}"}
        self.waiting.pop(id, None)
        with self.lock:
            self.results.append({"id": id, "outcome": outcome, "detail": detail})
        self.fresh.set()

    def revoke(self, daemon):
        if not self.revoked:
            self.revoked = True
            self.log(f"fleet: {REVOKED}")

    def notice(self, daemon):
        """The inbox shows once that the hub refused the machine: journal 0 of the first served repository (as `pause_reads` does)."""
        from .. import inbox
        engines = daemon.engines()
        repository = next(iter(engines), None)
        if repository is None:
            return
        notices = Journal(repository, 0, engines[repository].state)
        ask = inbox.open_ask(notices.read())
        if not (ask and ask["asked"] == REVOKED):
            notices.append({"asked": REVOKED, "options": {}, "head": None, "reason": self.loaded.value("hub.url"), "source": "daemon"})
            daemon.inbox_changed = True
        self.noticed = True

    # the snapshot the poll reports

    def publish(self, daemon):
        loaded = daemon.loaded
        begun = []
        for reference in sorted(self.leases):
            known, engine = daemon.known.get(reference), None
            engine = daemon.engine(known.repository) if known is not None else None
            if engine is not None and Journal(known.repository, known.ref.name(), engine.state).read():
                begun.append(reference)
        providers = {name: {"kind": loaded.value(f"providers.{name}.kind"), "models": list(loaded.value(f"providers.{name}.models") or []),
                            "account": loaded.value(f"providers.{name}.account") or name}
                     for name in loaded.names("providers")}
        checks = provider_checks._checks(self.state)
        local = {name: {"up": check["up"], "at": check["at"]}
                 for name, check in checks.items()
                 if name in providers and providers[name]["kind"] == "local" and isinstance(check, dict)
                 and check.get("url") == loaded.value(f"providers.{name}.url")
                 and isinstance(check.get("up"), bool) and isinstance(check.get("at"), str)}
        from .. import api
        found = {"version": api.version(), "commit": daemon.started_at or "", "api_url": loaded.value("web.api_url") or "",
                 "listen_url": loaded.value("hub.listen_url") or "", "slots_free": max(daemon.free_slots(), 0),
                 "slots_total": loaded.value("queue.parallel"), "leases": sorted(self.leases), "begun": begun,
                 "capabilities": {"repositories": daemon.served(), "providers": providers, "local": local, "agents": list(AGENTS)},
                 "running": {}}
        with self.lock:
            self.snapshot = found
            self.snapshot["term"] = list(self.term) if self.term else None

    # the poll thread

    def poll_loop(self, daemon):
        while not self.stopping.is_set():
            self.drained.clear()
            try:
                answer = self.exchange()
            except Revoked:
                self.answers.put(("revoked", None))
                daemon.kick.set()
                return
            except Exception as error:
                self.log(f"fleet: the hub's answer failed: {self.clean(error)}")
                self.stopping.wait(self.loaded.value("hub.retry_wait"))
                continue
            self.answers.put(("answer", answer))
            daemon.kick.set()
            self.drained.wait(self.loaded.value("hub.poll_wait"))
            # The hub's long-poll wait is independent of our timeout and lease TTL.
            # Poll immediately at the hub, and pace heartbeats locally instead.
            delay = min(self.loaded.value("hub.poll_wait"), self.loaded.value("hub.lease_ttl") / 2)
            self.fresh.wait(delay)
            self.fresh.clear()

    def token(self):
        path = settings.path_of(self.loaded, "hub.token_file", self.machine_file)
        return path.read_text(encoding="utf-8").strip()

    def clean(self, error):
        """The error as text without the token, wherever it came from."""
        text = f"{type(error).__name__}: {error}"
        try:
            token = self.token()
        except OSError:
            return text
        return text.replace(token, "<token>") if token else text

    def exchange(self):
        loaded = self.loaded
        token = self.token()
        with self.lock:
            sent = list(self.results)
            body = {**self.snapshot, "machine": self.name, "sent_at": datetime.now(timezone.utc).isoformat(),
                    "commits_ahead": {}, "readings": [], "journal": replica.pending(self.state, store.read(store.folder(self.state), "offsets.json", {}), loaded.value("hub.replica_batch")), "results": sent,
                    "wait": False}
        began = clock.elapsed()
        request = urllib.request.Request(loaded.value("hub.url").rstrip("/") + "/api/hub/poll", data=json.dumps(body).encode("utf-8"),
                                         method="POST", headers={"Authorization": f"Machine {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=loaded.value("hub.request_timeout")) as reply:
                answer = json.loads(reply.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise Revoked() from None
            raise
        if not isinstance(answer, dict):
            raise ValueError("the hub's answer is not an object")
        acks = answer.get("acks")
        journal_acks = acks.get("journal") if isinstance(acks, dict) else None
        if isinstance(journal_acks, dict):
            with store.locked(self.state) as folder:
                offsets = store.read(folder, "offsets.json", {})
                offsets.update({key: value for key, value in journal_acks.items()
                                if isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool) and value >= 0})
                store.write(folder, "offsets.json", offsets)
        with self.lock:
            done = {one["id"] for one in sent}
            self.results = [one for one in self.results if one["id"] not in done]
        return answer, began
