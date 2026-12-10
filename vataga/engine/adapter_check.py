"""`engine adapter check`: an adapter exercised against the ports it serves, one line per method (C5).

Reads need nothing but the repository. `--write` creates one child of a task in a repository the owner listed in
`adapters.<name>.sandboxes`, sets its status, closes it, and reads each step back; it sends one notification when the adapter serves
`notify`. A code host is never written to.
"""
from dataclasses import dataclass
from datetime import datetime, timezone

from . import bridge, guard, trackers
from ..ports.tracker import TrackerError

PASSED, FAILED, SKIPPED = "passed", "failed", "not exercised"


class Refused(Exception):
    """The check is not run: nothing was called."""


@dataclass(frozen=True)
class Line:
    port: str
    method: str
    outcome: str        # passed | failed | not exercised
    detail: str = ""


class _Lines:
    def __init__(self):
        self.lines = []

    def step(self, port, method, call, absent=None):
        """Run `call()` (whose return is the value); `absent` is why there is nothing to call it on. Returns the value, None on a failure."""
        if absent:
            self.lines.append(Line(port, method, SKIPPED, absent))
            return None
        try:
            value = call()
        except Exception as error:      # any failure of the adapter is a finding, not a crash of the check
            self.lines.append(Line(port, method, FAILED, str(error)[:400]))
            return None
        self.lines.append(Line(port, method, PASSED))
        return value

    def add(self, port, method, outcome, detail=""):
        self.lines.append(Line(port, method, outcome, detail))


def _guarded(loaded, repository, tracker, host):
    """The ports as `run.connect` hands them out: behind the forbidden-words guard when the repository is public."""
    if not loaded.value(f"repositories.{repository}.public", False):
        return tracker, host
    shield = guard.Guard()
    return (guard.Tracker(tracker, shield) if tracker is not None else None), (guard.Host(host, shield) if host is not None else None)


def _refuse_write(loaded, name, repository, task, event):
    sandboxes = loaded.value(f"adapters.{name}.sandboxes", []) or []
    if repository not in sandboxes:
        raise Refused(f"--write is refused: {repository} is not in adapters.{name}.sandboxes")
    if task is None:
        raise Refused("--write is refused: it needs --task, the task the check creates its child under")
    if event not in bridge.statuses_of(loaded, repository):
        raise Refused(f"--write is refused: adapters.{name}.check_event is {event!r}, which is not an event of "
                      f"repositories.{repository}.statuses")


def check(loaded, name, repository, task, pr, write):
    event = loaded.value(f"adapters.{name}.check_event", loaded.value("adapter_defaults.check_event"))
    if write:
        _refuse_write(loaded, name, repository, task, event)
    ports = bridge.ports_of(loaded, name, repository)
    notifies = "notify" in bridge.ports_of(loaded, name, None)
    if not ports and not notifies:
        raise Refused(f"{name} serves nothing for {repository}: set repositories.{repository}.tracker or code_host to process:{name}")
    out = _Lines()
    tracker = host = None
    try:
        if "tracker" in ports:
            tracker = trackers.connect_tracker(loaded, repository)
        if "host" in ports:
            host = trackers.connect_host(loaded, repository)
    except Exception as error:
        out.add("hello", "hello", FAILED, str(error)[:400])
        return out.lines
    tracker, host = _guarded(loaded, repository, tracker, host)
    me = None
    if host is not None:
        me = _host_reads(out, host, pr)
    if tracker is not None:
        _tracker_reads(out, tracker, task, me or "adapter-check")
        if write:
            _tracker_writes(out, loaded, repository, tracker, task, event)
    if notifies:
        _notify(out, loaded, name, write)
    return out.lines


def _tracker_reads(out, tracker, task, me):
    entries = out.step("tracker", "queue", tracker.queue) or []
    if task is None:
        task = next((one.task.number for one in entries if one.kind == "task"), None)
    gone = None if task is not None else "no task: pass --task or queue one"
    out.step("tracker", "task", lambda: tracker.task(task), gone)
    out.step("tracker", "blockers", lambda: tracker.blockers(task), gone)
    out.step("tracker", "blocking", lambda: tracker.blocking(task), gone)
    out.step("tracker", "closing_reference", lambda: tracker.closing_reference(task), gone)
    epic = out.step("tracker", "epic_of", lambda: tracker.epic_of(task), gone)
    epic = epic or next((one.epic.id for one in entries if one.kind == "epic"), None)
    gone = None if epic else "no epic: none of the task or the queue has one"
    out.step("tracker", "epic", lambda: tracker.epic(epic), gone)
    out.step("tracker", "epic_tasks", lambda: tracker.epic_tasks(epic), gone)
    out.step("tracker", "epic_members", lambda: tracker.epic_members(epic), gone)
    found = out.step("tracker", "mentions", lambda: tracker.mentions(me, "")) or []
    out.step("tracker", "mention", lambda: tracker.mention(found[0].id), None if found else "no mention to read")


def _host_reads(out, host, number):
    """Every read of the code host the adapter lists; the login the host answers `me` with (None when it does not)."""
    listed = host.supports()

    def read(method, call, absent=None):
        return out.step("host", method, call, f"the adapter does not list {method}" if method not in listed else absent)

    me = read("me", host.me)
    read("default_branch", host.default_branch)
    prs = read("open_prs", host.open_prs) or []
    target = number if number is not None else (prs[0].number if prs else None)
    found = read("pr", lambda: host.pr(target), None if target is not None else "no pull request: pass --pr or open one")
    gone = None if found else "no pull request to read"
    read("pr_for_branch", lambda: host.pr_for_branch(found.branch), gone)
    read("branch_head", lambda: host.branch_head(found.branch), gone)
    read("checks", lambda: host.checks(found.head), gone)
    read("threads", lambda: host.threads(found.number), gone)
    read("reviews_by", lambda: host.reviews_by(found.number, me or "adapter-check"), gone)
    read("first_parents", lambda: host.first_parents(found.head, 1), gone)
    return me if isinstance(me, str) else None


def _tracker_writes(out, loaded, repository, tracker, task, event):
    title = f"adapter check {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
    made = out.step("tracker", "split", lambda: tracker.split(task, [{"title": title, "body": ""}]))
    if not made:
        if made is not None:
            out.lines[-1] = Line("tracker", "split", FAILED, "split returned no child")
        for method in ("add_blocker", "blocking", "set_status", "close"):
            out.add("tracker", method, SKIPPED, "there is no child")
        return
    child = made[0]
    named = f"the check's child is #{child}: close it by hand if it is open"
    wanted = bridge.statuses_of(loaded, repository)[event]

    def add_blocker():
        tracker.add_blocker(child, task)
        if task not in tracker.blockers(child) or child not in tracker.blocking(task):
            raise TrackerError(f"#{task} as a blocker of #{child} was not read back")
        if tracker.add_blocker(child, task):
            raise TrackerError(f"#{task} as a blocker of #{child} is added twice")

    def set_status():
        tracker.set_status(child, event)
        found = tracker.task(child).status
        if found != wanted:
            raise TrackerError(f"{event} ({wanted!r}) read back as {found!r}")

    def close():
        tracker.close(child, loaded.repository_value(repository, "close_reason"))
        found = tracker.task(child).state
        if found != "closed":
            raise TrackerError(f"read back as {found!r}, not closed")

    for method, call in (("add_blocker", add_blocker), ("set_status", set_status), ("close", close)):
        before = len(out.lines)
        out.step("tracker", method, call)
        if out.lines[before].outcome == FAILED:
            out.lines[before] = Line("tracker", method, FAILED, f"{out.lines[before].detail}; {named}")


def _notify(out, loaded, name, write):
    try:
        process = bridge.process_for(loaded, name, None)
    except Exception as error:
        out.add("notify", "taps", FAILED, str(error)[:400])
        return
    out.step("notify", "taps", lambda: process.call("notify", "taps", {"timeout": 0}))
    if not write:
        out.add("notify", "send", SKIPPED, "writes only with --write")
        return
    proxy = bridge.NotifyProxy(process)

    out.step("notify", "send", lambda: proxy.send({"qid": "adapter-check", "title": "adapter check", "step": "adapter check", "options": []}, ""))
