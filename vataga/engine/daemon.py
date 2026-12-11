"""`vataga engine daemon`: a separate process that keeps the queue, notices changes and moves workflows on.

It adds no second state store. What a task is doing is its journal and the facts (tracker, code host, git); the daemon
only decides *when* to call `run.step` for one task, which then decides under the task's own lock. What it keeps in memory
(which tasks it knows, which are woken, what it last saw) is rebuilt from the trackers and the journals when it starts. On
disk it keeps two small things under `<state>/daemon/` (`~/.local/state/vataga/daemon/`): `lock` (held while a daemon
runs: the second one is refused, and `engine answer` finds out whether to signal) and `wake/` (one empty file per task
named by an answer: the signal). The queue's order, mode and numbers are settings (`queue.*`, `daemon.*`).

Changes that wake a task, each naming one task:
- the poll (every `daemon.poll_interval`): for each workflow of the repository (`workflows`) the references its source finds
  (`starts_from`; with `starts_from_now` only what is newer than the starting point kept in journal 0). A reference not yet known,
  or an ended one found again with a new version, is woken; a known one whose version changed is read at once; a task whose facts (its
  status, state, head, PR, checks) differ from the last read; a task whose facts did not differ at its last read is read
  again only every `daemon.quiet_poll_interval` (a step of it, or a change, makes the next poll read it);
- an agent finished: its process is gone (looked at every `daemon.watch_interval`); a journal is read again only when its file changed, so a watch pass with nothing new reads no file and calls nothing outside;
- an inbox answer: `engine answer` writes the answer and a wake file instead of running a step when a daemon runs;
- a settings file changed: the settings are read again and every task is woken once, one after the other;
- a webhook delivery (`POST /api/hooks/<provider>`, `webhooks.py`: GitHub or Forgejo): the references the event concerns are woken at once (an event the
  registry does not know is one poll of its repository); a delivery id is handled once. A repository whose webhook is on
  (`webhooks.<provider>`) is polled only every `daemon.webhook_poll_interval`, the poll being the safety pass of the events; at start, and
  when the clock jumped more than twice that interval since the last poll (the machine slept), every repository is polled at once;
- the safety pass (every `daemon.safety_interval`): every task, whatever changed.

A woken task is stepped one step at a time: a step that did something wakes the task again, a wait or a question parks it,
a started agent holds its slot until the process exits. A slot is one of `queue.parallel`: a reference holds one per running
agent (a fork's branches count each), at least one while a step runs, unless its workflow has `takes_slot = false`. Begun references go first, then by `queue.workflow_order`. Tasks already begun go before queued ones; each group goes in `queue.order`, then as listed by the
tracker. `queue.mode`: `always`; `pause` (nothing new starts: a running task finishes the step it is in, i.e. its agent's
result is recorded, and the next step or branch of a fork waits); `schedule` (`always` inside the windows of `queue.schedule`, else `pause`).

An epic in the tracker's queue (a queue entry of kind `epic`: `Tracker.queue`) is its open tasks, in dependency order (`Tracker.blockers`,
ties by number); the epic itself is no task of the queue, and `queue.order` naming it places its tasks. A task waits while a blocker
has no open PR to stack on (`decide`), so the order of an epic is kept by the facts, not by the order of the steps.

Which cards make the queue is `queue.take` (`take.py`): every card in the queue status, or only those `queue.order` names. A
reference that has not begun starts only while the settings as they are pick it; a begun one goes on.

The daemon runs the code of its own checkout (`daemon.code_repository`: the repository whose base it runs from; unset = off).
It reads the checkout's commit at start, and at each poll the base head of that repository through the code host. When the
head differs and `daemon.restart_on_update` is on, no new step starts; once the running steps have ended (agents are not
waited for: they run on and are found again by their handles) the checkout is fast-forwarded to the base (`git fetch`, then
`git merge --ff-only`; a dirty or diverged checkout is the inbox entry `daemon: cannot update` of the journal `<repository>#0`,
and no restart) and the daemon exits with code 75, which the unit (`RestartForceExitStatus=75`) starts again.

A task whose step fails (is refused, or raises) `daemon.failures` times in a row gets one inbox entry (`<step>: gave up`,
options retry and stop) and no more tries; before that, a failure is tried again at the next poll, not at once.
"""
from .. import shipped
import fcntl
import os
import re
import shlex
import subprocess
import signal
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from urllib.parse import quote, unquote

from ..common import pathinstall, versions
from . import api, api_json, bridge, chat, events, funnel, inbox, notify, orphans, queue_tree, refs, run, settings, store, take, watch, webhooks
from .agent import FAILED, RUNNING
from .decisions import Ask, End, Step, Wait
from .journal import Journal, ReadOnly, state_root
from .rounds import begun, last_ended
from . import fleet as fleet_
from .fleet.ports import Elsewhere, Hold
from . import works_on
from .works_on import SOURCES, Found
from .ports import Epic, NotifyError, QueueEntry, blocked_reason
from .adapters import github

UNIT = "vataga-engine.service"
GAVE_UP = "gave up"
RATE_LIMITED = "GitHub rate limit"
IDLE = "the queue stands still"
RESTART_CODE = 75           # the daemon's exit when its code moved: `RestartForceExitStatus=75` of the unit starts it again
NOT_UPDATED = "daemon: cannot update"
STEPS_AT_MOST = 1000        # one tick never loops longer than this (a step that always leads to another)


class AlreadyRunning(Exception):
    """Another daemon holds the lock of this state."""


# ---- what is on disk: the lock and the wake files

def folder(state):
    return (Path(state) if state is not None else state_root()) / "daemon"


@contextmanager
def serving(state):
    """Hold the daemon's lock; `AlreadyRunning` when another daemon holds it."""
    path = folder(state) / "lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(f"engine: a daemon is already running (lock {path})") from None
        yield


def running(state):
    """Whether a daemon holds the lock now."""
    path = folder(state) / "lock"
    if not path.exists():
        return False
    with path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def wake(state, reference):
    """Signal the daemon that task `reference` (`<repository>#<task>`) has something new: an answer."""
    path = folder(state) / "wake" / quote(reference, safe="")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def wakes(state):
    """The tasks signalled and not yet taken, oldest first."""
    found = sorted((file.stat().st_mtime_ns, file.name) for file in (folder(state) / "wake").glob("*"))
    return [unquote(name) for _, name in found]


def take_wakes(state):
    names = wakes(state)
    for name in names:
        (folder(state) / "wake" / quote(name, safe="")).unlink(missing_ok=True)
    return names


# ---- the rules the daemon applies

def failures(entries, step):
    """How many times in a row `step` has failed at the end of the journal: refused (`aborted`), raised (`error`) or a
    `failed` result. Any other result, or an answer of the owner, starts the count again."""
    found = 0
    for entry in reversed(entries):
        if entry.get("source") == "owner":
            break
        if entry.get("aborted") == step or entry.get("error") == step or (entry.get("step") == step and entry.get("result") == FAILED):
            found += 1
        elif "step" in entry:
            break
    return found


def gave_up(entries):
    """The daemon's own open question (`<step>: gave up`): nothing is stepped until the owner answers it."""
    return inbox.held(inbox.open_ask(entries))


def in_window(now, windows):
    """Whether the time of `now` is inside one of the windows "HH:MM-HH:MM" (a window may pass midnight)."""
    minute = now.hour * 60 + now.minute
    for window in windows:
        (a, b), (c, d) = (map(int, part.split(":")) for part in window.split("-"))
        start, end = a * 60 + b, c * 60 + d
        if (start <= minute < end) if start <= end else (minute >= start or minute < end):
            return True
    return False


def rank(order, discovered):
    """`{reference: position}`: the owner's `order` first, then the others as discovered."""
    place = {reference: index for index, reference in enumerate(order)}
    return {reference: place.get(reference, len(order) + index) for index, reference in enumerate(discovered)}


def handles_of(entries):
    """The handle of the last start of each started and unfinished role step."""
    return [handles[-1] for started in run.unfinished(entries).values()
            if (handles := [e["handle"] for e in started if e.get("handle")])]


def agents_running(engine, handles):
    """How many of the agents of `handles` still run."""
    return sum(engine.agent.poll(handle) == RUNNING for handle in handles)


def agent_running(engine, entries):
    """Whether the agent of a started and unfinished role step still runs, by its handle."""
    return bool(agents_running(engine, handles_of(entries)))


def to_finish(engine, entries):
    """Whether a started step has no running agent: there is a result to record, or a step to run again."""
    return len(run.unfinished(entries)) > agents_running(engine, handles_of(entries))


# ---- the daemon's own code

class CannotUpdate(Exception):
    """The checkout cannot be fast-forwarded (dirty, diverged, or git failed); the message says why."""


class Checkout:
    """The git checkout the daemon's code runs from."""

    def __init__(self, folder=None):
        self.folder = Path(folder) if folder is not None else Path(__file__).resolve().parents[1]

    def git(self, *args):
        found = subprocess.run(["git", "-C", str(self.folder), *args], capture_output=True, text=True)
        if found.returncode:
            raise CannotUpdate((found.stderr or found.stdout).strip() or f"git {args[0]} failed")
        return found.stdout.strip()

    def head(self):
        """The commit of the code, or None when the package is not run from a git checkout (an installed wheel)."""
        try:
            self.git("ls-files", "--error-unmatch", "__init__.py")        # the folder's own files are tracked
            return self.git("rev-parse", "HEAD")
        except (CannotUpdate, OSError):
            return None

    def update(self, remote, base):
        """Fast-forward to `<remote>/<base>`; CannotUpdate on a dirty or diverged checkout."""
        if self.git("status", "--porcelain", "--untracked-files=no"):
            raise CannotUpdate("the checkout has uncommitted changes")
        self.git("fetch", remote, base)
        self.git("merge", "--ff-only", "FETCH_HEAD")


def starting_point(engine, workflow, create):
    """When the daemon first polled `workflow` of the repository (the `at` of its `started_from` entry in journal 0, written once);
    None when there is none and `create` is off."""
    notices = Journal(engine.repository, 0, engine.state)
    for entry in notices.read():
        if entry.get("started_from") == workflow:
            return entry["at"]
    return notices.append({"started_from": workflow, "source": "daemon"})["at"] if create else None


def find(engine, create, queue=None):
    """The references the workflows of the repository find through their sources, `[(Ref, version)]`, with the groups (epics) they name.
    `queue` is the poll's read of the tracker's queue (`works_on.QueueRead`, None when it failed); the sources of the queue take it. A workflow that starts from now and has no starting point yet is skipped when `create` is off, written when on."""
    loaded, found = engine.loaded, Found()
    for workflow in loaded.repository_value(engine.repository, "workflows"):
        value = lambda key: loaded.workflow_value(engine.repository, workflow, key)
        since = None
        if value("starts_from_now"):
            since = starting_point(engine, workflow, create)
            if since is None:
                continue
        source = SOURCES[value("starts_from")]
        got = source.find(engine, workflow, since, queue) if source.reads_queue else source.find(engine, workflow, since)
        found += got
        found.groups.update(getattr(got, "groups", {}))
        found.marks.update(getattr(got, "marks", {}))
        found.tasks.update(getattr(got, "tasks", {}))
    return found


# ---- the daemon

@dataclass
class Known:
    ref: refs.Ref
    fingerprint: object = None      # the facts as last read by the poll
    ended: bool = False
    read_at: float = 0.0            # when the poll last read its facts
    quiet: bool = False             # they did not differ at that read: the next read waits `daemon.quiet_poll_interval`
    version: str = ""               # the mark of change the source gave it at the last poll (a PR's update time): a new one is read at once, even when quiet
    held: tuple = ()                # what held it back (`facts.blocked`) at the poll's last read
    retry: bool = False             # try again at the next poll (a failure, or a wait that nothing outside will end)
    facts: object = None            # the facts of that read (`ports.Facts`): what the lists and reports show; None before the first read
    pr: object = None               # the open PR of the reference's branch at that read (`ports.Pr`), None when it has none
    confirmed_at: float = 0.0       # when a restart took the stored facts for current, the list row being the stored one: counts as a read for the quiet interval
    rested: bool = False            # the queue tree held it waiting at the last poll: no facts were read
    tokens: int = 1                 # the active branches at its last step: with several, it is stepped while an agent of it runs

    @property
    def repository(self):
        return self.ref.repository


def journal_class(entries, on_end, tags):
    """`ended` (the last round delivered or closed its task and was cleaned up: nothing to read), `cleaned` (cleaned up after its end, but
    it may be open: the tracker says) or `open`. By the tags of the nodes (`tags`: node -> its tags, as `Flow.tags`); no read."""
    end = last_ended(entries)
    if not any(e.get("step") == on_end and e.get("result") in ("ok", run.KEPT) for e in entries[end + 1:]):
        return "open"
    if end < 0:
        return "cleaned"
    for entry in entries[last_ended(entries[:end]) + 1:end]:
        if entry.get("result") == "ok" and tags(entry.get("step")) & {"closes", "delivers"}:
            return "ended"
    return "cleaned"


class Daemon:
    def __init__(self, machine_file, *, state=None, connect=run.connect, step=run.step, pool=None, clock=time.time,
                 now=datetime.now, log=print, load=lambda *args, **kw: settings.load(*args, shipped=shipped.DIR, **kw), checkout=None, funnel_run=funnel.execute,
                 notifier=None, stats=None, fleet=None):
        self.machine_file, self.state, self.connect, self.step = Path(machine_file), state, connect, step
        self.pool = pool or ThreadPoolExecutor(max_workers=32)
        self.clock, self.now, self.log, self.load = clock, now, log, load
        self.funnel_run = funnel_run
        self.stats = stats or github.STATS     # the GitHub requests of this process (see adapters/github.py)
        self.loaded = load(None, self.machine_file)
        self.fleet = fleet or fleet_.connect(self.loaded, state, machine_file)
        self.fleet_waits = {}
        bridge.LOG = log
        self.known, self.woken, self.busy, self.flying = {}, {}, {}, {}          # flying: reference -> how many of its agents run
        self.cache, self.discovered = {}, count()
        self.orphaned = orphans.expired(folder(state), self.loaded.value("daemon.orphan_grace"), self.clock)    # the last daemon was gone longer than the grace (read before this one writes its heartbeat)
        self.orphans_todo = None        # reference -> the handles found at the first watch that are still to be stopped (None: not looked yet)
        self.orphans_pending = {}      # references from the first watch awaiting a local orphan scan
        self.leftovers_done = False     # the folders left unscrubbed by a crash are scrubbed once, at the first watch
        self.handles = {}               # reference -> (the journal file's stamp, the handles of its unfinished steps): the watch reads a journal again only when it changed
        self.sequence = {}
        self.chatting = {}              # reference -> the future of a chat flush in the pool
        self.epics = {}                 # reference of an epic -> the references of its tasks, in dependency order
        self.paused_until, self.paused_in = None, None    # GitHub's reset time while the poll reads nothing, and the repository whose journal 0 shows the notice
        self.next_poll = 0.0
        self.polled_at = {}             # repository -> when it was last polled: a repository with its webhook on waits `daemon.webhook_poll_interval`
        self.last_poll = None           # when the poll last ran: a clock that jumped far past it means the machine slept
        self.hooks, self.hooks_lock = [], threading.Lock()      # the deliveries received and not yet handled: (event, delivery id, payload)
        self.deliveries = webhooks.Deliveries(folder(state) / "deliveries")
        self.event_log = None           # the event log (`serve` hands it over); made when a wake is first written without one
        self.next_safety = self.clock() + self.loaded.value("daemon.safety_interval")
        self.seen = self.signature()
        self.kick = threading.Event()
        self.checkout = checkout or Checkout()
        self.started_at = self.checkout.head()      # the commit of the code this daemon runs
        self.moved_to = None                        # the base head the code must be brought to: no new step starts
        self.failed_for = None                      # the base head the update was refused for (the entry is written once)
        self.exit_code = None
        self.keep_notifier = notifier is not None   # a notifier handed in stays
        self.notifier = notifier        # the Notify adapter of `telegram.via` (built at start, again after a change of `telegram.*`)
        self.tapped = False             # the notifier's taps are started
        self.sent = notify.Sent(state)
        self.inbox_changed = True       # a journal changed (or the daemon just started): the open questions are looked at again
        self.polled = False
        self.stored = store.load(state, log)    # `store.Stored`: what the last daemon read, shown until this one reads it again
        self.written = self.stored              # what facts.json holds
        self.listed_tasks = dict(self.stored.tasks)     # reference -> `store.Listed`: every task a queue list or an epic read showed
        self.queue_rows = {}            # repository -> the entries of its last queue read, None when that read failed
        self.trees = dict(self.stored.queues)       # repository -> `store.QueueTree`: the queue as last read, kept across restarts
        self.found = {}                 # repository -> the references its last find gave
        self.selected = {}              # repository -> `take.selection` its last find was made by
        self.by_order = set()           # the references last found because `queue.order` named them
        self.started = {}               # repository -> when a step of it last started (or when the daemon first saw it): the idle notice counts from there
        self.idle_open = set()          # the repositories whose journal 0 holds an open `IDLE` notice
        self.epic_snap = dict(self.stored.epics)    # reference of an epic -> `store.EpicEntry` as last shown: kept for `first_read` and `first_seen`, and until the tree holds the epic
        self.epic_where = {}            # reference of an epic -> (repository, the tracker's id of the epic), from the poll's queue read

    # settings

    def signature(self):
        """The modification time of every settings file that counts."""
        repo = settings.settings_repo(self.machine_file)
        files = [self.machine_file, self.machine_file.parent / settings.ENGINE_FILE]
        if repo is not None:
            files += [repo / settings.REPOSITORY_FOLDER / f"{name}.toml" for name in self.loaded.names("repositories")]
        return {str(file): file.stat().st_mtime_ns if file.exists() else None for file in files}

    def reload(self, force=False):
        """Read the settings again when a file changed (`force`: whatever the files' times say, as after the API's own edit)."""
        found = self.signature()
        if found == self.seen and not force:
            return
        self.seen = found
        try:
            loaded = self.load(None, self.machine_file)
            for repository in loaded.names("repositories"):
                self.load(repository, self.machine_file)
        except (settings.SettingsError, OSError) as error:
            self.log(f"engine: the settings changed but are not valid, the old ones stay: {error}")
            return
        telegram = lambda found: {key: value for key, value in found.values.items() if key.startswith("telegram.")}
        changed = telegram(loaded) != telegram(self.loaded)
        self.loaded, self.cache = loaded, {}
        for repository, picked_by in list(self.selected.items()):
            if take.selection(self.loaded_of(repository), repository) != picked_by:     # which cards are taken changed: read before the next pick
                self.polled_at.pop(repository, None)
                self.next_poll = self.clock()
        bridge.stop_changed(loaded)     # an adapter program whose `[adapters.<name>]` changed is started again by its next call
        if changed and self.notifier is not None and not self.keep_notifier:
            self.drop_notifier()
        self.inbox_changed = True
        self.log("settings changed: every task is woken")
        self.wake_all("settings changed")

    def engine(self, repository):
        if repository not in self.cache:
            try:
                self.cache[repository] = self.connect(self.load(repository, self.machine_file), repository)
            except Exception as error:      # a repository that cannot be reached must not stop the others
                self.log(f"engine: {repository}: {error}")
                return None
        return self.cache[repository]

    def served(self):
        """The repositories the daemon serves: those handed over to the engine (`engine = "new"`); the old code serves the rest."""
        return [name for name in self.loaded.names("repositories") if settings.handed_over(self.loaded, name)]

    def engines(self):
        found = {repository: self.engine(repository) for repository in self.served()}
        return {repository: engine for repository, engine in found.items() if engine is not None}

    def value(self, key):
        return self.loaded.value(key)

    # what is known

    def loaded_of(self, repository):
        """The settings of a repository as its engine has them (its settings repository layer included), else the machine's."""
        engine = self.engine(repository)
        return engine.loaded if engine is not None else self.loaded

    def add(self, ref, why):
        reference = ref.text()
        if reference not in self.known:
            self.known[reference] = Known(ref)
            if (before := self.stored.references.get(reference)) is not None and before.facts is not None:    # a restart: the lists keep what was read before it
                self.known[reference].facts, self.known[reference].pr, self.known[reference].read_at = before.facts, before.pr, before.read_at
                self.known[reference].held = before.facts.blocked
                if (task := before.facts.task) is not None:
                    self.known[reference].version = works_on.row_mark(task)    # the mark `tracker_queue` gives its row: an unchanged row is no news
                    # confirmed at a staggered moment of the last quiet interval, so the restored tasks do not all fall due in one tick
                    self.known[reference].confirmed_at = self.clock() - self.value("daemon.quiet_poll_interval") * (zlib.crc32(reference.encode()) % 1000) / 1000
            self.sequence[reference] = next(self.discovered)
            self.wake(reference, why)
        return self.known[reference]

    def wake(self, reference, why):
        if reference in self.known and not self.known[reference].ended:
            self.woken.setdefault(reference, why)

    def wake_all(self, why):
        for reference in list(self.known):
            self.wake(reference, why)

    def journal(self, engine, ref):
        root = self.fleet.root_of(ref.text())
        return ReadOnly(engine.repository, ref.name(), root) if root is not None else Journal(engine.repository, ref.name(), engine.state)

    def order(self):
        """The references of the tasks not ended, in the owner's order."""
        live = [r for r in self.known if not self.known[r].ended]
        place = rank(self.owner_order(), sorted(live, key=self.sequence.get))
        return sorted(live, key=place.get)

    def owner_order(self):
        """`queue.order` with each epic replaced by its tasks (`take.expanded`)."""
        return take.expanded(self.value("queue.order"), self.epics,
                             lambda repository: self.loaded_of(repository) if repository in self.served() else None)

    # the changes

    def code_base(self):
        """`(repository, base, remote)` of the code the daemon runs from, or None when the restart is off."""
        repository = self.value("daemon.code_repository")
        if not repository or not self.value("daemon.restart_on_update"):
            return None
        if self.started_at is None:
            return None
        base = self.loaded.value(f"repositories.{repository}.base")
        return repository, base, self.loaded.repository_value(repository, "remote")

    def look_at_code(self):
        """Read the base head of `code_repository`; when it differs from the commit the code started at, stop dispatching."""
        found = self.code_base()
        if found is None:
            return
        repository, base, remote = found
        engine = self.engine(repository)
        if engine is None:
            return
        try:
            base = base or engine.host.default_branch()
            head = engine.host.branch_head(base)
        except Exception as error:          # the host may fail in any way: the next poll looks again
            self.log(f"engine: {repository}: the code's base could not be read: {error}")
            return
        if head and head != self.started_at and head != self.moved_to:
            self.log(f"the code of {repository} moved to {head[:12]}: no new step starts; restarting when the running steps end")
        self.moved_to = head if head and head != self.started_at else None

    def update_code(self):
        """With no step running and the code moved: fast-forward the checkout and ask to exit with `RESTART_CODE`."""
        repository, base, remote = self.code_base() or (None, None, None)
        if repository is None or self.moved_to is None or self.busy:
            return
        engine = self.engine(repository)
        try:
            self.checkout.update(remote, base or engine.host.default_branch())
        except CannotUpdate as error:
            if self.failed_for != self.moved_to:
                self.failed_for = self.moved_to
                self.log(f"engine: {NOT_UPDATED}: {error}")
                Journal(repository, 0, engine.state).append(
                    {"asked": NOT_UPDATED, "options": {}, "head": self.moved_to, "reason": str(error), "source": "daemon"})
            self.moved_to = None            # no restart: dispatching goes on until the base moves again
            return
        notices = Journal(repository, 0, engine.state)
        if inbox.open_ask(notices.read()):          # an earlier refusal is over
            notices.append({"step": "daemon", "result": "updated", "head": self.moved_to, "source": "daemon"})
        self.log(f"the code is at {self.moved_to[:12]}: exiting with {RESTART_CODE} to start again on it")
        self.exit_code = RESTART_CODE
        self.kick.set()

    def pause_reads(self):
        """Whether the poll must read nothing: GitHub's `remaining` is under `daemon.rate_reserve` and its reset time is still to come.
        The inbox shows one notice with that time (in the first repository's journal 0) until the reads go on; steps that write are not held."""
        until = self.stats.paused_until(self.value("daemon.rate_reserve"))
        if until == self.paused_until:
            return until is not None
        engines = self.engines()
        if self.paused_until is not None and self.paused_in in engines:     # the pause is over (or its reset moved): the old notice is closed
            notices = Journal(self.paused_in, 0, engines[self.paused_in].state)
            if (ask := inbox.open_ask(notices.read())) and ask["asked"].startswith(RATE_LIMITED):
                notices.append({"step": "daemon", "result": "resumed", "source": "daemon"})
        self.paused_until, self.paused_in = until, next(iter(engines), None)
        if until is not None and self.paused_in is not None:
            at = datetime.fromtimestamp(until).astimezone().isoformat(timespec="seconds")
            Journal(self.paused_in, 0, engines[self.paused_in].state).append(
                {"asked": f"{RATE_LIMITED}: reads paused until {at}", "options": {}, "head": None,
                 "reason": f"GitHub has {self.stats.remaining} requests left (daemon.rate_reserve is {self.value('daemon.rate_reserve')})",
                 "source": "daemon"})
            self.log(f"engine: GitHub rate limit: reads paused until {at}")
        self.inbox_changed = True
        return until is not None

    def poll_interval(self, repository):
        """Seconds between two polls of the repository: `daemon.webhook_poll_interval` while its webhook is on, else `daemon.poll_interval`."""
        loaded = self.loaded_of(repository)
        provider = webhooks.provider_of(loaded, repository)
        on = provider is not None and loaded.repository_value(repository, f"webhooks.{provider}")
        return self.value("daemon.webhook_poll_interval" if on else "daemon.poll_interval")

    def poll(self, now=None, force=()):
        """Read every repository; with `now` (the tick's) only those whose interval has passed or that are in `force`, else all."""
        due, now = now is not None, self.clock() if now is None else now
        self.look_at_code()
        if self.pause_reads():
            return
        for repository, engine in self.engines().items():
            if due and repository not in force and repository in self.polled_at and now < self.polled_at[repository] + self.poll_interval(repository):
                continue
            self.polled_at[repository] = now
            try:
                self.poll_repository(repository, engine)
            except Exception as error:      # a tracker may fail in any way: the others are still read
                self.log(f"engine: {repository}: the poll failed: {error}")
        self.save_facts()

    def facts(self):
        """`{reference: store.Entry}` of what is known of each reference: this daemon's reads over the file's. Nothing is read."""
        found = {}
        for reference, known in sorted(list(self.known.items()), key=lambda one: self.sequence.get(one[0], 0)):
            before = self.stored.references.get(reference)
            found[reference] = before if known.facts is None and before is not None else store.Entry(known.facts, known.pr, known.read_at)
        return {**found, **{reference: entry for reference, entry in self.stored.references.items() if reference not in found}}

    def epics_stored(self):
        """`{reference of an epic: store.EpicEntry}`: the snapshots of the epics, derived from the queue trees; an epic the tree does not hold
        (yet) keeps the entry the file had. Nothing is read."""
        for reference, (repository, id) in self.epic_where.items():
            tree = self.trees.get(repository)
            node = tree.nodes.get(queue_tree.key(id)) if tree is not None else None
            if node is not None and node.epic:
                self.epic_snap[reference] = self.epic_entry(tree, node, id, self.epic_snap.get(reference))
        return dict(self.epic_snap)

    def epic_entry(self, tree, node, id, before):
        """The `store.EpicEntry` of the epic `node` of `tree`: its members as the tree holds them (a member the tree lacks is left out),
        `first_read` and each `first_seen` kept from `before`, the time the tree's read."""
        stamp = self.now().isoformat(timespec="seconds")
        seen = before.members if before is not None else {}
        numbers = [n for n in node.members if n in tree.nodes]
        members = {n: store.Member(tree.nodes[n].state, tree.nodes[n].title, seen[n].first_seen if n in seen else stamp) for n in sorted(numbers)}
        return store.EpicEntry(id, node.title, members, tuple(queue_tree.dependency_order(tree, numbers)), tree.read_at,
                               before.first_read if before is not None else stamp)

    def listed(self):
        """`{reference: store.Listed}`: the tasks the lists and the epics showed, kept after they leave. Nothing is read."""
        return dict(self.listed_tasks)

    def note_listed(self, reference, task):
        """Keep what a read of the queue list or of an epic showed of `task`: `first_listed` never changes, `last_listed` moves with each read."""
        stamp = self.now().isoformat(timespec="seconds")
        before = self.listed_tasks.get(reference)
        self.listed_tasks[reference] = store.Listed(task.title, tuple(task.labels), task.created,
                                                    before.first_listed if before is not None else stamp, stamp)

    def save_facts(self):
        """The file `<state>/daemon/facts.json`, after each poll (atomically): a restart or a CLI without a daemon lists from it."""
        found = store.Stored(self.facts(), self.epics_stored(), self.listed(), dict(self.trees))
        if found == self.written:
            return
        try:
            store.save(self.state, found)
            self.written = found
        except OSError as error:
            self.log(f"engine: facts.json was not written: {error}")

    def poll_repository(self, repository, engine):
        news, marked = self.discover(repository, engine) if self.fleet.discovers(repository) else ({}, set())
        with ExitStack() as window:
            for port in (engine.tracker, engine.host):      # a port that lists answers a single read from its lists of this poll (adapters/github.py)
                window.enter_context(getattr(port, "from_lists", nullcontext)())
            self.read_known(repository, engine, news, marked)

    def discover(self, repository, engine):
        """What the sources of the repository find: new references are known and woken, a changed version is noted. `(news, marked)`:
        reference -> whether its version changed, and the references that have a version."""
        picked_by = take.selection(engine.loaded, repository)
        found = find(engine, create=True, queue=self.read_poll_queue(engine, repository))
        self.epics.update(found.groups)
        for reference, (id, _) in found.marks.items():
            self.epic_where[reference] = (repository, id)
        for reference, task in found.tasks.items():
            self.note_listed(reference, task)
        news, marked = {}, set()
        for ref, version in found:
            known = self.known.get(ref.text())
            if known is None:
                known = self.add(ref, "queued")
            elif known.ended and known.version != version:
                known.ended = False         # found again changed: a new round may begin
                self.wake(ref.text(), "found again changed")
            news[ref.text()] = known.version != version
            if version:
                marked.add(ref.text())
            known.version = version
        found_refs = {ref for ref, _ in found}
        self.found[repository] = {ref.text() for ref in found_refs}
        self.selected[repository] = picked_by
        if picked_by[0] == take.ORDER:
            self.by_order |= self.found[repository]
        else:
            self.by_order -= self.found[repository]
        for name, journal_name in Journal.all(self.state):
            if name != repository:
                continue
            try:
                ref = refs.of_name(self.loaded_of(repository), repository, journal_name)
            except ValueError:      # a journal of no workflow of the settings: not the daemon's
                continue
            if ref not in found_refs and ref.text() not in self.known \
                    and refs.idle(self.loaded_of(repository), repository, ref, Journal(repository, journal_name, self.state).read()) is None:
                self.add_begun(engine, ref)         # a journal of a workflow that is not enabled starts nothing: the inbox shows it
        return news, marked

    # the epic snapshot

    def member_settled(self, reference, outcome, tags):
        """A step of a member that closes it (a node tagged `closes`; `tags`: node -> its tags) was journalled ok: it closes in the tree, which
        its epic's snapshot follows."""
        if outcome.result != "ok" or "closes" not in tags(getattr(outcome.decision, "name", None)):
            return
        repository, _, name = reference.partition("#")
        self.close_in_tree(repository, name)

    def close_in_tree(self, repository, name):
        """The engine closed task `name`: its node closes in the tree of `repository`, and the tasks that became free are woken, with no read."""
        tree, engine = self.trees.get(repository), self.engine(repository)
        if tree is None or engine is None or not name.isdigit() or int(name) not in tree.nodes:
            return
        self.trees[repository], freed = queue_tree.closed(tree, int(name))
        for number in freed:
            if (reference := works_on.member_text(engine, number)) is not None:
                self.wake(reference, "unblocked in the queue")

    def waits_in_tree(self, repository, engine, known):
        """Whether the tree of `repository` holds the task of `known` as an open task that is not free: it rests, nothing of it is read."""
        tree, name = self.trees.get(repository), known.ref.name()
        if tree is None or not name.isdigit() or works_on.member_text(engine, int(name)) != known.ref.text():
            return False
        node = tree.nodes.get(int(name))
        return node is not None and node.state == "open" and not node.epic and not node.outside and not queue_tree.free(tree, node.number)

    # the queue tree

    def read_queue(self, engine, repository):
        """Read the queue of `repository` into its tree and keep it: one `queue()`, one `epic_members` per epic entry, one `blockers` per
        node due, one `task` per outside blocker. A failed list or members read keeps the tree and logs; a failed `blockers` read keeps the
        node's old blockers. The whole tree is built again when `daemon.queue_refresh` seconds have passed."""
        tracker, now, old = engine.tracker, self.clock(), self.trees.get(repository)
        loaded, unnamed, unresolved = engine.loaded, [], []
        try:
            rows = tracker.queue()
            if take.mode(loaded, repository) == take.ORDER:
                named, unresolved = take.named(loaded, repository, tracker)
                entries, members = self.queue_entries(engine, named, old)
                unresolved += take.without_tasks(loaded, repository, entries, members)
                unnamed = take.not_named(loaded, repository, rows, members)
            else:
                entries, members = self.queue_entries(engine, rows, old)
        except Exception as error:      # a tracker may fail in any way: the tree stays
            self.log(f"engine: {repository}: the queue was not read: {error}")
            self.queue_rows[repository] = None
            return old
        rebuild = old is None or now >= old.read_at + (self.value("daemon.queue_refresh") or 1800)
        tree = queue_tree.build(entries, members, None if rebuild else old, now if rebuild else old.read_at)
        for number in queue_tree.blockers_due(tree):
            try:
                tree = queue_tree.with_blockers(tree, number, tracker.blockers(number))
            except Exception as error:
                self.log(f"engine: {repository}#{number}: the blockers were not read: {error}")
                if old is not None and number in old.nodes and old.nodes[number].blockers is not None:
                    # the old blockers stay with the old counts, so the next poll sees the row's counts changed and reads again
                    before = old.nodes[number]
                    kept = replace(tree.nodes[number], blockers=before.blockers, open_blockers=before.open_blockers,
                                   blockers_total=before.blockers_total)
                    tree = replace(tree, nodes={**tree.nodes, number: kept})
        for number in queue_tree.outside_due(tree):
            try:
                tree = queue_tree.with_outside(tree, tracker.task(number))
            except Exception as error:
                self.log(f"engine: {repository}#{number}: the blocker was not read: {error}")
        tree = replace(tree, unnamed=tuple(unnamed), unresolved=tuple(unresolved))
        self.trees[repository] = tree
        self.queue_rows[repository] = entries
        return tree

    def read_poll_queue(self, engine, repository):
        """The queue read once for this poll, for the sources: `works_on.QueueRead`, or None when the list or an epic's members could not be read
        (the tree stays and nothing is found from unread data). Read only when a workflow starts from the tracker's queue or from its epics."""
        loaded = engine.loaded
        if not any(loaded.workflow_value(repository, w, "starts_from") in ("tracker queue", "epics")
                   for w in loaded.repository_value(repository, "workflows")):
            return None
        tree = self.read_queue(engine, repository)
        return None if tree is None or self.queue_rows.get(repository) is None else works_on.QueueRead(tree, self.queue_rows[repository])

    def queue_entries(self, engine, entries, old):
        """`(entries, {epic id: its member rows})`: a task row that holds sub-tasks is an epic; a row that does not say is asked once
        and the answer kept on its node until the row's `updated` changes. Raises when a members read fails."""
        tracker, found, members = engine.tracker, [], {}
        for entry in entries:
            if entry.kind == "task":
                task, node = entry.task, (old.nodes.get(entry.task.number) if old is not None else None)
                if task.subtasks is None:
                    if node is not None and node.updated == task.updated:
                        is_epic = node.epic
                    else:
                        is_epic = bool(tracker.epic_tasks(str(task.number)))
                else:
                    is_epic = task.subtasks > 0
                if is_epic:
                    entry = QueueEntry("epic", epic=Epic(str(task.number), task.title, task.state, task.status, task.url, task.body, task.updated, task.labels))
            if entry.kind == "epic":
                rows = tracker.epic_members(entry.epic.id)
                members[entry.epic.id] = rows
                for task in rows:
                    if (reference := works_on.member_text(engine, task.number)) is not None:
                        self.note_listed(reference, task)
            found.append(entry)
        return found, members

    def read_known(self, repository, engine, news, marked):
        for reference, known in list(self.known.items()):
            if known.repository != repository or known.ended or reference in self.busy or reference in self.flying:
                continue
            unchanged = not news.get(reference) and self.clock() - max(known.read_at, known.confirmed_at) < self.value("daemon.quiet_poll_interval")
            # a listed entry that did not change is not read further (while it waits for no checks and no blocker, which the list does not show)
            listed = reference in marked and known.facts is not None and known.facts.checks != "pending" and not known.held
            waits = self.waits_in_tree(repository, engine, known)
            resting = unchanged and (known.quiet or listed) or waits
            if known.rested and not waits:
                self.wake(reference, "unblocked in the queue")      # freed by a close the engine did not make: the first read of its facts shows nothing changed
            known.rested = waits
            if not resting and self.changed(engine, known):
                self.wake(reference, "changed on the host")
            elif known.retry and not gave_up(self.journal(engine, known.ref).read()):
                self.wake(reference, "tried again")
            known.retry = False

    # webhooks

    def receive(self, event, delivery, payload, provider="github"):
        """A delivery of the code host `provider`, from the API's thread: kept for the next pass. False when its id was seen (a redelivery)."""
        if not self.deliveries.fresh(delivery):
            return False
        with self.hooks_lock:
            self.hooks.append((event, delivery, payload, provider))
        self.kick.set()
        return True

    def repository_named(self, full_name, provider="github"):
        """The served repository whose host is `provider` and whose repository there is `owner/name`, else None."""
        for repository in self.served():
            try:
                loaded = self.loaded_of(repository)
                if webhooks.provider_of(loaded, repository) == provider \
                        and webhooks.PROVIDERS[provider].slug_of(loaded, repository).lower() == full_name.lower():
                    return repository
            except Exception:       # a repository that is not on that host is not this one
                continue
        return None

    def read_hooks(self):
        with self.hooks_lock:
            batch, self.hooks = self.hooks, []
        for event, delivery, payload, provider in batch:
            try:
                self.handle_hook(event, delivery, payload, provider)
            except Exception as error:      # one delivery must not stop the others
                self.log(f"engine: the webhook {event} {delivery}: {error!r}")

    def handle_hook(self, event, delivery, payload, provider="github"):
        name = webhooks.repository_of(payload)
        repository = self.repository_named(name, provider) if name else None
        if repository is None:
            self.log(f"engine: the webhook {event} {delivery} is for {name!r}, which this daemon does not serve")
            return
        engine, found, loaded = self.engine(repository), webhooks.concerns(event, payload, provider), self.loaded_of(repository)
        reading = engine is not None and not self.pause_reads()
        if found.poll:
            self.record_wake(repository, None, event, delivery, "polled")
            if reading:
                self.poll_repository(repository, engine)
            return
        news = {}
        if found.discover and reading and (event not in webhooks.NODE_EVENTS or not self.read_nodes(repository, engine, found)) \
                and self.fleet.discovers(repository):
            try:
                news = self.discover(repository, engine)[0]
            except Exception as error:      # the sources failing must not drop the wake of the references the delivery names
                self.log(f"engine: {repository}: the webhook {event} {delivery}: the sources were not read: {error}")
        for reference, known in list(self.known.items()):
            if known.repository != repository or known.ended:
                continue
            works_on = loaded.workflow_value(repository, known.ref.workflow, "works_on")
            if news.get(reference) or webhooks.matches(found, works_on, known):
                known.quiet, known.read_at = False, 0.0         # its entry is not taken as resting at the next poll; the woken step reads fresh facts itself
                self.wake(reference, f"webhook {event}")
                self.record_wake(repository, reference, event, delivery, "woken")

    def read_nodes(self, repository, engine, found):
        """Read the tree nodes a delivery names, one read each: an epic's members, a task's row (and its blockers when its counts changed),
        a task's blockers. The tasks freed by a close are woken. A failed read keeps the node and logs. True when every named node
        is in the tree, False when a task has none: the list is read (the sources), which finds it."""
        tree, tracker = self.trees.get(repository), engine.tracker
        if tree is None:
            return False
        complete, fresh = True, set()
        for number in found.epics:
            node = tree.nodes.get(number)
            entries = self.queue_rows.get(repository)
            entry = next((e for e in entries or () if e.kind == "epic" and queue_tree.key(e.epic.id) == number), None)
            if node is None or not node.epic or entry is None:
                complete = False
                continue
            try:
                rows = tracker.epic_members(entry.epic.id)
            except Exception as error:
                self.log(f"engine: {repository}#{number}: the members were not read: {error}")
                continue
            fresh.update(row.number for row in rows)       # their rows came with the members
            built = queue_tree.build([entry], {entry.epic.id: rows}, tree, tree.read_at)      # only this epic: the other nodes are as the hooks left them
            mine = {number, *(row.number for row in rows)}
            tree = self.with_reads(repository, engine, replace(tree, nodes={**tree.nodes, **{n: v for n, v in built.nodes.items() if n in mine}}))
        for number in found.dependencies:
            if number not in tree.nodes:
                complete = False
                continue
            tree = self.with_reads(repository, engine, tree, [number])
        for number in found.tasks:
            if number in fresh:
                continue
            if number not in tree.nodes:
                complete = False
                continue
            try:
                task = tracker.task(number)
            except Exception as error:
                self.log(f"engine: {repository}#{number}: the task was not read: {error}")
                continue
            tree = self.with_reads(repository, engine, self.with_row(engine, tree, task))
        self.trees[repository] = tree
        return complete

    def with_row(self, engine, tree, task):
        """`tree` with the node of `task` as its row says; a task that closed closes in the tree and its freed dependents wake. The
        blockers stay while the row's counts are as they were."""
        node = tree.nodes[task.number]
        if node.epic:
            return tree
        if task.state == "closed" and node.state == "open":
            tree, freed = queue_tree.closed(tree, task.number)
            for number in freed:
                if (reference := works_on.member_text(engine, number)) is not None:
                    self.wake(reference, "unblocked in the queue")
            return tree
        keeps = task.blockers_total is not None and node.blockers_total == task.blockers_total and node.open_blockers == task.open_blockers
        node = replace(node, title=task.title, state=task.state, labels=tuple(task.labels), updated=task.updated,
                       open_blockers=task.open_blockers, blockers_total=task.blockers_total, blockers=node.blockers if keeps else None)
        return replace(tree, nodes={**tree.nodes, task.number: node})

    def with_reads(self, repository, engine, tree, forced=()):
        """`tree` with the blockers of the nodes due (and of `forced`) read, and the blockers outside it read once."""
        tracker = engine.tracker
        for number in [*queue_tree.blockers_due(tree), *(n for n in forced if n not in queue_tree.blockers_due(tree))]:
            try:
                blockers = tracker.blockers(number)
            except Exception as error:
                self.log(f"engine: {repository}#{number}: the blockers were not read: {error}")
                continue
            tree = queue_tree.with_blockers(tree, number, blockers)
            if number in forced:
                tree = replace(tree, nodes={**tree.nodes, number: replace(tree.nodes[number], open_blockers=len(blockers))})
        for number in queue_tree.outside_due(tree):
            try:
                tree = queue_tree.with_outside(tree, tracker.task(number))
            except Exception as error:
                self.log(f"engine: {repository}#{number}: the blocker was not read: {error}")
        return tree

    def record_wake(self, repository, reference, event, delivery, what):
        if self.event_log is None:
            self.event_log = events.Log(self.state, self.value("api.events_keep"))
        self.event_log.append("webhook", {"repository": repository, "ref": reference, "event": event, "delivery": delivery, "what": what})

    def add_begun(self, engine, ref):
        """A task with a journal the daemon has not met (it started): closed and cleaned up ones are left alone."""
        if not self.fleet.here(ref.text()) or not run.runs_something(engine, ref):
            return
        entries = self.journal(engine, ref).read()
        flow = run.workflow_of(engine, ref)
        kind = journal_class(entries, flow.on_end(), flow.tags)
        found = self.add(ref, "journal")
        if kind == "ended" or kind == "cleaned" and run.read(engine, ref, entries).closed:
            found.ended = True
            self.woken.pop(ref.text(), None)

    def changed(self, engine, known):
        """Whether the facts of the task differ from the last poll's; the first read changes nothing."""
        entries = self.journal(engine, known.ref).read()
        facts = run.read(engine, known.ref, entries)
        fingerprint = (run.works_on_of(engine, known.ref).fingerprint(facts), run.workflow_of(engine, known.ref).wakes(facts))
        before, known.fingerprint = known.fingerprint, fingerprint
        known.read_at = self.clock()
        known.facts, known.pr = facts, self.pr_of(engine, known, facts)
        known.held = facts.blocked
        known.quiet = before == fingerprint or before is None
        return before is not None and before != fingerprint

    def pr_of(self, engine, known, facts):
        """The PR of the reference's branch, read with its facts; the last one stays when the host cannot be asked now."""
        try:
            return run.pr_of(engine, known.ref, run.works_on_of(engine, known.ref).branch(engine, facts))
        except Exception as error:
            self.log(f"engine: {known.ref.text()}: no PR read: {error}")
            return known.pr

    def read_wakes(self):
        for reference in take_wakes(self.state):
            try:
                ref = refs.parse(self.loaded_of(reference.rpartition("#")[0]), reference)
            except ValueError as error:
                self.log(f"engine: a wake for {reference!r} is dropped: {error}")
                continue
            if ref.repository in self.served():
                self.add(ref, "answered")
                self.known[reference].ended = False
                self.woken[reference] = "inbox answer"

    def read_adapter_events(self):
        """The `changed` events the adapter programs sent (C4): each reference they name is woken as an inbox answer wakes it, with the reason
        `adapter <name>`; a repository is returned (it is polled at this tick). What names a repository the process does not serve is dropped."""
        polled = set()
        for process, params in bridge.take_changes():
            repository = params.get("repository")
            if isinstance(repository, str):
                if repository == process.repository and repository in self.served():
                    polled.add(repository)
                else:
                    self.log(f"engine: adapter {process.name}: the poll of {repository!r} is dropped: the process does not serve it")
            for reference in params.get("refs") or ():
                try:
                    ref = refs.parse(self.loaded_of(str(reference).rpartition("#")[0]), reference)
                except ValueError as error:
                    self.log(f"engine: adapter {process.name}: the reference {reference!r} is dropped: {error}")
                    continue
                if ref.repository != process.repository or ref.repository not in self.served():
                    self.log(f"engine: adapter {process.name}: the reference {reference!r} is dropped: the process does not serve {ref.repository}")
                    continue
                self.add(ref, "answered")
                self.known[reference].ended = False
                self.woken[reference] = f"adapter {process.name}"
        return polled

    def looked_at(self, engine, reference, ref):
        """`(the handles of the reference's unfinished steps, its open `stopping` entry or None)`; its journal is read only when the file changed since the last look."""
        path = self.journal(engine, ref).path
        try:
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            stamp = None
        if reference not in self.handles or self.handles[reference][0] != stamp:
            entries = self.journal(engine, ref).read() if stamp else []
            self.handles[reference] = (stamp, handles_of(entries), run.stopping_of(entries))
        return self.handles[reference][1:]

    def handles_in(self, engine, reference, ref):
        """The handles of the reference's unfinished steps."""
        return self.looked_at(engine, reference, ref)[0]

    def watch_agents(self):
        """A task with fewer running agents than before is woken: an agent's exit. A Stop of the owner is carried on first."""
        self.stop_orphans()
        self.finish_stops()
        self.scrub_leftovers()
        now = {}
        for reference, known in self.known.items():
            if not self.fleet.here(reference):
                continue
            engine = self.engine(known.repository)
            if known.ended or reference in self.busy or engine is None:
                continue
            handles = self.handles_in(engine, reference, known.ref)
            known.tokens = max(known.tokens, len(handles))      # a restarted daemon has stepped nothing: each unfinished start is a branch
            if count := agents_running(engine, handles):
                now[reference] = count
        for reference in sorted(r for r, before in self.flying.items()
                                if self.fleet.here(r) and r not in self.busy and now.get(r, 0) < before):
            self.wake(reference, "agent finished")
        self.flying = now | {r: count for r, count in self.flying.items() if r in self.busy}

    def stop_orphans(self):
        """After a daemon that was gone longer than `daemon.orphan_grace`: the unfinished runs found at the first watch (a snapshot of
        their handles, once) get the `stopping` entry of the engine (the reason `daemon gone`); `finish_stops` signals them and writes the
        stop. Runs this daemon starts later are not touched. A restart within the grace does nothing."""
        if not self.orphaned or (self.orphans_todo is None and not self.known):
            return
        if self.orphans_todo is None:
            self.orphans_todo = {}
            self.orphans_pending = dict.fromkeys(self.known)
        for reference in list(self.orphans_pending):
            if not self.fleet.here(reference):
                continue
            del self.orphans_pending[reference]
            known = self.known.get(reference)
            if known is None:
                continue
            engine = self.engine(known.repository)
            if known.ended or reference in self.busy or engine is None:
                continue
            try:
                if handles := inbox.orphaned_handles(engine, known.ref):
                    self.orphans_todo[reference] = handles
            except Exception as error:
                self.log(f"engine: reading the runs of {reference}: {error}")
        for reference, handles in list(self.orphans_todo.items()):
            if not self.fleet.here(reference):
                continue
            known = self.known.get(reference)
            engine = known and self.engine(known.repository)
            if engine is None:
                continue
            try:
                if inbox.stop_orphaned(engine, known.ref, handles):
                    self.log(f"engine: {reference}: its runs are stopped, the daemon was gone for longer than daemon.orphan_grace")
            except Exception as error:      # one task's journal must not stop the others; it is tried again
                self.log(f"engine: stopping the runs of {reference}: {error}")
                continue
            del self.orphans_todo[reference]

    def scrub_leftovers(self):
        """Once, after the references are known: the agent folders with a `hidden.json` and no `scrubbed` whose step no journal still waits on
        (a daemon that died between the run's end and its scrub) are scrubbed; their values cannot be verified, so the files are deleted."""
        if self.leftovers_done or not self.known:
            return
        engines = {id(e.agent): e for known in self.known.values()
                   if (e := self.engine(known.repository)) is not None}
        if not engines:
            return
        # Local journals can contain unfinished runs even when discovery is disabled or a task moved elsewhere.
        try:
            keep = {h for repository, name in Journal.all(self.state)
                    for h in handles_of(Journal(repository, name, self.state).read())}
        except Exception as error:      # unknown handles must remain safe until every journal can be read
            self.log(f"engine: reading journals for leftover cleanup: {error}")
            return
        self.leftovers_done = True
        for engine in engines.values():
            pending = getattr(engine.agent, "pending_scrubs", None)
            for handle in pending() if pending else ():
                if handle not in keep and engine.agent.poll(handle) != RUNNING and not engine.agent.scrub(handle, None):
                    self.log(f"engine: the folder of agent {handle} is not scrubbed yet")

    def finish_stops(self):
        """Every round with a `stopping` entry and no stop after it: its processes are signalled (SIGKILL after `daemon.stop_grace` from the
        entry's time); when every one is gone, the one stop entry is written, and the round ends."""
        for reference, known in list(self.known.items()):
            if not self.fleet.here(reference):
                continue
            engine = self.engine(known.repository)
            if engine is None or reference in self.busy or self.looked_at(engine, reference, known.ref)[1] is None:
                continue
            try:
                self.stop_round(engine, reference, known.ref)
            except Exception as error:      # one task's stop must not stop the others
                self.log(f"engine: stopping {reference}: {error}")

    def stop_round(self, engine, reference, ref):
        journal = self.journal(engine, ref)
        entries = journal.read()
        stopping = run.stopping_of(entries)
        if stopping is None:
            return
        force = self.clock() - datetime.fromisoformat(stopping["at"]).timestamp() > self.value("daemon.stop_grace")
        found = run.stop_handles(engine, entries, stopping, force)
        if any(state != "gone" for state in found):
            if "unknown" in found:
                self.log(f"engine: {reference}: cannot confirm that its processes stopped")
            return
        if not run.scrub_stopped(engine, entries, stopping):
            return              # the terminal entry (and the cleanup after it) wait for every folder to be scrubbed
        with run.locked(journal.path.with_suffix(".lock")) as free:
            if not free or run.stopping_of(journal.read()) is None:
                return
            gone = stopping.get("reason") == orphans.REASON
            journal.append({"action": "stop", "aborted": [item["step"] for item in stopping["stopping"]],
                            "reason": orphans.REASON if gone else "stopped by the owner", "source": "engine" if gone else "owner"})
        self.wake(reference, orphans.REASON if gone else "stopped by the owner")

    # the steps

    def may_start(self):
        mode = self.value("queue.mode")
        return mode == "always" or (mode == "schedule" and in_window(self.now(), self.value("queue.schedule")))

    def takes_slot(self, reference):
        """Whether a step of the reference holds one of `queue.parallel`'s slots (its workflow's `takes_slot`)."""
        ref = self.known[reference].ref
        return self.loaded_of(ref.repository).workflow_value(ref.repository, ref.workflow, "takes_slot", True)

    def free_slots(self):
        """`queue.parallel` less the running agents; a reference with a step running holds at least one."""
        return self.value("queue.parallel") - sum(max(self.flying.get(r, 0), int(r in self.busy))
                                                  for r in set(self.busy) | set(self.flying) if self.takes_slot(r))

    def sort_key(self, reference, begun, place):
        """Begun references first; then those the owner named in `queue.order`; then by `queue.workflow_order`, each as discovered."""
        order = self.value("queue.workflow_order")
        workflow = self.known[reference].ref.workflow
        named = reference in self.owner_order()
        return (not begun, not named, 0 if named else order.index(workflow) if workflow in order else len(order), place[reference])

    def passed_over(self, known):
        """Whether a reference that has not begun is a card `queue.take` does not pick now: the next pick follows the settings as they are,
        so a card picked by other settings (or not read since they changed) does not start."""
        repository, reference = known.repository, known.ref.text()
        loaded = self.loaded_of(repository)
        if not take.from_queue(loaded, repository, known.ref.workflow):
            return False
        now, picked_by = take.selection(loaded, repository), self.selected.get(repository)
        if picked_by is not None and now != picked_by:
            return True
        return reference not in self.found.get(repository, ()) and (now[0] == take.ORDER or reference in self.by_order)

    def dispatch(self):
        """Start the steps the queue lets start now; how many were started."""
        slots = self.free_slots()
        allowed = self.may_start() and self.moved_to is None
        for reference in [r for r in self.woken if r in self.flying and self.known[r].tokens <= 1]:
            del self.woken[reference]       # its agent runs: the step would only wait
        entries = {}
        for reference in self.woken:
            if slots <= 0 and self.takes_slot(reference) and self.fleet.here(reference):
                continue                    # no slot: it cannot start, and its journal need not be read again each pass
            known = self.known[reference]
            engine = self.engine(known.repository)
            if engine is not None:
                entries[reference] = self.journal(engine, known.ref).read()
        place = rank(self.owner_order(), sorted(self.known, key=self.sequence.get))
        started = 0
        for reference in sorted(entries, key=lambda r: self.sort_key(r, bool(entries[r]), place)):
            known = self.known[reference]
            if known.ended or gave_up(entries[reference]):
                del self.woken[reference]
                self.fleet_waits.pop(reference, None)
                continue
            if reference in self.busy:
                continue
            if not (allowed or to_finish(self.engine(known.repository), entries[reference])):
                continue                    # stays woken: starting is held
            placement = self.fleet.place(self, reference, bool(entries[reference]))
            if isinstance(placement, Hold):
                if self.fleet_waits.get(reference) != placement.reason:
                    self.log(f"{reference}: wait {placement.reason}")
                    self.fleet_waits[reference] = placement.reason
                continue
            self.fleet_waits.pop(reference, None)
            needs_slot = 0 if isinstance(placement, Elsewhere) else self.takes_slot(reference)
            if slots <= 0 and needs_slot:
                continue                    # stays woken until a slot is free
            if not entries[reference] and self.passed_over(known):
                continue                    # stays woken: a later pick may take it
            if not entries[reference] and self.blocked(known):
                del self.woken[reference]   # held back by its blockers: no slot; the poll wakes it when they change
                continue
            if isinstance(placement, Elsewhere):
                self.fleet.send(self, reference, placement)
                del self.woken[reference]
                continue
            self.log(f"{reference}: step ({self.woken.pop(reference)})")
            engine = self.cache[known.repository]
            future = self.pool.submit(self.step, engine if allowed else replace(engine, hold=True), known.ref)
            future.add_done_callback(lambda _: self.kick.set())
            self.busy[reference] = future
            slots -= needs_slot
            started += 1
            self.moving(known.repository)
        return started

    def moving(self, repository):
        """A step of the repository started: the idle clock begins again, and an open `IDLE` notice is closed."""
        self.started[repository] = self.clock()
        if repository in self.idle_open:
            self.idle_open.discard(repository)
            engine = self.engine(repository)
            if engine is not None:
                notices = Journal(repository, 0, engine.state)
                if (ask := inbox.open_ask(notices.read())) and ask["asked"].startswith(IDLE):
                    notices.append({"step": "daemon", "result": "moving", "source": "daemon"})
                    self.inbox_changed = True

    def could_start(self, repository, engine):
        """Whether the last find of the repository gave a task `dispatch` could start: woken, or never begun (a begun task rests on an
        event the poll reports, not on a slot); not ended, not given up, not asking the owner, not held back by blockers, no step running."""
        for reference in self.found.get(repository, ()):
            if not self.fleet.here(reference):
                continue
            known = self.known.get(reference)
            if known is None or known.ended or reference in self.busy or reference in self.flying or known.held:
                continue
            if self.waits_in_tree(repository, engine, known):
                continue
            entries = self.journal(engine, known.ref).read()
            if (reference in self.woken or not entries) and not gave_up(entries) and not inbox.held(inbox.open_ask(entries)):
                return True
        return False

    def watch_idle(self, now):
        """Per repository: a free slot, a task that could start, starting allowed, and no start for `daemon.idle_notice` seconds: one inbox
        notice in the repository's journal 0 (closed when a task of the repository starts)."""
        limit = self.value("daemon.idle_notice")
        if limit <= 0 or not self.may_start() or self.moved_to is not None or self.paused_until is not None:
            return
        if self.free_slots() <= 0:
            return
        for repository, engine in self.engines().items():
            if now - self.started.setdefault(repository, now) < limit or repository in self.idle_open:
                continue
            notices = Journal(repository, 0, engine.state)
            if (ask := inbox.open_ask(notices.read())) and ask["asked"].startswith(IDLE):
                self.idle_open.add(repository)      # a notice of an earlier daemon is still open
                continue
            if not self.could_start(repository, engine):
                continue
            seconds = int(now - self.started[repository])
            notices.append({"asked": f"{IDLE}: nothing has started for {seconds} seconds", "options": {}, "head": None,
                            "reason": f"a slot is free and a task could start, but none has started for {seconds} seconds (daemon.idle_notice is {limit})",
                            "source": "daemon"})
            self.idle_open.add(repository)
            self.log(f"engine: {repository}: {IDLE}: nothing has started for {seconds} seconds")
            self.inbox_changed = True

    def blocked(self, known):
        """Whether a task that has not begun is held back by its blockers (`facts.blocked`); logged as the wait it is."""
        if known.read_at:
            held = known.held       # what the poll's read of this reference found: not read again for each woken pass
        else:
            try:
                held = run.read(self.engine(known.repository), known.ref).blocked
            except Exception:
                return False        # not read: the step reads it again and fails or waits on its own
        if held:
            self.log(f"{known.ref.text()}: wait {blocked_reason(held)}")
        return bool(held)

    def harvest(self):
        for reference, future in list(self.busy.items()):
            if future.done():
                del self.busy[reference]
                try:
                    outcome = future.result()
                    if outcome.result is not None:
                        self.known[reference].quiet = False     # the step did something that may have moved the facts: the next poll reads them
                    self.settle(reference, outcome)
                except Exception as error:      # the step raised: not an outcome
                    self.known[reference].quiet = False
                    self.failed(reference, error)
                self.flush_chat(self.known[reference].ref)
        for reference, future in list(self.chatting.items()):
            if future.done():
                del self.chatting[reference]
                if future.exception() is not None:
                    self.log(f"engine: {reference}: the chat flush failed: {future.exception()!r}")

    def flush_chat(self, ref):
        """Send the owner's queued messages of a reference whose role is not running (after its step, and at start); in the pool."""
        reference, engine = ref.text(), self.engine(ref.repository)
        if not self.fleet.here(reference) or engine is None or reference in self.chatting:
            return
        try:
            if not chat.pending(engine, ref) or chat.running(engine, ref):
                return
        except (OSError, ValueError) as error:
            self.log(f"engine: {reference}: the chat outbox is not read: {error}")
            return
        future = self.pool.submit(chat.flush, engine, ref)
        future.add_done_callback(lambda _: self.kick.set())
        self.chatting[reference] = future

    def flush_chats(self):
        """At start: the messages a stopped daemon left (queued, or sending without a reply) are sent now, or when their role ends."""
        for repository, name in chat.outboxes(self.state):
            if repository not in self.served():
                continue
            try:
                self.flush_chat(refs.of_name(self.loaded_of(repository), repository, name))
            except ValueError:      # an outbox of no workflow of the settings
                continue

    def settle(self, reference, outcome):
        known = self.known[reference]
        engine = self.engine(known.repository)
        decision = outcome.decision
        self.log(f"{reference}: {run.render(outcome)}")
        self.member_settled(reference, outcome, run.workflow_of(engine, known.ref).tags)
        if isinstance(decision, End):
            known.ended = True
            return
        known.tokens = outcome.tokens or known.tokens
        running = agents_running(engine, handles_of(self.journal(engine, known.ref).read()))
        # another branch to go on with: one stays launchable, or this one recorded a result; a wait or a refusal does not repeat itself
        if outcome.result is not None and (outcome.more or outcome.result != "started" and outcome.tokens > 1):
            self.wake(reference, "next branch")
        # fewer than before plus the one just started: an agent exited while the step ran, and the watch passes a busy reference by
        if (before := self.flying.get(reference, 0)) and running < before + (outcome.result == "started"):
            self.wake(reference, "agent finished")
        if running:
            self.flying[reference] = running
            return
        self.flying.pop(reference, None)
        if isinstance(decision, (Ask, Wait)):
            known.retry = isinstance(decision, Wait) and bool(outcome.note)      # a wait for a model, or for a busy lock
        elif outcome.result is None or (outcome.result == FAILED and "retries" in run.workflow_of(engine, known.ref).tags(decision.name)):
            self.fail(reference, decision.name, outcome.note or outcome.result or "refused")      # refused, or a step the registry has tried again: counted
        else:
            self.wake(reference, "next step")

    def failed(self, reference, error):
        known = self.known[reference]
        engine = self.engine(known.repository)
        journal = self.journal(engine, known.ref)
        begun = list(run.unfinished(journal.read()))
        self.log(f"engine: {reference}: the step raised: {error!r}")
        if begun:
            node, token = begun[-1]
            journal.append({"error": node, "reason": repr(error), "source": "daemon", **({"token": token} if token else {})})
            self.fail(reference, node, repr(error))
        else:
            known.retry = True      # before any step began (a read failed): tried again at the next poll

    def fail(self, reference, step, reason):
        """A step failed: tried again at the next poll, until it has failed `daemon.failures` times in a row."""
        known = self.known[reference]
        engine = self.engine(known.repository)
        journal = self.journal(engine, known.ref)
        try:
            with inbox.step_lock(journal, self.value("inbox.answer_wait")):     # the same lock an answer takes
                entries = journal.read()
                if failures(entries, step) >= self.value("daemon.failures") and not gave_up(entries):
                    head = next((e["head"] for e in reversed(entries) if e.get("head")), None)
                    journal.append({"asked": f"{step}: {GAVE_UP}", "options": {}, "head": head, "reason": reason, "source": "daemon"})
                    self.log(f"{reference}: {step} failed {failures(entries, step)} times in a row: in the inbox")
                    return
        except inbox.AnswerError:       # busy: a step or an answer holds the task; tried again at the next poll
            pass
        known.retry = True

    # one pass

    def tick(self):
        """Notice every change once and start the steps the queue lets start."""
        self.reload()
        self.connect_notifier()
        now = self.clock()
        asked = self.read_adapter_events()
        if self.last_poll is not None and now - self.last_poll > 2 * self.value("daemon.webhook_poll_interval"):
            self.log("engine: the clock jumped (the machine slept?): every repository is polled")
            self.polled_at.clear()
            self.next_poll = now
        if now >= self.next_poll:
            self.next_poll = now + self.value("daemon.poll_interval")
            self.last_poll = now
            self.poll(now, asked)
            self.inbox_changed = True
            if (took := self.clock() - now) > self.value("daemon.poll_interval"):
                self.log(f"engine: the poll took {took:.0f}s (daemon.poll_interval is {self.value('daemon.poll_interval')}s); GitHub requests of the last hour: {self.stats.counts()}")
        elif asked:
            self.poll(now, asked)
            self.inbox_changed = True
        if now >= self.next_safety:
            self.next_safety = now + self.value("daemon.safety_interval")
            self.wake_all("safety pass")
        self.read_wakes()
        self.read_hooks()
        self.fleet.tick(self)
        self.watch_agents()
        for _ in range(STEPS_AT_MOST):
            self.harvest()
            if not self.dispatch():
                break
        self.watch_idle(self.clock())
        self.update_code()
        self.notify_owner()
        orphans.beat(folder(self.state), self.clock)

    def watched(self, batch):
        """The event log watcher saw new journal lines (any process wrote them): look at the questions now, not at the next poll."""
        self.inbox_changed = True
        self.kick.set()

    def still_open(self, qid):
        reference, _, _ = qid.rpartition("@")
        repository, _, name = reference.rpartition("#")
        return qid in inbox.qids_of(reference, Journal(repository, name, self.state).read())

    def drop_notifier(self):
        """Forget the notifier (a new one is built on the next pass); a poll thread of the old one is told to stop."""
        stop = getattr(self.notifier, "stop", None)
        if stop:
            stop()
        self.notifier, self.tapped = None, False

    def connect_notifier(self):
        """Connect the notifier of `telegram.via` and start its taps (the menu button with them), once; a failure is logged and
        tried again at the next tick."""
        if not self.fleet.notifies() or self.tapped or not notify.ready(self.loaded):
            return
        try:
            found = self.notifier or notify.connect(self.loaded, self.log, answer=self.answer_tap, sent=self.sent, items=self.open_item)
            found.taps(self.value("telegram.poll_timeout"))
        except (NotifyError, OSError) as error:
            self.log(f"engine: notifications: {error}")
            return
        self.notifier, self.tapped = found, True

    def open_item(self, qid):
        """The `ItemJson` of the open question `qid`, or None when it is not open (what a tap is checked against)."""
        return next((one for one in api_json.items(self.state, self.engines().get, self.facts().get) if one["qid"] == qid), None)

    def answer_tap(self, qid, option, user):
        """What an adapter's tap does (C3, C4): `option` is a choice key (`a:<id>`: `inbox.record_choice`; `c:<n>`: `inbox.record_custom`; `e:<option>`: `inbox.answer_qid`) or
        an engine option as it is (a bridge adapter); `ok`, or `already answered`."""
        repository = qid.rpartition("@")[0].rpartition("#")[0]
        engine = self.engine(repository)
        if engine is None:
            raise inbox.AnswerError(f"{repository} is not served")
        try:
            if option.startswith("a:"):
                inbox.record_choice(engine, qid, option[2:], None)
            elif option.startswith("c:"):
                inbox.record_custom(engine, qid, option)
            else:
                inbox.answer_qid(engine, qid, option[2:] if option.startswith("e:") else option)
        except inbox.AnswerError as error:
            if str(error) == "already answered":
                return str(error)
            raise
        return "ok"

    def notify_owner(self):
        """After a tick that saw a journal change or a poll: tell the owner of the questions due (`notify.due`), once each."""
        if not self.fleet.notifies() or not self.inbox_changed or not notify.ready(self.loaded):
            return
        self.connect_notifier()
        if not self.tapped:
            return              # not connected: inbox_changed stays, the next tick tries again
        self.inbox_changed = False
        try:
            notify.run(self.loaded, self.notifier, self.sent, api_json.items(self.state, self.engines().get, self.facts().get), self.now(),
                       self.log, self.still_open)
        except (NotifyError, OSError) as error:
            self.log(f"engine: notifications: {error}")

    def reconcile_funnel(self):
        """Make the Tailscale Funnel what `funnel.enabled` says; a failing `tailscale` is logged, never stops the queue."""
        try:
            done = funnel.reconcile(self.loaded, self.funnel_run)
        except (OSError, subprocess.SubprocessError) as error:
            self.log(f"engine: the Funnel is not reconciled: {error}")
            return
        if done.returncode:
            self.log(f"engine: the Funnel is not reconciled: {(done.stderr or done.stdout or '').strip()[:200]}")

    def serve(self, stop):
        log = self.event_log = events.Log(self.state, self.value("api.events_keep"))
        stopped = threading.Event()
        watcher = threading.Thread(target=watch.run, daemon=True, name="events", args=(
            watch.Watcher(self.state), log, stopped, self.value("api.watch_interval"), self.log, self.watched))
        watcher.start()
        server = api.Server(self, self.loaded, log=log)
        try:
            server.start()
        except OSError as error:        # the API is not the daemon's work: a taken port must not stop the queue
            self.log(f"engine: the API is not started: {error}")
            server = None
        self.reconcile_funnel()
        self.flush_chats()
        self.connect_notifier()
        self.fleet.start(self)
        while not stop.is_set() and self.exit_code is None:
            try:
                self.tick()
            except Exception as error:      # the daemon outlives any one failing pass
                self.log(f"engine: {error!r}")
            self.kick.wait(self.value("daemon.watch_interval"))
            self.kick.clear()
        self.fleet.stop()
        orphans.beat(folder(self.state), self.clock)        # the grace of `daemon.orphan_grace` counts from here
        if server is not None:
            server.stop()
        stopped.set()
        watcher.join()
        self.pool.shutdown(wait=True)


# ---- the commands

def unit_text(machine_file, python=None, path=None, clone=None):
    """The user systemd unit: the daemon of this machine's settings, restarted on failure. Agents run in their own
    session and outlive a restart (`KillMode=process`): the new daemon finds them by their handles. `python` is the
    `daemon.python` setting (a name is looked up on the path outside virtual environments); `PYTHONPATH` names the clone,
    so any interpreter of the supported version imports the engine. The default clone is the source the install
    recorded: the running code may be a `versions/<commit>` directory that pruning removes."""
    python = pathinstall.stable_python(python or "python3", path)
    clone = Path(clone) if clone else versions.source_of() or Path(__file__).resolve().parents[2]
    path = (os.environ.get("PATH", "") if path is None else path).replace("%", "%%")
    command = " ".join(shlex.quote(word) for word in (python, "-m", "vataga", "--config", str(machine_file), "engine", "daemon"))
    return "\n".join([
        "[Unit]", "Description=vataga engine daemon: keeps the queue and moves workflows on", "After=network-online.target", "",
        "[Service]", "Type=simple", f"Environment=PATH={path}",
        f"Environment=PYTHONPATH={str(clone).replace('%', '%%')}", f"ExecStart={command.replace('%', '%%')}",
        "Restart=on-failure", "RestartForceExitStatus=75", "RestartSec=10", "KillMode=process", "",
        "[Install]", "WantedBy=default.target", ""])


def unit_dir():
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "systemd" / "user"


def install(machine_file, directory=None):
    """Write the unit file; nothing is enabled or started. Returns the file."""
    file = Path(directory) / UNIT if directory else unit_dir() / UNIT
    file.parent.mkdir(parents=True, exist_ok=True)
    machine_file = Path(machine_file).expanduser().resolve()
    file.write_text(unit_text(machine_file, settings.load(None, machine_file, shipped=shipped.DIR).value("daemon.python")))
    return file


def run_daemon(machine_file, log=print):
    """Serve in the foreground until SIGTERM or SIGINT, or until the code moved; the exit code (0, or `RESTART_CODE`).
    AlreadyRunning when another daemon holds the lock."""
    found = Daemon(machine_file, log=lambda text: log(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}"))
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: (stop.set(), found.kick.set()))
    with serving(found.state):
        found.log(f"daemon started: mode {found.value('queue.mode')}, parallel {found.value('queue.parallel')}, "
                  f"repositories {', '.join(found.served()) or 'none'}")
        orphans.spawn(machine_file, found.state)       # a watcher of its own: it stops the runs when no daemon is back in `daemon.orphan_grace`
        found.log(f"daemon code at {found.started_at or 'no git checkout (no restart on update)'}")
        try:
            found.serve(stop)
        finally:
            bridge.stop_all()
        found.log("daemon stopped")
    return found.exit_code or 0


@dataclass(frozen=True)
class Row:
    reference: str
    title: str
    step: str                   # queued | what the workflow is at | "" (no stored facts, a stored title)
    state: str                  # running | asks the owner | waiting | queued
    since: str                  # when the task's journal last changed ("" before it has one)
    last_output: str
    pr: str
    workflow: str = ""          # the reference's workflow, id and number (C2)
    id: str = ""
    number: int | None = None
    kind: str = "queued"        # now (begun) | queued | done (delivered this week)
    epic: dict | None = None    # the epic of the task (`placed`): {ref, title, done, all, read: True} | {ref, read: False} | None
    position: int | None = None # its place in the epic snapshot's order, from 1


def at_text(entries):
    stamp = entries[-1].get("at") if entries else None
    return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M") if stamp else ""


def step_of(engine, ref, entries, facts=None):
    """What the task's workflow is at, from the facts and the journal (the same replay a step does)."""
    if not entries:
        return "queued"
    asked = inbox.open_ask(entries)
    if inbox.held(asked):
        return f"asks: {asked['asked']}"
    facts = facts or run.read(engine, ref, entries)
    flow = run.flow_of(engine, ref, entries)
    if isinstance(flow, run.Outcome):
        return f"waits: {flow.decision.step}"
    decision = flow.decisions(facts, entries)[0]
    if isinstance(decision, Step):
        return decision.name
    if isinstance(decision, End):
        return f"ended: {decision.reason}"
    return ("asks: " if isinstance(decision, Ask) else "waits: ") + decision.step


def tree_node(ref, stored):
    """The stored queue tree node of `ref`; None when no tree holds it."""
    tree = stored.queues.get(ref.repository)
    return tree.nodes.get(int(ref.id)) if tree is not None and ref.id.isdigit() else None


def stored_title(ref, stored):
    """The title of `ref` in the stored lists: the task list's, else the queue tree node's; "" when neither has one."""
    listed, node = stored.tasks.get(ref.text()), tree_node(ref, stored)
    return (listed.title if listed is not None else "") or (node.title if node is not None else "")


def work_ended(ref, entries, flow, known, stored):
    """Whether the journal of `ref` holds no work: its last round ended and was cleaned up; or it was cleaned up and the stored facts say the task is
    closed, or (no facts) its queue tree node says closed, or no queue lists it at all. Nothing is read."""
    on_end = flow.on_end()
    kind = journal_class(entries, on_end, flow.tags)
    if kind == "open":
        return False
    cleaned = max(i for i, e in enumerate(entries) if e.get("step") == on_end and e.get("result") in ("ok", run.KEPT))
    if begun(entries[cleaned + 1:], on_end):      # a round began after the cleanup: the work is open again
        return False
    if kind == "ended":
        return True
    if known is not None:
        return bool(known.closed)
    node = tree_node(ref, stored)
    if node is not None:
        return node.state == "closed"
    return ref.text() not in stored.tasks


def task_rows(loaded, engines, state, facts):
    """A row for each task of `facts` (`{reference: store.Entry}`, the daemon's) and of the journals that is not closed and whose work has not ended
    (`work_ended`), in the owner's order. Nothing is read from the tracker or the code host: a reference with no stored read takes its title from the
    stored lists (`stored_title`) and has no step; with no title there either it shows `not read yet`."""
    found, epics = {}, {}
    stored = store.load(state)
    for repository, engine in engines.items():
        epics.update(take.groups(engine.loaded, repository, stored.queues.get(repository)))
        wanted = []
        for reference in facts:
            try:
                ref = refs.parse(loaded, reference)
            except ValueError:
                continue
            if ref.repository == repository:
                wanted.append(ref)
        for name in (n for r, n in Journal.all(state) if r == repository):
            try:
                ref = refs.of_name(loaded, repository, name)
            except ValueError:      # a journal of no workflow of the settings
                continue
            if ref not in wanted and run.runs_something(engine, ref):
                wanted.append(ref)
        by_order = take.mode(engine.loaded, repository) == take.ORDER
        taken = take.taken_ids(engine.loaded, repository, stored.queues.get(repository)) if by_order else set()
        for ref in wanted:
            entries = Journal(repository, ref.name(), engine.state).listed()
            if by_order and not entries and ref.id not in taken and take.from_queue(engine.loaded, repository, ref.workflow):
                continue            # not picked: it is no task of the queue (a card in the queue status shows as "not in the order")
            entry = facts.get(ref.text())
            known = entry.facts if entry is not None else None
            if known is not None and known.closed or work_ended(ref, entries, run.workflow_of(engine, ref), known, stored):
                continue
            asked = inbox.open_ask(entries)
            state_name = ("running" if agent_running(engine, entries) else "asks the owner" if inbox.held(asked)
                          else "waiting" if entries else "queued")
            if known is None:
                listed = stored_title(ref, stored)
                title, step, pr = listed or ref.name(), "" if listed else store.NOT_READ, "none"
            else:
                pull = entry.pr
                title, step, pr = known.title, step_of(engine, ref, entries, known), pull.url if pull else "none"
            found[ref.text()] = (bool(entries), Row(
                ref.text(), title, step, state_name, at_text(entries),
                inbox.last_output(engine, entries), pr, ref.workflow, ref.id, api_json.number_of(loaded, ref),
                "now" if entries else "queued"))
    order = take.expanded(loaded.value("queue.order"), epics, lambda repository: engines[repository].loaded if repository in engines else None)
    place = rank(order, list(found))
    return [found[r][1] for r in sorted(found, key=lambda r: (not found[r][0], place[r]))]


def done_rows(loaded, state, facts, since):
    """A row for each reference whose journal delivered it (a step with `delivers`, journalled ok) at or after `since` (an aware
    datetime), newest first. Nothing is read from the tracker or the code host: the title and the PR are the daemon's stored ones."""
    found = []
    for repository, name in Journal.all(state):
        try:
            ref = refs.of_name(loaded, repository, name)
        except ValueError:
            continue
        try:
            tags = run.flow_of_settings(loaded, ref.workflow, repository).tags
        except ValueError:      # a journal of a workflow that is no scheme
            continue
        entries = Journal(repository, name, state).listed()
        mark = None
        for entry in entries:
            if "delivers" in tags(entry.get("step")) and entry.get("result") == "ok":
                try:
                    at = datetime.fromisoformat(entry["at"])
                except (KeyError, ValueError, TypeError):
                    continue
                if at >= since:
                    mark = (at, entry)
        if mark is None:
            continue
        known = facts.get(ref.text())
        pull = known.pr if known is not None else None
        url = (mark[1].get("data") or {}).get("pr_url") or (pull.url if pull else "none")
        title = known.facts.title if known is not None and known.facts is not None else ref.name()
        found.append((mark[0], Row(ref.text(), title, "done", "done", at_text([mark[1]]), "", url,
                                   ref.workflow, ref.id, api_json.number_of(loaded, ref), "done")))
    return [row for _, row in sorted(found, key=lambda one: one[0], reverse=True)]


def placed(rows, groups, snapshots):
    """`rows` with their epic and place in it: `groups` is `{epic reference: [member references]}` (the daemon's, from the queue
    lists) and `snapshots` `{epic reference: store.EpicEntry}`; a member of an epic with no snapshot yet has `epic: {ref, read: False}`."""
    out = []
    for row in rows:
        epic, position = place_of(row.reference, row.number, groups, snapshots)
        out.append(row if epic is None else replace(row, epic=epic, position=position))
    return out


def place_of(reference, number, groups, snapshots):
    """`(epic, position)` of the task `reference` (`number` in its tracker) as `placed` gives them; `(None, None)` of no epic."""
    epic = next((e for e, members in groups.items() if reference in members), None)
    if epic is None:
        epic = next((e for e, snap in snapshots.items() if number in snap.members and e.rpartition("#")[0] == reference.rpartition("#")[0]), None)
    if epic is None:
        return None, None
    snap = snapshots.get(epic)
    if snap is None:
        return {"ref": epic, "read": False}, None
    done = sum(m.state == "closed" for m in snap.members.values())
    position = snap.order.index(number) + 1 if number in snap.order else None
    return {"ref": epic, "title": snap.title, "done": done, "all": len(snap.members), "read": True}, position


def week_start():
    """The start (Monday, local time) of the current ISO week, as an aware datetime."""
    now = datetime.now().astimezone()
    return (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def render_tasks(rows):
    lines = []
    for row in rows:
        lines += [f"{row.reference}  {row.title}", f"  workflow: {row.workflow}", f"  step: {row.step or '-'}", f"  since: {row.since or '-'}",
                  f"  last output: {row.last_output or 'none'}", f"  pr: {row.pr}"]
    return lines or ["no tasks"]


def render_queue(loaded, rows, picked=None):
    """`picked` is `take.report` (or the queue the API answered): the take, the cards not in the order and the names that are nothing."""
    picked = picked or {}
    head = (f"mode: {loaded.value('queue.mode')}  parallel: {loaded.value('queue.parallel')}  "
            f"running: {sum(row.state == 'running' for row in rows)}")
    values = picked.get("take") or {}
    if values:
        one = set(values.values())
        head += "  take: " + (one.pop() if len(one) == 1 else ", ".join(f"{name}={value}" for name, value in values.items()))
    return ([head] + [f"{index}. {row.reference}  {row.title}  {row.state}" for index, row in enumerate(rows, 1)]
            + [f"not in the order: {one['ref']}  {one['title']}" for one in picked.get("not_in_order", ())]
            + [f"resolves to nothing: {one['ref']}  {one['reason']}" for one in picked.get("unresolved", ())])
